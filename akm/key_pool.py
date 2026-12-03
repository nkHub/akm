"""Key 池管理：加密存储、CRUD、状态管理、选择逻辑"""

import sqlite3
import threading
import time
import asyncio
import json
from akm.db import get_connection
from akm.agent import AGENT_REGISTRY
from akm.config import load_config
from akm.crypto import InvalidToken, _decrypt, _encrypt

# ── 用量查询默认脚本 ─────────────────────────────────────────
# 按供应商提供不同的默认脚本，extractor 返回字段由各供应商脚本决定

_DEEPSEEK_USAGE_SCRIPT = {
    "request": {
        "url": "{{baseUrl}}/user/balance",
        "method": "GET",
        "headers": {"Authorization": "Bearer {{apiKey}}"},
    },
    "extractor": (
        "function(response) {\n"
        "  const isValid = response?.is_available ?? response?.is_available ?? true;\n"
        "  const balance_infos = response?.balance_infos[0];\n"
        "  const unit = balance_infos?.currency ?? balance_infos?.currency ?? \"元\";\n"
        "  const remaining = balance_infos?.total_balance;\n"
        "  const invalidMessage = isValid ? undefined : (response?.message ?? response?.error);\n"
        "  return {\n"
        "    isValid,\n"
        "    invalidMessage,\n"
        "    remaining,\n"
        "    planName: '钱包余额',\n"
        "    unit\n"
        "  };\n"
        "}"
    ),
}

_OPENAI_USAGE_SCRIPT = {
    "request": {
        "url": "{{baseUrl}}/v1/usage?date={{date}}",
        "method": "GET",
        "headers": {"Authorization": "Bearer {{apiKey}}"},
    },
    "extractor": (
        "function(response) {\n"
        "  const remaining = response?.remaining;\n"
        "  const unit = response?.unit ?? response?.quota?.unit ?? \"USD\";\n"
        "  const used = response?.subscription?.daily_usage_usd;\n"
        "  const total = response?.subscription?.daily_limit_usd;\n"
        "  const planName = response?.planName;\n"
        "  return {\n"
        "    isValid: response?.is_active ?? response?.isValid ?? true,\n"
        "    remaining,\n"
        "    used,\n"
        "    total,\n"
        "    unit,\n"
        "    planName\n"
        "  };\n"
        "}"
    ),
}

_GENERIC_USAGE_SCRIPT = {
    "request": {
        "url": "{{baseUrl}}/v1/usage",
        "method": "GET",
        "headers": {"Authorization": "Bearer {{apiKey}}"},
    },
    "extractor": (
        "function(response) {\n"
        "  const remaining = response?.remaining ?? response?.quota?.remaining ?? response?.balance;\n"
        "  const unit = response?.unit ?? response?.quota?.unit ?? \"USD\";\n"
        "  return {\n"
        "    isValid: response?.is_active ?? response?.isValid ?? true,\n"
        "    remaining,\n"
        "    unit,\n"
        "  };\n"
        "}"
    ),
}

_PROVIDER_SCRIPTS = {
    "openai": json.dumps(_OPENAI_USAGE_SCRIPT, ensure_ascii=False),
    "deepseek": json.dumps(_DEEPSEEK_USAGE_SCRIPT, ensure_ascii=False),
}

DEFAULT_USAGE_QUERY_SCRIPT = json.dumps(_GENERIC_USAGE_SCRIPT, ensure_ascii=False)


def get_default_usage_script(provider: str = "") -> str:
    """根据供应商返回对应的默认查询脚本"""
    provider_lower = (provider or "").lower()
    return _PROVIDER_SCRIPTS.get(provider_lower, DEFAULT_USAGE_QUERY_SCRIPT)


def _parse_model_map(models: str) -> dict[str, str]:
    """解析 models 配置；保留公开名的输入顺序，空项沿用旧 CSV 规则忽略。"""
    entries = [s.strip() for s in (models or "").split(",") if s.strip()]
    result = {}
    for entry in entries:
        public, sep, upstream = entry.partition(">")
        public = public.strip()
        upstream = upstream.strip() if sep else public
        if not public or not upstream or ">" in upstream:
            raise ValueError(f"无效模型映射 {entry!r}，格式应为 公开名>上游名")
        if "*" in (public, upstream) and (sep or len(entries) != 1):
            raise ValueError("星号不能和自定义模型同时使用；通配符 '*' 不能参与映射")
        if public in result and result[public] != upstream:
            raise ValueError(f"公开名 {public!r} 的上游名冲突：{result[public]!r} 与 {upstream!r}")
        result[public] = upstream
    return result


