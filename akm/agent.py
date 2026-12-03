"""上游 AI 供应商代理（Agent），封装 URL 拼接、认证头构建、协议转换判断

内置 Agent 在 BUILTIN_AGENTS 中定义，不可删除。
自定义 Agent 通过 register_agent() 添加，持久化到 ~/.akm/config.json。
"""

import json
import os
import re
from dataclasses import dataclass
from typing import Optional
from akm import __version__
from akm.config import get as config_get
from akm.config import write_text_atomic


# 末尾版本段的判定：v1 / v4 / v1beta 这类都算「地址已经到版本层」。
# 覆盖范围：单个 v+数字，允许再接 -/后缀（如 v1beta、v1-alpha），大小写不敏感。
_BASE_ENDS_WITH_VERSION_RE = re.compile(r"/v\d+[a-z0-9.\-]*$", re.IGNORECASE)

@dataclass
class Agent:
    """上游 AI 供应商代理

    每个供应商对应一个 Agent 实例，统一管理：
    - 默认 base_url 和认证头模板
    - URL 拼接逻辑（支持 key 级 base_url 覆盖）
    - 协议转换判断（Responses / Messages / Chat 互转）
    """

    name: str
    default_base_url: str
    default_auth_header: str = "Bearer {api_key}"

    # 协议能力标记
    supports_responses: bool = False
    supports_chat: bool = True
    supports_messages: bool = False
    messages_use_anthropic_path: bool = False

    # 协议转换兼容能力：供 protocol_converter 直接复用，避免维护独立 provider profile。
    inject_max_completion_tokens: bool = False
    inject_reasoning_effort: bool = False
    map_metadata_user_id_to_user: bool = True
    responses_force_thinking_enabled: bool = False
    responses_default_reasoning_effort: str | None = None

    def resolve_url(self, key: dict, api_path: str) -> str:
        """根据 Key 配置解析最终上游 URL

        优先级: key.base_url > agent.default_base_url
        """
        raw = key.get("base_url") or ""
        base = raw.rstrip("/") if raw else self.default_base_url.rstrip("/")

        # 某些供应商的 Messages 入口挂在 /anthropic/v1/messages 下。
        # 这里通过显式开关控制，避免把 /anthropic 规则错误应用到所有
        # supports_messages 的供应商。
        if self.messages_use_anthropic_path and api_path == "messages":
            # 先剥离尾部 /v1，避免出现 /v1/anthropic/v1/messages 的错误拼接。
            base_norm = base[:-3] if base.endswith("/v1") else base
            # 若用户未显式配置 /anthropic，则自动补齐。
            if "/anthropic" not in base_norm:
                base_norm = f"{base_norm}/anthropic"
            # 最终落到 /anthropic/v1/messages。
            return f"{base_norm}/v1/{api_path}"

        # 末尾已带版本段（/v1、/v4、/v1beta 等）时直接拼接路径，不能再补一次 /v1。
        # 只判 `/v1` 不够：Z.AI 的根地址是 `https://api.z.ai/api/paas/v4`，
        # 照旧逻辑会拼出 `/api/paas/v4/v1/chat/completions`（多一层、请求必然 404）。
        if _BASE_ENDS_WITH_VERSION_RE.search(base):
            return f"{base}/{api_path}"
        return f"{base}/v1/{api_path}"

    def build_headers(self, key: dict, api_path: str = "", original_user_agent: str = "") -> dict:
        """构建请求头（含 Authorization）

        auth_header 模板中的 {api_key} 会被替换为解密后的 Key
        """
        user_agent = self._resolve_user_agent(api_path, original_user_agent)
        # 走 /anthropic/v1/messages 的供应商需要使用 Anthropic 风格请求头。
        if self.messages_use_anthropic_path and api_path == "messages":
            return {
                "x-api-key": key["api_key"],
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            }

        template = key.get("auth_header") or self.default_auth_header
        return {
            "Authorization": template.format(api_key=key["api_key"]),
            "Content-Type": "application/json",
            "User-Agent": user_agent,
        }

    def _resolve_user_agent(self, api_path: str = "", original_user_agent: str = "") -> str:
        """根据全局配置和接口类型决定上游请求使用的 User-Agent。

        开启 use_native_user_agent 且客户端带有原始 User-Agent 时透传原值，
        否则回退 akm/<version>。模拟指定客户端的能力由后续客户端伪装插件承担。
        """
        if bool(config_get("use_native_user_agent", False)):
            native = str(original_user_agent or "").strip()
            if native:
                return native
        return f"akm/{__version__}"

    def needs_conversion(self, api_path: str) -> Optional[str]:
        """判断是否需要协议转换，返回目标 api_path 或 None

        例：deepseek 不支持 /v1/responses，需转为 /v1/chat/completions
        """
        if api_path == "responses" and not self.supports_responses:
            if self.supports_chat:
                return "chat/completions"
            if self.supports_messages:
                return "messages"
        if api_path == "messages" and not self.supports_messages:
            if self.supports_chat:
                return "chat/completions"
        if api_path == "chat/completions" and not self.supports_chat:
            if self.supports_messages:
                return "messages"
        return None

    # ── 内置供应商（不可删除）──────────────────────────────────────────────