def _normalize_csv_models(models: str) -> str:
    return ",".join(
        public if public == upstream else f"{public}>{upstream}"
        for public, upstream in _parse_model_map(models).items()
    )


def _stored_model_map(models: str) -> dict[str, str]:
    # 写入严格校验；历史配置若有歧义，不参与路由，也不阻断其他 key 的读取。
    try:
        return _parse_model_map(models)
    except ValueError:
        return {}


def _normalize_provider_models(provider_models) -> str:
    """将提供商模型列表统一保存为 JSON 数组字符串。

    这里统一做两层处理：
    1. 去除空值与首尾空格，避免前端/上游脏数据落库。
    2. 去重但保留原始顺序，保证展示稳定且不重复。
    """
    if not provider_models:
        return ""
    if isinstance(provider_models, str):
        try:
            provider_models = json.loads(provider_models)
        except json.JSONDecodeError:
            provider_models = [provider_models]
    seen = set()
    normalized = []
    for item in provider_models:
        name = str(item or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        normalized.append(name)
    return json.dumps(normalized, ensure_ascii=False)


def _provider_models_list(raw) -> list[str]:
    """将数据库中的 provider_models 字段解析为字符串列表。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    result = []
    for item in data:
        name = str(item or "").strip()
        if name:
            result.append(name)
    return result


def key_model_list(key: dict) -> list[str]:
    """返回 key 当前应暴露给管理端/调用方的模型列表。

    规则：
    1. `models='*'` 时，返回已同步的 provider_models。
    2. `models` 为显式逗号分隔串时，只返回公开名，不暴露映射目标。
    3. 其他异常/空值场景返回空数组，避免调用侧再写分支判断。
    """
    if not isinstance(key, dict):
        return []
    models = str(key.get("models") or "").strip()
    if not models:
        return []
    if models == "*":
        provider_models = key.get("provider_models")
        if isinstance(provider_models, list):
            return [str(item).strip() for item in provider_models if str(item).strip()]
        return _provider_models_list(provider_models)
    return list(_stored_model_map(models))


def resolve_upstream_model(key: dict, model: str) -> str:
    """按选中的 key 解析一次映射；通配、普通名和未配置的模型均原样返回。"""
    models = str(key.get("models") or "").strip()
    if ">" not in models:
        return model
    public = model.strip()
    upstream = _stored_model_map(models).get(public, public)
    return upstream if upstream != public else model


def _key_matches_model(row: dict, model: str) -> bool:
    """判断单个 key 是否命中当前模型。

    设计说明：
    1. 自定义 models 仍然保持精确匹配。
    2. 当 models='*' 时，不再无条件命中所有模型，而是使用
       provider_models 做“提供商可用模型集合”匹配。
    3. 若 provider_models 为空，则视为当前 key 没有可用模型清单，不命中。
    """
    normalized_model = str(model or "").strip()
    if not normalized_model:
        return False
    resolved_models = key_model_list(row)
    return normalized_model in set(resolved_models)


def _is_explicit_model_key(row: dict) -> bool:
    """判断当前 key 是否使用了显式模型配置，而不是 `*` 通配。"""
    return str(row.get("models") or "").strip() != "*"


def add_key(
    alias: str,
    provider: str,
    api_key: str,
    base_url: str | None = None,
    models: str = "*",
    provider_models=None,
    auth_header: str = "Bearer {api_key}",
    priority: int = 0,
) -> None:
    """添加一个新的 API key

    auth_header: 认证头模板，{api_key} 会被替换为实际 key
    """
    # 规范 models 字段：去除每个模型名前后空格，移除多余逗号
    models = _normalize_csv_models(models)
    if base_url is None:
        # 只查已知 provider 的默认地址，未知 provider 保留空字符串
        agent = AGENT_REGISTRY.get(provider)
        base_url = agent.default_base_url if agent else ""
    enc_key = _encrypt(api_key)
    normalized_provider_models = _normalize_provider_models(provider_models)
    conn = get_connection()
    try:
        # 显式写入 usage_query_interval_m = 0 / usage_query_enabled = 0：
        # 新建 Key 默认关闭用量自动查询，且不预设间隔。打开开关时前端会给
        # 一个可用默认值（5 分钟），所以这里保持 0 不影响「打开即能查」。
        # SQLite ALTER TABLE ADD COLUMN 的 DEFAULT 一旦设定就无法修改；
        # 已迁移到旧版本（DEFAULT=5）的数据库，ALTER TABLE ADD COLUMN DEFAULT 0
        # 会因“列已存在”静默跳过，因此这里始终显式写入两列值。
        conn.execute(
            """INSERT INTO keys (alias, provider, api_key, base_url, models, provider_models, auth_header, priority, usage_query_interval_m, usage_query_enabled)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)""",
            (alias, provider, enc_key, base_url, models, normalized_provider_models, auth_header, priority),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        # 只有主键冲突才是「别名已存在」；锁超时、加密失败等要原样抛出去，
        # 否则用户会被「别名已存在」误导而对着一模一样的名字反复试。
        raise ValueError(f"Key 别名 '{alias}' 已存在") from None
    finally:
        conn.close()


def get_key(alias: str) -> dict | None:
    """获取指定 key 的完整信息（解密后）"""
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM keys WHERE alias = ?", (alias,)).fetchone()
    finally:
        # 用 try/finally 而非顺序 close：查询或解密抛异常时连接也必须归还，
        # 否则 SQLite 连接与 WAL 句柄会泄漏，长期运行后句柄数持续上涨。
        conn.close()
    if row is None:
        return None
    d = dict(row)
    try:
        d["api_key"] = _decrypt(d["api_key"])
    except InvalidToken as exc:
        # 单条密文坏了（主密钥换过/文件被改）不该让整个 Key 列表 500，
        # 标出该条由前端提示重新录入，其它 Key 照常可用。
        d["api_key"] = ""
        d["key_error"] = f"密文解密失败：{exc}"
    d["provider_models"] = _provider_models_list(d.get("provider_models"))
    d["model_list"] = key_model_list(d)
    return d


def list_keys(provider: str | None = None) -> list[dict]:
    """列出所有 key，按 priority 升序排列，可筛选供应商"""
    conn = get_connection()
    try:
        if provider:
            rows = conn.execute(
                "SELECT * FROM keys WHERE provider = ? ORDER BY priority ASC",
                (provider,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM keys ORDER BY priority ASC"
            ).fetchall()
    finally:
        # 连接必须在读完后立刻归还：下面的解密/解析若抛异常（例如密文损坏），
        # 顺序 close 写法会让连接永久泄漏。
        conn.close()
    result = []
    for row in rows:
        d = dict(row)
        try:
            d["api_key"] = _decrypt(d["api_key"])
        except InvalidToken as exc:
            # 一条坏密文不能让整个列表失败，其余 Key 必须照常可用
            d["api_key"] = ""
            d["key_error"] = f"密文解密失败：{exc}"
        d["provider_models"] = _provider_models_list(d.get("provider_models"))
        d["model_list"] = key_model_list(d)
        result.append(d)
    return result


def remove_key(alias: str) -> bool:
    """删除指定 key，返回是否删除成功"""
    conn = get_connection()
    try:
        cursor = conn.execute("DELETE FROM keys WHERE alias = ?", (alias,))
        conn.commit()
        deleted = cursor.rowcount > 0
    finally:
        # DELETE 或 commit 抛异常时连接同样要归还，否则泄漏
        conn.close()
    return deleted


def set_priority(alias: str, priority: int) -> None:
    """设置 key 优先级"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET priority = ? WHERE alias = ?", (priority, alias)
        )
        conn.commit()
    finally:
        conn.close()


def set_base_url(alias: str, base_url: str) -> None:
    """修改 key 的 base_url"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET base_url = ? WHERE alias = ?", (base_url, alias)
        )
        conn.commit()
    finally:
        conn.close()


def set_models(alias: str, models: str) -> None:
    """修改指定 key 的模型匹配配置。"""
    normalized = _normalize_csv_models(models)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET models = ? WHERE alias = ?", (normalized, alias)
        )
        conn.commit()
    finally:
        conn.close()


def set_provider(alias: str, provider: str) -> None:
    """修改指定 key 的 provider。"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET provider = ? WHERE alias = ?", (provider, alias)
        )
        conn.commit()
    finally:
        conn.close()


def set_auth_header(alias: str, auth_header: str) -> None:
    """修改指定 key 的认证头模板。"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET auth_header = ? WHERE alias = ?", (auth_header, alias)
        )
        conn.commit()
    finally:
        conn.close()


def set_provider_models(alias: str, provider_models) -> None:
    """保存指定 key 同步得到的提供商模型列表。"""
    normalized = _normalize_provider_models(provider_models)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET provider_models = ? WHERE alias = ?", (normalized, alias)
        )
        conn.commit()
    finally:
        conn.close()


def update_key_fields(
    alias: str,
    *,
    provider: str | None = None,
    base_url: str | None = None,
    auth_header: str | None = None,
    models: str | None = None,
    priority: int | None = None,
    provider_models=None,
    api_key: str | None = None,
) -> None:
    """一次事务内更新多个字段，避免中途失败留下半更新配置。

    管理台的 PATCH 原先串行调 6 个 set_*，每个都自己开连接提交；第 3 个失败时
    前两个已落库且无法回滚，用户看到的是「改了一半」。这里拼成单条 UPDATE，
    要么全成要么全不成。传 None 表示该字段不改（api_key 用空串区分不了，故用 None）。
    """
    sets: list[str] = []
    params: list = []
    if provider is not None:
        sets.append("provider = ?")
        params.append(provider)
    if base_url is not None:
        sets.append("base_url = ?")
        params.append(base_url)
    if auth_header is not None:
        sets.append("auth_header = ?")
        params.append(auth_header)
    if models is not None:
        sets.append("models = ?")
        params.append(_normalize_csv_models(models))
    if priority is not None:
        sets.append("priority = ?")
        params.append(priority)
    if provider_models is not None:
        sets.append("provider_models = ?")
        params.append(_normalize_provider_models(provider_models))
    if api_key is not None:
        sets.append("api_key = ?")
        params.append(_encrypt(api_key))
    if not sets:
        return
    params.append(alias)
    conn = get_connection()
    try:
        conn.execute(f"UPDATE keys SET {', '.join(sets)} WHERE alias = ?", params)
        conn.commit()
    finally:
        conn.close()

def set_api_key(alias: str, api_key: str) -> None:
    """修改指定 key 的 API key 值"""
    enc_key = _encrypt(api_key)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET api_key = ? WHERE alias = ?", (enc_key, alias)
        )
        conn.commit()
    finally:
        conn.close()


def reencrypt_all_keys() -> dict:
    """用当前主密钥重新加密所有 ``api_key``（主密钥轮换后调用）。

    语义：

    - 解密走密钥环（当前 + 历史密钥），加密只用当前密钥；
    - 单事务提交，失败整体回滚，不会留下"一半新一半旧"；
    - 空值（用户尚未填写 key）原样跳过，不参与重新加密；
    - 单行解不开（例如历史密钥已丢弃、或该行来自另一把密钥）只跳过该行并在结果里
      ``undecryptable`` 上报，不阻塞其余 Key 的轮换——一行坏数据不该让整次轮换失败。

    轮换后即使这一步失败，旧密文仍可由历史密钥解开，因此可安全重试。
    """
    conn = get_connection()
    try:
        rows = conn.execute("SELECT alias, api_key FROM keys").fetchall()
        updates: list[tuple[str, str]] = []
        skipped = 0
        undecryptable: list[str] = []
        for row in rows:
            alias, stored = row["alias"], row["api_key"] or ""
            if not stored:
                skipped += 1
                continue
            try:
                plain = _decrypt(stored)
            except InvalidToken:
                undecryptable.append(alias)
                continue
            updates.append((_encrypt(plain), alias))
        with conn:
            conn.executemany("UPDATE keys SET api_key = ? WHERE alias = ?", updates)
    finally:
        conn.close()
    return {
        "total": len(rows),
        "reencrypted": len(updates),
        "skipped": skipped,
        "undecryptable": undecryptable,
    }


def set_status(alias: str, status: str) -> None:
    """设置 key 状态：active / disabled / rate_limited"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET status = ? WHERE alias = ?", (status, alias)
        )
        conn.commit()
    finally:
        conn.close()