#
# 协议能力与 base_url **以 models.dev 目录为准**（`npm` 字段推导协议能力、`api` 字段取
# base_url），但有两处必须保留本地兜底，否则会直接弄坏现有用户：
#
# 1. **`api` 为空**：models.dev 对官方站（openai / anthropic）不填 `api`，
#    实测 221 个供应商里 25 个 api 为空。照搬会让 base_url 变成空串，请求直接发不出去。
#    所以 `api` 为空时回退到下面的硬编码默认值。
# 2. **`npm` 推导有已知偏差**：models.dev 给 deepseek 的 npm 是
#    `@ai-sdk/openai-compatible`（83% 的供应商都是这个值），按它推导只能得到「仅 Chat」，
#    但 DeepSeek 实际支持 Responses / Messages / `/anthropic`。所以每个内置供应商都带一组
#    `*_override` 修正，只在**明确知道目录不准**时才置 True。
#
# 判定在 `_apply_catalog_profile()` 里做，模块导入时执行一次（目录数据不可用时静默跳过，
# 保留下面的硬编码值，保证离线/首次启动也能正常工作）。

#: 目录里 `api` 为空时的 base_url 兜底（也是目录不可用时的默认值）
#:
#: 除原有的 openai / deepseek / anthropic，这里补了 Kimi、Z.AI、Xiaomi、xAI、Qwen
#: 五家常用国内/海外供应商：它们都是 OpenAI 兼容的 Chat 通道，注册成内置项的
#: **唯一目的**是让「添加 Key」选中它们时能拿到正确的默认 base_url 与协议能力。
#: 若只在前端下拉里列名字而不在这里注册，`get_agent()` 会按未知供应商回落到
#: OpenAI，Key 未填 base_url 时请求会被发到 `api.openai.com`（静默走错地址）。
#: 注意 xai 在 models.dev 目录里 `api` 为空，必须靠这里的兜底值。
_BUILTIN_BASE_URL_FALLBACK: dict[str, str] = {
    "openai": "https://api.openai.com",
    "deepseek": "https://api.deepseek.com",
    "anthropic": "https://api.anthropic.com",
    "moonshotai": "https://api.moonshot.ai",
    "zai": "https://api.z.ai/api/paas/v4",
    "xiaomi": "https://api.xiaomimimo.com",
    "xai": "https://api.x.ai",
    "alibaba": "https://dashscope-intl.aliyuncs.com/compatible-mode",
}