# 限流冷却记录：{alias: 冷却截止时间戳}
_rate_limit_timers: dict[str, float] = {}
# 这张表同时被事件循环线程（mark_rate_limited）和线程池（pick_key→clear_expired）
# 读写，一边迭代一边删除会抛 RuntimeError，必须加锁。
_rate_limit_lock = threading.Lock()

def mark_rate_limited(alias: str) -> None:
    """标记 key 为限流状态，60 秒后自动恢复"""
    set_status(alias, "rate_limited")
    deadline = time.time() + max(1, int(load_config().get("rate_limit_cooldown_sec", 60) or 60))
    with _rate_limit_lock:
        _rate_limit_timers[alias] = deadline


def clear_expired_rate_limits() -> None:
    """恢复冷却到期的 key 为 active 状态

    同时检查内存计时器和数据库中 rate_limited 的 key，
    防止应用重启后内存计时器丢失导致 key 永久卡在 rate_limited。
    """
    now = time.time()

    # 1. 检查内存中的计时器（锁内摘除，避免与 mark_rate_limited 并发改同一 dict）
    with _rate_limit_lock:
        expired = [alias for alias, deadline in _rate_limit_timers.items() if now >= deadline]
        # 顺手从字典摘掉，否则过期的 alias 会永远留在内存里、每轮重复 set_status
        for alias in expired:
            del _rate_limit_timers[alias]
    for alias in expired:
        set_status(alias, "active")

    # 2. 检查数据库中 rate_limited 但内存无记录的 key（重启后场景）
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT alias FROM keys WHERE status = 'rate_limited'"
        ).fetchall()
    finally:
        conn.close()
    with _rate_limit_lock:
        still_cooling = set(_rate_limit_timers)
    for row in rows:
        alias = row["alias"]
        if alias not in still_cooling:
            # 内存中无记录，说明是旧数据或重启后残留，安全恢复为 active
            set_status(alias, "active")