def _build_builtin_agents() -> dict[str, Agent]:
    """按 models.dev 目录构造内置供应商，目录不可用时退回硬编码默认值。"""
    agents: dict[str, Agent] = {
        "openai": Agent(
            name="openai",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["openai"],
            supports_responses=True,
            supports_chat=True,
            inject_max_completion_tokens=True,
            inject_reasoning_effort=True,
            map_metadata_user_id_to_user=True,
        ),
        "deepseek": Agent(
            name="deepseek",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["deepseek"],
            supports_responses=True,
            supports_chat=True,
            supports_messages=True,
            messages_use_anthropic_path=True,
            responses_force_thinking_enabled=True,
            responses_default_reasoning_effort="high",
        ),
        "anthropic": Agent(
            name="anthropic",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["anthropic"],
            supports_messages=True,
            supports_chat=False,
        ),
        # 以下五家是 OpenAI 兼容的 Chat 通道（models.dev 目录里 npm 均为
        # `@ai-sdk/openai-compatible` / `@ai-sdk/xai`，只支持 Chat），
        # 注册成内置项是为了让「添加 Key」下拉选中时能拿到正确 base_url，
        # 避免 get_agent() 按未知供应商回落到 OpenAI 的地址。
        "moonshotai": Agent(
            name="moonshotai",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["moonshotai"],
        ),
        "zai": Agent(
            name="zai",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["zai"],
        ),
        "xiaomi": Agent(
            name="xiaomi",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["xiaomi"],
        ),
        "xai": Agent(
            name="xai",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["xai"],
        ),
        "alibaba": Agent(
            name="alibaba",
            default_base_url=_BUILTIN_BASE_URL_FALLBACK["alibaba"],
        ),
    }
    try:
        from akm import models_dev

        for name, agent in agents.items():
            meta = models_dev.provider_meta(name)
            if not isinstance(meta, dict):
                continue
            # base_url：只在目录里有非空 api 时才覆盖
            api = str(meta.get("api") or "").strip()
            if api:
                agent.default_base_url = api.rstrip("/")
            # 协议能力：按 npm 推导
            hints = models_dev.npm_protocol_hints(str(meta.get("npm") or ""))
            agent.supports_chat = bool(hints.get("supports_chat", True))
            agent.supports_responses = bool(hints.get("supports_responses", False))
            agent.supports_messages = bool(hints.get("supports_messages", False))
            agent.messages_use_anthropic_path = bool(
                hints.get("messages_use_anthropic_path", False)
            )
    except Exception:
        # 目录数据缺失/损坏时静默跳过：硬编码值本身就是可用的兜底
        pass
    return agents


BUILTIN_AGENTS: dict[str, Agent] = _build_builtin_agents()

# ── 全局注册表 = 内置 + 自定义 ──
AGENT_REGISTRY: dict[str, Agent] = dict(BUILTIN_AGENTS)
CONSERVATIVE_AGENT_PROFILE = Agent(name="default", default_base_url="")
_CUSTOM_AGENTS_DIRTY = False  # 延迟写入标记


def get_agent(provider: str) -> Agent:
    """根据 provider 名获取 Agent，未知供应商返回 openai 兜底"""
    return AGENT_REGISTRY.get(provider, AGENT_REGISTRY["openai"])


def get_agent_profile(provider: str) -> Agent:
    """获取用于协议转换的 Agent 能力画像，未知供应商返回保守默认值。"""
    return AGENT_REGISTRY.get(provider, CONSERVATIVE_AGENT_PROFILE)


def list_agents() -> list[dict]:
    """列出所有 Agent（内置 + 自定义），返回含 is_custom 标记的列表"""
    result = []
    for name, agent in AGENT_REGISTRY.items():
        data = _agent_to_dict(agent)
        data["name"] = name
        data["is_custom"] = name not in BUILTIN_AGENTS
        result.append(data)
    return result


def register_agent(
    name: str,
    default_base_url: str,
    default_auth_header: str = "Bearer {api_key}",
    supports_responses: bool = False,
    supports_chat: bool = True,
    supports_messages: bool = False,
    messages_use_anthropic_path: bool = False,
    inject_max_completion_tokens: bool = False,
    inject_reasoning_effort: bool = False,
    map_metadata_user_id_to_user: bool = True,
    responses_force_thinking_enabled: bool = False,
    responses_default_reasoning_effort: str | None = None,
) -> None:
    """注册或更新自定义 Agent，并持久化到 config.json。

    同名自定义供应商再次调用时为覆盖更新（编辑）；内置名始终拒绝。
    """
    global _CUSTOM_AGENTS_DIRTY
    if name in BUILTIN_AGENTS:
        raise ValueError(f"不能覆盖内置供应商: {name}")
    AGENT_REGISTRY[name] = Agent(
        name=name,
        default_base_url=default_base_url,
        default_auth_header=default_auth_header,
        supports_responses=supports_responses,
        supports_chat=supports_chat,
        supports_messages=supports_messages,
        messages_use_anthropic_path=messages_use_anthropic_path,
        inject_max_completion_tokens=inject_max_completion_tokens,
        inject_reasoning_effort=inject_reasoning_effort,
        map_metadata_user_id_to_user=map_metadata_user_id_to_user,
        responses_force_thinking_enabled=responses_force_thinking_enabled,
        responses_default_reasoning_effort=responses_default_reasoning_effort,
    )
    _CUSTOM_AGENTS_DIRTY = True
    _save_custom_agents()


def unregister_agent(name: str) -> None:
    """删除自定义 Agent"""
    if name in BUILTIN_AGENTS:
        raise ValueError(f"不能删除内置供应商: {name}")
    AGENT_REGISTRY.pop(name, None)
    _save_custom_agents()


# ── 持久化 ──
CONFIG_DIR = os.path.expanduser("~/.akm")
CUSTOM_AGENTS_KEY = "custom_agents"


def _agent_to_dict(agent: Agent) -> dict:
    """Agent 转为可序列化的 dict"""
    return {
        "default_base_url": agent.default_base_url,
        "default_auth_header": agent.default_auth_header,
        "supports_responses": agent.supports_responses,
        "supports_chat": agent.supports_chat,
        "supports_messages": agent.supports_messages,
        "messages_use_anthropic_path": agent.messages_use_anthropic_path,
        "inject_max_completion_tokens": agent.inject_max_completion_tokens,
        "inject_reasoning_effort": agent.inject_reasoning_effort,
        "map_metadata_user_id_to_user": agent.map_metadata_user_id_to_user,
        "responses_force_thinking_enabled": agent.responses_force_thinking_enabled,
        "responses_default_reasoning_effort": agent.responses_default_reasoning_effort,
    }


def _agent_from_dict(name: str, data: dict) -> Agent:
    """dict 转为 Agent"""
    return Agent(
        name=name,
        default_base_url=data.get("default_base_url", ""),
        default_auth_header=data.get("default_auth_header", "Bearer {api_key}"),
        supports_responses=data.get("supports_responses", False),
        supports_chat=data.get("supports_chat", True),
        supports_messages=data.get("supports_messages", False),
        messages_use_anthropic_path=data.get("messages_use_anthropic_path", False),
        inject_max_completion_tokens=data.get("inject_max_completion_tokens", False),
        inject_reasoning_effort=data.get("inject_reasoning_effort", False),
        map_metadata_user_id_to_user=data.get("map_metadata_user_id_to_user", True),
        responses_force_thinking_enabled=data.get("responses_force_thinking_enabled", False),
        responses_default_reasoning_effort=data.get("responses_default_reasoning_effort"),
    )


def _get_config_path() -> str:
    return os.path.join(CONFIG_DIR, "config.json")


def _save_custom_agents() -> None:
    """将自定义 Agent 写入 config.json"""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    config = {}
    config_path = _get_config_path()
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass

    custom = {}
    for name, agent in AGENT_REGISTRY.items():
        if name not in BUILTIN_AGENTS:
            custom[name] = _agent_to_dict(agent)

    config[CUSTOM_AGENTS_KEY] = custom
    # 与 save_config 并发写同一个 config.json，必须走原子替换
    write_text_atomic(config_path, json.dumps(config, indent=2, ensure_ascii=False))


def load_custom_agents() -> None:
    """启动时从 config.json 加载自定义 Agent 到注册表"""
    config_path = _get_config_path()
    if not os.path.exists(config_path):
        return
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
    except (json.JSONDecodeError, OSError):
        return

    custom = config.get(CUSTOM_AGENTS_KEY, {})
    for name, data in custom.items():
        if name not in BUILTIN_AGENTS:
            AGENT_REGISTRY[name] = _agent_from_dict(name, data)