def pick_key(model: str, exclude_aliases: list[str] | None = None) -> dict | None:
    """根据 model 名选择优先级最高的可用 key

    匹配规则：
    1. 精确匹配公开名，显式配置优先于 '*' 的 provider_models 清单
    2. status 为 'active'
    3. 按 priority ASC 排序，取第一个
    4. exclude_aliases 中的 alias 将被排除
    """
    clear_expired_rate_limits()
    model = model.strip()
    conn = get_connection()
    try:
        # 先筛出 active key，再按优先级在 Python 侧做匹配。
        # 这样可以让 models='*' 时结合 provider_models 精确判断是否命中。
        if exclude_aliases:
            placeholders = ",".join("?" * len(exclude_aliases))
            rows = conn.execute(
                f"""SELECT * FROM keys
                   WHERE status = 'active'
                      AND alias NOT IN ({placeholders})
                   ORDER BY priority ASC""",
                (*exclude_aliases,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM keys
                   WHERE status = 'active'
                   ORDER BY priority ASC""",
            ).fetchall()
    finally:
        # 选 Key 是代理请求的每跳热路径，查询异常时必须归还连接
        conn.close()
    # 先尝试显式模型 key，再回退到 `*` + provider_models 的兜底 key。
    # 这样即便优先级相同，也能保证“明确声明的模型绑定”优先于通配策略。
    for explicit_only in (True, False):
        for row in rows:
            d = dict(row)
            if _is_explicit_model_key(d) != explicit_only:
                continue
            if not _key_matches_model(d, model):
                continue
            d["api_key"] = _decrypt(d["api_key"])
            d["provider_models"] = _provider_models_list(d.get("provider_models"))
            return d
    return None


async def pick_key_async(model: str, exclude_aliases: list[str] | None = None) -> dict | None:
    """异步版本的 pick_key，在线程池中执行数据库查询"""
    return await asyncio.to_thread(pick_key, model, exclude_aliases)


def pick_wildcard_key(model: str = "", exclude_aliases: list[str] | None = None) -> dict | None:
    """选择 models='*' 的 active key（兜底用）。

    只有当前模型在 provider_models 内时才命中；未同步模型列表的 wildcard
    key 不再参与兜底匹配，避免旧兼容语义继续放大匹配范围。
    """
    clear_expired_rate_limits()
    conn = get_connection()
    try:
        if exclude_aliases:
            placeholders = ",".join("?" * len(exclude_aliases))
            rows = conn.execute(
                f"SELECT * FROM keys WHERE status = 'active' AND models = '*' AND alias NOT IN ({placeholders}) ORDER BY priority ASC",
                (*exclude_aliases,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM keys WHERE status = 'active' AND models = '*' ORDER BY priority ASC",
            ).fetchall()
    finally:
        conn.close()
    normalized_model = str(model or "").strip()
    # 空模型不允许走通配兜底：通配 Key 依赖 provider_models 做“可用模型集合”
    # 匹配，空模型会绕过包含检查，把“模型未指定”的请求误发给不支持空模型的
    # 上游（如 opencode.ai 对 model='' 返回 401），进而触发故障切换把 Key 误判
    # 为失效而自动禁用。这里直接拒绝空模型，从选 Key 源头杜绝误命中。
    if not normalized_model:
        return None
    for row in rows:
        d = dict(row)
        provider_models = _provider_models_list(d.get("provider_models"))
        if not provider_models:
            continue
        if normalized_model and normalized_model not in provider_models:
            continue
        d["api_key"] = _decrypt(d["api_key"])
        d["provider_models"] = provider_models
        return d
    return None


async def pick_wildcard_key_async(model: str = "", exclude_aliases: list[str] | None = None) -> dict | None:
    """异步版本的 pick_wildcard_key"""
    return await asyncio.to_thread(pick_wildcard_key, model, exclude_aliases)


# ── 用量查询配置 ─────────────────────────────────────────────

def get_usage_query_config(alias: str, provider: str = "") -> dict | None:
    """获取指定 key 的用量查询配置（开关 + 脚本 + 间隔 + 最近结果）"""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT usage_query_script, usage_query_interval_m, usage_query_enabled, usage_queried_at, usage_data, usage_error, usage_query_endpoint FROM keys WHERE alias = ?",
            (alias,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    script_raw = row["usage_query_script"] or ""
    interval_m = int(row["usage_query_interval_m"] or 0)
    # 老库没有 usage_query_enabled 列时的兜底：此时只能按「间隔>0」判断开启，
    # 与拆列前的语义一致，避免升级瞬间把所有配置判成关闭。
    try:
        enabled = bool(int(row["usage_query_enabled"] or 0))
    except (IndexError, KeyError, TypeError):
        enabled = interval_m > 0
    return {
        "alias": alias,
        "script": script_raw if script_raw else get_default_usage_script(provider),
        "script_is_default": not script_raw,
        "enabled": enabled,
        "interval_m": interval_m,
        "queried_at": row["usage_queried_at"] or "",
        "data": _safe_json_parse(row["usage_data"]),
        "error": row["usage_error"] or "",
        "query_endpoint": row["usage_query_endpoint"] or "",
    }


def set_usage_query_config(
    alias: str,
    script: str | None = None,
    interval_m: int | None = None,
    query_endpoint: str | None = None,
    enabled: bool | None = None,
) -> None:
    """设置 key 的用量查询配置（开关 / 脚本 / 查询间隔(分钟) / 自定义端点）。

    ``enabled`` 与 ``interval_m`` 是两个独立字段：关闭开关**不会**把间隔改成 0，
    用户下次重新打开时仍是上次填的值。
    """
    conn = get_connection()
    try:
        if script is not None:
            conn.execute("UPDATE keys SET usage_query_script = ? WHERE alias = ?", (script, alias))
        if interval_m is not None:
            conn.execute("UPDATE keys SET usage_query_interval_m = ? WHERE alias = ?", (int(interval_m or 0), alias))
        if enabled is not None:
            conn.execute(
                "UPDATE keys SET usage_query_enabled = ? WHERE alias = ?",
                (1 if enabled else 0, alias),
            )
        if query_endpoint is not None:
            conn.execute("UPDATE keys SET usage_query_endpoint = ? WHERE alias = ?", (query_endpoint, alias))
        conn.commit()
    finally:
        conn.close()


def update_usage_data(alias: str, data: dict) -> None:
    """更新用量查询结果和错误信息（保留 raw_response 供前端 extractor 解析）"""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE keys SET usage_data = ?, usage_error = ?, usage_queried_at = datetime('now', 'localtime') WHERE alias = ?",
            (json.dumps(data, ensure_ascii=False), data.get("error", ""), alias),
        )
        conn.commit()
    finally:
        conn.close()


def _safe_json_parse(raw: str | None) -> dict | None:
    """安全解析 JSON 字符串，失败返回 None"""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
