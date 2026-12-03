"""FastAPI 服务：接收 OpenAI 兼容请求并代理转发"""

import json
import logging
import asyncio
import re
import time
import os
import hashlib
import sys
import traceback
import gc
import resource
import threading
from datetime import datetime
from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI, Request, Query, UploadFile
from fastapi.responses import JSONResponse, Response, HTMLResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile as StarletteUploadFile
from akm import __version__
from akm.proxy import forward_request, test_key_connectivity, redact_headers
from akm.agent_runtime.router import router as agent_router
from akm.agent_runtime.service import initialize_agent_runtime
from akm.markdown_kb_mcp import router as markdown_kb_mcp_router
from akm.key_pool import (
    list_keys, add_key, get_key, update_key_fields,
    set_status, remove_key,
    set_provider_models, key_model_list,
    get_usage_query_config, set_usage_query_config, update_usage_data, _safe_json_parse,
    _normalize_csv_models, resolve_upstream_model,
)
from akm.audit import (
    write_log_async,
    list_logs_async,
    count_logs_async,
    clean_logs_async,
    clean_log_bodies_async,
    AuditLogQueue,
)
from akm.config import load_config, save_config, resolve_http_proxy_url
from akm.agent import register_agent, unregister_agent, list_agents, load_custom_agents, get_agent
from akm.http_client_pool import HttpClientPoolManager
from akm.plugins.plugin_manager import PluginManager
from akm.db import get_keys_log_path

# 模块级插件管理器引用：在 lifespan 启动时指向已加载实例，
# 供服务端模板渲染函数读取插件菜单，避免依赖不存在的局部变量。
plugin_manager: "PluginManager | None" = None
from akm.error_log import write_error_log
from akm.health import HealthMonitor
from akm.usage_flags import (
    FLAG_CACHE_UNKNOWN,
    FLAG_COUNT_TOKENS_FALLBACK,
    FLAG_USAGE_FALLBACK_ADAPTER,
    FLAG_USAGE_ESTIMATED_LIGHT,
    FLAG_MISSING_USAGE_UPSTREAM,
    FLAG_LOOP_GUARD_TRIGGERED,
)
from akm.usage_query import execute_query_script
from akm.tasks.router import router as tasks_router
from akm.tasks.scheduler import TaskScheduler
from akm.flow.router import router as flow_router
from akm.request_source import extract_source


# ── 用量查询自动调度器 ─────────────────────────────────────

class _UsageQueryScheduler:
    """后台定时调度器：自动执行已开启用查的 key"""

    def __init__(self, app: FastAPI):
        self.app = app

    async def run(self) -> None:
        """后台循环，周期性检查并执行到期的用量查询"""
        while True:
            try:
                interval = max(10, int(load_config().get("usage_query_check_interval_sec", 60) or 60))
                await asyncio.sleep(interval)
                await self._check_and_query()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                # 后台任务异常若直接吞掉，用量查询会静默失效且无从排查
                logger.warning(f"后台用量查询调度异常：{exc}", exc_info=True)

    async def _check_and_query(self) -> None:
        """扫描所有 key，对到期未查询的执行用量查询，存储原始响应供前端 extractor 解析"""
        # 后台用量查询循环：读取/写入均为同步 SQLite，统一丢到线程池
        keys = await asyncio.to_thread(list_keys)
        for key in keys:
            interval_m = int(key.get("usage_query_interval_m", 0) or 0)
            # 开关与间隔已拆成两列：只有开关打开、且填了正的间隔才自动查询。
            # 关闭开关不再清空间隔，所以这里必须两个条件都判。
            if int(key.get("usage_query_enabled", 0) or 0) != 1:
                continue
            if interval_m <= 0:
                continue
            alias = key["alias"]
            config = await asyncio.to_thread(get_usage_query_config, alias, key.get("provider", ""))
            if config is None:
                continue
            script_raw = config.get("script", "")
            if not script_raw:
                continue
            # 检查上次查询时间是否已超过间隔
            queried_at_str = config.get("queried_at", "")
            if queried_at_str:
                try:
                    queried_at = datetime.strptime(queried_at_str, "%Y-%m-%d %H:%M:%S")
                    elapsed_m = (datetime.now() - queried_at.replace(tzinfo=None)).total_seconds() / 60
                    if elapsed_m < interval_m:
                        continue
                except (ValueError, TypeError):
                    pass
            # 执行查询
            try:
                script_cfg = json.loads(script_raw)
            except json.JSONDecodeError:
                continue
            result = await execute_query_script(key, script_cfg)
            # 存储完整原始结果（含 raw_response），前端渲染时用 extractor 解析展示
            await asyncio.to_thread(update_usage_data, alias, result)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：维护共享 HTTP 连接池，避免每次请求重新建立 TCP 连接"""
    load_custom_agents()  # 启动时加载自定义 Agent
    # 确保数据库及表存在（打包环境不经过 CLI，需要在此初始化）
    from akm.db import get_connection, init_db
    conn = get_connection()
    init_db(conn)
    conn.close()
    # 启动时自动维护本地数据目录：清理过期审计日志，并按配置清理更新包缓存 / 轮转文本日志
    from akm.cleanup import run_auto_maintenance
    run_auto_maintenance()
    # 加载配置（后续连接池、队列等参数均从此读取）
    cfg = load_config()
    # 菜单栏唤醒恢复会复用同一个 FastAPI 实例；先清理上一轮插件注册的
    # API 路由和静态挂载，避免旧依赖闭包在新插件实例之前抢先匹配请求。
    previous_plugin_manager = getattr(app.state, "plugin_manager", None)
    if previous_plugin_manager is not None:
        previous_plugin_manager.remove_registered_routes(app)
    # 初始化插件管理器
    global plugin_manager
    lifespan_plugin_manager = PluginManager()
    plugin_manager = lifespan_plugin_manager
    # 初始化连接已关闭，不能把它注入插件上下文；插件需自行获取短生命周期连接。
    await lifespan_plugin_manager.load_all(app)
    app.state.plugin_manager = lifespan_plugin_manager
    health_monitor = HealthMonitor()
    app.state.health_monitor = health_monitor
    health_task = asyncio.create_task(health_monitor.run_heartbeat())
    app.state.health_task = health_task
    audit_queue = AuditLogQueue(maxsize=max(1, int(cfg.get("audit_queue_maxsize", 512) or 512)))
    await audit_queue.start()
    app.state.audit_log_queue = audit_queue
    app.state.http_client_lock = asyncio.Lock()
    http_client = _build_http_client_pool_manager()
    app.state.http_client = http_client
    # 初始化 Agent Loop（依赖 plugin_manager 已就绪）；agent_enabled=false 时整体跳过，
    # 保持主进程干净：不建 AgentLoop、不注入 Agent 内置工具（/v1/agent 路由也一并取消注册）
    from akm.audit import write_log_async

    async def _agent_audit(data: dict) -> None:
        """Agent Loop 专用审计写入，来源标记为 agent，直接写 DB 不入队列"""
        try:
            await write_log_async(data)
        except Exception:
            logger.warning("[Server] 审计日志写入失败", exc_info=True)

    if load_config().get("agent_enabled", True):
        await initialize_agent_runtime(
            app,
            http_client,
            lifespan_plugin_manager,
            _agent_audit,
            logger,
        )
    # 用量查询自动调度器
    usage_query_scheduler = _UsageQueryScheduler(app)
    usage_scheduler_task = asyncio.create_task(usage_query_scheduler.run())
    app.state.usage_query_scheduler = usage_query_scheduler
    app.state.usage_scheduler_task = usage_scheduler_task
    # models.dev 目录后台同步：首次启动立即拉一次（新用户开箱有价格），
    # 之后按 models_dev_sync_interval_hours 定期刷新。
    # 之前这两个配置项只被读取、没有任何任务使用，等于死开关。
    from akm.models_dev import run_sync_loop as _models_dev_sync_loop

    models_dev_task = asyncio.create_task(_models_dev_sync_loop())
    app.state.models_dev_sync_task = models_dev_task
    # 通用定时任务调度器（scheduled_tasks 表）
    task_scheduler = TaskScheduler(app)
    await task_scheduler.start()
    app.state.task_scheduler = task_scheduler
    # 工作流引擎（/v1/flow）：建表 + 单例注入；flow_enabled=false 时整体跳过
    if load_config().get("flow_enabled", True):
        from akm.flow.db import init_flow_db
        from akm.flow.engine import WorkflowEngine

        init_flow_db()
        app.state.flow_engine = WorkflowEngine(app)
    try:
        yield
    finally:
        # 只清理当前这轮 lifespan 自己创建出来的对象，避免菜单栏重启时
        # 旧实例 shutdown 晚到，把新实例刚挂到 app.state 上的资源误停掉。
        # 必须卸载本轮 lifespan 自己创建的管理器，不能读取已被下一轮
        # lifespan 替换的模块级全局变量，否则旧线程退出时会误卸载新插件。
        await lifespan_plugin_manager.unload_all()

        await task_scheduler.stop()

        usage_scheduler_task.cancel()
        try:
            await usage_scheduler_task
        except asyncio.CancelledError:
            pass

        models_dev_task.cancel()
        try:
            await models_dev_task
        except asyncio.CancelledError:
            pass

        await audit_queue.stop()

        health_task.cancel()
        try:
            await health_task
        except asyncio.CancelledError:
            pass

        await http_client.aclose()


app = FastAPI(title="AI Key Manager", version=__version__, lifespan=lifespan)
# Agent 总开关（agent_config.agent_enabled，默认开）：关闭时不注册 /v1/agent 与 /agent 路由
if load_config().get("agent_enabled", True):
    app.include_router(agent_router)
app.include_router(tasks_router)
# Flow 总开关（agent_config.flow_enabled，默认开）：关闭时不注册 /v1/flow 路由
if load_config().get("flow_enabled", True):
    app.include_router(flow_router)
app.include_router(markdown_kb_mcp_router, prefix="/api/markdown-kb/mcp")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """全局异常处理：内部错误详情写入 error.log，客户端只返回通用提示"""
    write_error_log(
        source="server.global_exception",
        error=str(exc),
        traceback_str=traceback.format_exc(),
        request_path=str(request.url.path),
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误，请查看 error.log 了解详情"},
    )
logger = logging.getLogger("akm")


# 转发入口的 JSON 请求体上限。图片/长上下文请求正常在几 MB 量级，
# 这里只拦明显异常的（防一次 json() 把整个进程读爆）。
_MAX_JSON_BODY_BYTES = 64 * 1024 * 1024
DEFAULT_IMAGE_GENERATION_MODEL = "gpt-image-2"

# 转换告警码 -> 可读文案（供日志 API 补充派生字段）
_CONV_WARNING_LABELS = {
    "responses_include_not_fully_mapped": "include 未完整映射",
    "responses_store_not_mapped": "store 未映射",
    "responses_reasoning_summary_not_mapped": "reasoning.summary 未映射",
    "responses_parallel_tool_calls_not_mapped": "parallel_tool_calls 未映射",
}

# 静态文件与模板目录 — 兼容 py2app zip 打包
# py2app 打包后 __file__ 在 python312.zip 内，而模板/静态文件在外部 Resources/ 目录
if '.zip/' in __file__:
    _zip_idx = __file__.find('.zip/')
    _resources_root = os.path.dirname(os.path.dirname(__file__[:_zip_idx + 4]))
    _static_dir = os.path.join(_resources_root, 'static')
    _tpl_dir = os.path.join(_resources_root, 'templates')
else:
    _static_dir = os.path.join(os.path.dirname(__file__), "static")
    _tpl_dir = os.path.join(os.path.dirname(__file__), "templates")

if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

# 简易模板引擎 — 读取模板文件并做变量替换
import re as _re


def _build_trace_headers(request: Request) -> tuple[dict, str]:
    """提取请求头中的来源线索，并返回对象与 JSON 文本。"""
    trace_headers = {k.lower(): v for k, v in request.headers.items()}
    trace_keys = [
        "user-agent", "x-request-id", "x-stainless-os", "x-stainless-lang",
        "x-stainless-package-version", "x-stainless-runtime", "x-stainless-runtime-version",
        "x-forwarded-for", "x-real-ip", "origin", "referer", "host",
        # AKM 内部来源标记必须落库：`extract_source()` 只读 request_headers，
        # 白名单里没有这两个键时，插件/Agent 旁路请求即使带了标记也读不到 ——
        # 表现就是 markdown_kb 的向量化/摘要请求一直被归成「Python」。
        "x-akm-source", "x-akm-plugin",
    ]
    trace_headers_json = json.dumps(
        {k: trace_headers[k] for k in trace_keys if k in trace_headers},
        ensure_ascii=False,
    )
    return trace_headers, trace_headers_json


def _build_client_headers_for_log(request: Request) -> str:
    """提取客户端发起的全部请求头（敏感头脱敏后）为 JSON，供审计日志落库。

    与 _build_trace_headers 的白名单差异在于：这里记录完整头集合（保留键名、
    掩码敏感值），便于事后追溯客户端实际发了什么；而 request_headers 列
    继续承担白名单 + AKM 内部 flags 的职责，两者语义互不干扰。
    """
    raw = {k: v for k, v in request.headers.items()}
    return json.dumps(redact_headers(raw), ensure_ascii=False)


def _attempts_to_log(result: dict) -> str:
    """把 proxy 返回的逐次 key 尝试记录（attempts）序列化成审计日志用 JSON 文本。

    proxy 在每次尝试（成功或失败）后收集 key/provider/status/error/latency，
    result['attempts'] 为列表。这里转成稳定 JSON 落库，供「原始报错」tab 展示
    多个 key 各自的状态码与失败返回内容。
    """
    raw = result.get("attempts")
    if not raw:
        return ""
    try:
        if isinstance(raw, str):
            return raw[:120000]
        return json.dumps(raw, ensure_ascii=False, default=str)[:120000]
    except Exception:
        return ""


def _safe_request_body_for_log(body) -> str:
    """把请求体转换成适合审计日志落库的稳定 JSON 文本。

    设计目标：
    1. 普通 JSON 请求保持原样 `json.dumps`；
    2. multipart 请求中如果包含 bytes / 文件对象元组，不再直接触发序列化异常；
    3. 对文件内容只保留文件名、content_type、字节数等元信息，避免日志里塞入二进制大对象。
    """
    def _normalize(value):
        if isinstance(value, bytes):
            return {"__type__": "bytes", "size": len(value)}
        if isinstance(value, tuple) and len(value) >= 3 and isinstance(value[1], (bytes, bytearray)):
            return {
                "filename": value[0],
                "size": len(value[1]),
                "content_type": value[2],
            }
        if isinstance(value, dict):
            return {str(k): _normalize(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_normalize(v) for v in value]
        return value

    return json.dumps(_normalize(body), ensure_ascii=False)


def _image_supported_models_from_config(cfg: dict | None = None) -> list[str]:
    """从全局配置解析图片模型列表。"""
    config_data = cfg or load_config()
    raw = str(config_data.get("image_supported_models") or "gpt-image-2").strip()
    models = [item.strip() for item in raw.split(",") if item.strip()]
    return models or ["gpt-image-2"]


def _default_image_generation_model(cfg: dict | None = None) -> str:
    """返回图片接口默认回填使用的模型（取配置列表首项）。"""
    return _image_supported_models_from_config(cfg)[0]


def _image_request_timeout_seconds(cfg: dict | None = None) -> float:
    """返回图片生成/编辑请求使用的超时秒数。"""
    config_data = cfg or load_config()
    try:
        timeout = float(config_data.get("image_request_timeout_sec", 300) or 300)
    except (TypeError, ValueError):
        timeout = 300.0
    return max(30.0, timeout)


def _has_active_key_for_image_model(model: str) -> bool:
    """判断当前是否存在 active key 支持指定图片模型。"""
    target = str(model or "").strip()
    if not target:
        return False
    for key in list_keys():
        if key.get("status") != "active":
            continue
        if target in set(key_model_list(key)):
            return True
    return False


def _normalize_models_input(models: str) -> str:
    """规范模型输入，统一去除空白和多余逗号。"""
    return _normalize_csv_models(str(models or "").strip() or "*")


def _parse_provider_model_ids(payload: dict) -> list[str]:
    """从 `/models` 响应中提取模型 id 列表。

    兼容常见 OpenAI 风格：
    - {"data": [{"id": "gpt-4"}, ...]}
    - {"data": ["gpt-4", ...]}
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    seen = set()
    result = []
    for item in data:
        if isinstance(item, dict):
            model_id = str(item.get("id") or "").strip()
        else:
            model_id = str(item or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        result.append(model_id)
    return result


async def _fetch_provider_models(provider: str, api_key: str, base_url: str | None, auth_header: str) -> list[str]:
    """同步拉取指定 key 对应提供商的 `/models` 列表。

    这里显式复用 Agent 的 URL 拼接和认证头逻辑，避免管理侧与转发链路
    出现两套不一致的 provider 配置解释方式。
    """
    key_for_request = {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "auth_header": auth_header,
    }
    agent = get_agent(provider)
    url = agent.resolve_url(key_for_request, "models")
    headers = agent.build_headers(key_for_request, "models")
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code != 200:
        body = resp.text[:300].replace("\n", " ")
        raise ValueError(f"同步提供商模型列表失败: HTTP {resp.status_code} {body}".strip())
    try:
        payload = resp.json()
    except json.JSONDecodeError as exc:
        raise ValueError("同步提供商模型列表失败: 响应不是合法 JSON") from exc
    model_ids = _parse_provider_model_ids(payload)
    if not model_ids:
        raise ValueError("同步提供商模型列表失败: /models 未返回可识别的模型列表")
    return model_ids


async def _resolve_key_save_payload(body: dict, existing: dict | None = None) -> dict:
    """解析并校验 key 保存参数。

    仅当 `models='*'` 时才同步 provider 模型列表；
    显式自定义模型场景直接保存，不再额外请求 `/models`。
    """
    alias = str(body.get("alias") or (existing or {}).get("alias") or "").strip()
    provider = str(body.get("provider") or (existing or {}).get("provider") or "").strip()
    api_key = str(body.get("api_key") or (existing or {}).get("api_key") or "").strip()
    base_url = body.get("base_url")
    if base_url is None:
        base_url = (existing or {}).get("base_url") or None
    else:
        base_url = str(base_url).strip() or None
    default_auth_header = get_agent(provider).default_auth_header if provider else "Bearer {api_key}"
    auth_header_raw = body.get("auth_header")
    if auth_header_raw is not None and str(auth_header_raw).strip():
        auth_header = str(auth_header_raw).strip()
    else:
        auth_header = str(default_auth_header or "Bearer {api_key}").strip() or "Bearer {api_key}"
    priority = int(body.get("priority", (existing or {}).get("priority", 0)) or 0)
    models = _normalize_models_input(body.get("models", (existing or {}).get("models", "*")))

    if not alias or not provider or not api_key:
        raise ValueError("alias、provider、api_key 为必填项")

    if models == "*":
        provider_models = await _fetch_provider_models(provider, api_key, base_url, auth_header)
    else:
        # 显式模型列表不依赖 provider_models 匹配；这里主动清空，避免沿用旧 wildcard
        # 同步下来的模型缓存，导致管理台展示和后续排障时出现误导。
        provider_models = []
    return {
        "alias": alias,
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "auth_header": auth_header,
        "priority": priority,
        "models": models,
        "provider_models": provider_models,
    }

_PLUGIN_ICON_SVGS = {
    "book": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253"/></svg>',
    "prompt": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6.5 12h11M12 6.5v11M4 12a8 8 0 1016 0 8 8 0 00-16 0z"/></svg>',
    "plugin": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M17 14v6m-3-3h6M6 10h2a2 2 0 002-2V6a2 2 0 00-2-2H6a2 2 0 00-2 2v2a2 2 0 002 2zm10 0h2a2 2 0 002-2V6a2 2 0 00-2-2h-2a2 2 0 00-2 2v2a2 2 0 002 2zM6 20h2a2 2 0 002-2v-2a2 2 0 00-2-2H6a2 2 0 00-2 2v2a2 2 0 002 2z"/></svg>',
    "cube": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M20 7l-8-4-8 4m16 0l-8 4m8-4v10l-8 4m0-10L4 7m8 4v10M4 7v10l8 4"/></svg>',
    "chart": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 17v-6m-3 6V9m12 8v-9m-3 9v-4M4 21h16a1 1 0 001-1V4a1 1 0 00-1-1H4a1 1 0 00-1 1v16a1 1 0 001 1z"/></svg>',
    "database": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="9" ry="3"/><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3m18 7c0 1.66-4 3-9 3s-9-1.34-9-3m18-7c0 1.66-4 3-9 3s-9-1.34-9-3"/></svg>',
    "shield": '<svg class="w-4 h-4 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M20.618 5.984A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z"/></svg>',
}


def _plugin_svg_icon(name: str) -> str:
    """把插件 menu.icon 字符串名映射为内联 SVG，未知名称回退到默认 plugin 图标。"""
    return _PLUGIN_ICON_SVGS.get(str(name or "").strip(), _PLUGIN_ICON_SVGS["plugin"])


def _build_sidebar_plugin_menu(active: str = "") -> str:
    """服务端拼接已启用且有菜单��件的侧边栏条目 HTML（自研模板引擎无循环，故此在服务端拼好）。

    条目插在「插件」菜单项与「关于」之间。active 为 ``plugin:<name>`` 时，
    对应动态菜单项高亮，避免插件宿主页错误高亮静态「插件」管理入口。
    返回空串表示没有可展示的插件菜单。
    """
    try:
        items = plugin_manager.get_menu()
    except Exception:
        return ""
    if not items:
        return ""
    parts = []
    for it in items:
        name = str(it.get("name") or "")
        route = it.get("route") or f"/plugins/{it.get('name', '')}"
        title = it.get("title") or it.get("name", "")
        icon = _plugin_svg_icon(it.get("icon"))
        is_active = active == f"plugin:{name}"
        class_name = (
            "flex items-center gap-3 px-3 py-2 rounded text-sm text-indigo-400 "
            "bg-indigo-400/10 transition-colors cursor-pointer whitespace-nowrap overflow-hidden"
            if is_active
            else "flex items-center gap-3 px-3 py-2 rounded text-sm text-gray-400 "
            "hover:bg-surface-hover hover:text-strong transition-colors cursor-pointer whitespace-nowrap overflow-hidden"
        )
        parts.append(
            f'<a href="{route}" class="{class_name}">'
            f"{icon}<span class=\"sidebar-label\">{title}</span></a>"
        )
    return "\n".join(parts)


def _render_plugin_dashboard_card(plugin_name: str, card) -> str:
    """按「插件首页卡片」协议把插件的 dashboard_card() 返回值渲染为单张卡片 HTML。

    协议字段（均可选，缺省有兜底）：
    - id: 去重 ID，缺省用插件名（宿主在 _build_plugin_dashboard_cards_section 使用）；
    - icon: 图标名（_plugin_svg_icon 支持集合），缺省 "plugin"；
    - title: 卡片标题，缺省用插件名；
    - metrics: [{label, value}] 主指标网格，可为空；
    - recent_title: 最近记录区小标题（recent 非空时显示，缺省「最近记录」）；
    - recent: [{ts, text, detail}] 事件行（时间 / 文本 / 右对齐截断详情）；
    - empty_text: recent 为空时的占位文案；
    - actions: [{label, href}] 右侧操作链接，可为空。

    信任边界：插件返回的 HTML 片段不做转义——插件本就以本地代码运行
    且持有请求改写权，提供展示 HTML 不扩大威胁面。
    数值/文本字段以字符串渲染；字段缺失或类型不符按缺省处理，不抛异常。
    """
    if not isinstance(card, dict) or not card:
        return ""
    icon = _plugin_svg_icon(card.get("icon") or "plugin")
    title = str(card.get("title") or plugin_name or "插件")

    body_parts: list[str] = []
    # 主指标网格：复用 mk 记忆卡的 mk-mem 视觉样式
    metric_items = []
    for item in card.get("metrics") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "")
        value = item.get("value")
        value_html = str(value) if value is not None else ""
        metric_items.append(
            f'<div class="mk-mem-item"><div class="mk-mem-num">{value_html}</div>'
            f'<div class="mk-mem-label">{label}</div></div>'
        )
    if metric_items:
        body_parts.append('<span class="mk-memory-grid">' + "".join(metric_items) + "</span>")

    # 最近记录区：新在前（协议约定插件已排序），逐行渲染 ts + 文本 + 详情
    recent_rows = []
    for event in card.get("recent") or []:
        if not isinstance(event, dict):
            continue
        raw_ts = str(event.get("ts") or "")
        ts = raw_ts[5:16].replace("T", " ") if len(raw_ts) >= 16 else (raw_ts or "-")
        text = str(event.get("text") or "") or "-"
        detail = str(event.get("detail") or "") or "-"
        recent_rows.append(
            f'<div class="flex items-center justify-between gap-3 py-1.5 text-xs">'
            f'<span class="text-gray-400 whitespace-nowrap">{ts}</span>'
            f'<span class="text-gray-200 whitespace-nowrap">{text}</span>'
            f'<span class="text-gray-500 truncate text-right">{detail}</span>'
            f"</div>"
        )
    if recent_rows:
        recent_title = str(card.get("recent_title") or "最近记录")
        body_parts.append(
            '<div class="mt-2">'
            f'<div class="text-xs font-medium text-gray-400 mb-1">{recent_title}</div>'
            + "\n".join(recent_rows)
            + "</div>"
        )
    elif card.get("empty_text"):
        body_parts.append(
            f'<div class="py-1 text-xs text-gray-500">{str(card.get("empty_text"))}</div>'
        )

    if not body_parts:
        return ""
    action_links = []
    for action in card.get("actions") or []:
        if not isinstance(action, dict):
            continue
        label = str(action.get("label") or "")
        href = str(action.get("href") or "#")
        action_links.append(
            f'<a slot="actions" href="{href}" class="text-xs text-indigo-400 hover:text-indigo-300">{label}</a>'
        )
    return (
        f'<akm-plugin-card title="{title}" class="mk-memory-card">'
        f'<span slot="icon">{icon}</span>'
        f'<span slot="desc" class="block">{"".join(body_parts)}</span>'
        f'{"".join(action_links)}'
        f"</akm-plugin-card>"
    )


def _build_plugin_dashboard_cards_section(pm) -> str:
    """服务端拼接首页「插件卡片」区 HTML（通用插件首页卡片插槽）。

    遍历已加载且启用的插件：凡实现 ``dashboard_card() -> dict`` 的插件
    渲染为一张 akm-plugin-card；插件未加载/未启用/未实现该方法/抛异常/
    返回非 dict 或空 dict/与既有卡片 id 重复时自动跳过（单卡失败不拖垮整页）。
    卡片数为 0 时返回空串（首页不渲染该区，对旧版内核/旧插件天然兼容）。

    设计目的：插件增删改首页卡片只发插件更新，无需为每个卡片升级宿主内核。
    """
    try:
        plugins = dict(pm.plugins or {})
    except Exception:
        return ""
    rendered = []
    seen_ids: set[str] = set()
    for name in sorted(plugins.keys()):
        plugin = plugins.get(name)
        if plugin is None or not getattr(plugin, "enabled", False):
            continue
        build = getattr(plugin, "dashboard_card", None)
        if not callable(build):
            continue
        try:
            card = build()
        except Exception:
            # 单插件异常仅跳过该卡，避免影响首页整页渲染
            continue
        if not isinstance(card, dict) or not card:
            continue
        card_id = str(card.get("id") or name or "").strip()
        if not card_id or card_id in seen_ids:
            continue
        seen_ids.add(card_id)
        try:
            html = _render_plugin_dashboard_card(name, card)
        except Exception:
            continue
        if html:
            rendered.append(html)
    if not rendered:
        return ""
    return (
        '<div id="plugin-dashboard-cards" class="mt-6">'
        '<div class="plugin-cards-masonry">'
        + "".join(rendered)
        + "</div></div>"
    )


_ASSET_VERSION_CACHE: dict[str, object] = {"key": None, "value": ""}


def _static_asset_version() -> str:
    """生成静态资源破缓存版本号：``<版本>-<内容指纹>``。

    为什么不能只用 ``__version__``：日常迭代经常只改 ``akm-ui.js`` / 模板而不
    bump 版本号，此时 ``/static/akm-ui.js?v=0.1.57`` 的 URL 完全没变，浏览器
    会继续命中旧缓存 —— 表现是「代码明明改了，页面还是旧行为」。本机真实踩过：
    分页下拉已改成 ``akm-combobox``，但页面里仍是原生 ``<select>``。

    指纹只取静态目录里会被模板引用的文件（``.js`` / ``.css``），按
    「文件名 + 大小 + 修改时间」求和后取 16 进制。**不做全量内容哈希**：静态目录
    里有 apexcharts 这类 0.5MB 文件，每次渲染都读一遍会拖慢所有页面。
    文件元信息变化已足以覆盖「改了文件」这个场景。

    结果按「文件元信息快照」缓存：只有文件真的变了才重新计算，
    正常情况下每次请求只是一次字典查找。
    """
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    try:
        names = sorted(
            name
            for name in os.listdir(static_dir)
            if name.endswith((".js", ".css"))
        )
    except OSError:
        return __version__

    parts: list[str] = []
    for name in names:
        try:
            stat = os.stat(os.path.join(static_dir, name))
        except OSError:
            continue
        parts.append(f"{name}:{stat.st_size}:{int(stat.st_mtime)}")
    snapshot = "|".join(parts)

    if _ASSET_VERSION_CACHE.get("key") == snapshot:
        return str(_ASSET_VERSION_CACHE.get("value") or __version__)

    digest = hashlib.sha1(snapshot.encode("utf-8")).hexdigest()[:8]
    value = f"{__version__}-{digest}"
    _ASSET_VERSION_CACHE["key"] = snapshot
    _ASSET_VERSION_CACHE["value"] = value
    return value


def _render_template(name: str, **kwargs) -> str:
    """读取模板文件，替换 {{ var }} 占位符，支持 {% extends %}, {% include %}, {% block %}"""
    # 静态资源破缓存版本号：用「应用版本 + 静态目录内容指纹」。
    # 只写 __version__ 是不够的——日常迭代常常只改 akm-ui.js 而不 bump 版本号，
    # 此时 URL 不变，浏览器会继续用旧缓存，表现为「代码已改但页面还是旧行为」
    # （曾导致分页下拉改成 akm-combobox 后仍显示原生下拉）。
    kwargs.setdefault("asset_version", _static_asset_version())
    # 为所有页面统一注入当前应用版本，供 header/about 等模板直接展示。
    kwargs.setdefault("version", __version__)
    # 为所有页面统一注入侧边栏插件菜单片段（has_menu 插件，插在「插件」之后「关于」之前）。
    kwargs.setdefault("plugin_menu_html", _build_sidebar_plugin_menu(str(kwargs.get("active") or "")))
    _file_cache: dict[str, str] = {}

    def _load(path: str) -> str:
        if path not in _file_cache:
            full = os.path.join(_tpl_dir, path)
            with open(full, "r", encoding="utf-8") as f:
                _file_cache[path] = f.read()
        return _file_cache[path]

    def _resolve(tpl: str) -> str:
        content = _load(tpl)

        # 1. 处理 extends — 加载父模板原始内容再合并 block
        m = _re.search(r'\{%\s*extends\s+"([^"]+)"\s*%\}', content)
        if m:
            parent_raw = _load(m.group(1))
            # 先处理父模板中的 include
            def _inc(match):
                return _load(match.group(1))
            parent_raw = _re.sub(r'\{%\s*include\s+"([^"]+)"\s*%\}', _inc, parent_raw)

            # 收集子模板的所有 block
            blocks = {}
            for bm in _re.finditer(r'\{%\s*block\s+(\w+)\s*%\}(.*?)\{%\s*endblock\s*%\}', content, _re.DOTALL):
                blocks[bm.group(1)] = bm.group(2)

            # 替换父模板中的 block — 子模板有则替换，无则保留父模板内容
            def _replace_block(match):
                name = match.group(1)
                inner = match.group(2)
                if name in blocks:
                    return blocks[name]
                return inner
            content = _re.sub(
                r'\{%\s*block\s+(\w+)\s*%\}(.*?)\{%\s*endblock\s*%\}',
                _replace_block,
                parent_raw,
                flags=_re.DOTALL,
            )

        # 2. 处理 include（非 extends 情况下的 include）
        def _include(match):
            return _load(match.group(1))
        content = _re.sub(r'\{%\s*include\s+"([^"]+)"\s*%\}', _include, content)

        # 3. 清理残留的 block/endblock 标签
        content = _re.sub(r'\{%\s*block\s+\w+\s*%\}', '', content)
        content = _re.sub(r'\{%\s*endblock\s*%\}', '', content)

        # 4. 条件表达式
        def _cond(match):
            tv, var, val, fv = match.group(1), match.group(2), match.group(3), match.group(4)
            return tv if str(kwargs.get(var, '')) == val else fv
        content = _re.sub(
            r"\{\{\s*'([^']+)'\s+if\s+(\w+)\s*==\s*'([^']+)'\s+else\s+'([^']+)'\s*\}\}",
            _cond, content,
        )

        # 5. 变量替换
        content = _re.sub(
            r'\{\{\s*(\w+)\s*\}\}',
            lambda m: str(kwargs.get(m.group(1), '')),
            content,
        )

        return content

    return _resolve(name)


class _BoundedStreamCapture:
    """有界流式捕获器：保留头尾两段，中间超出部分用标记替代。

    设计目标：
    1. 避免长流把完整响应一直堆在内存里。
    2. 尽量保留 SSE 首尾信息，兼顾 usage 提取和事后排障。
    3. 当达到上限后继续消费流，但不再无限增长内存占用。
    """

    _TRUNCATED_TEMPLATE = "\n[... stream truncated by akm: omitted {omitted} bytes ...]\n"

    def __init__(self, max_bytes: int):
        self.max_bytes = max(1024, int(max_bytes or 262144))
        self._head_limit = max(512, self.max_bytes // 2)
        self._tail_limit = max(512, self.max_bytes - self._head_limit)
        self._head_parts: list[bytes] = []
        self._head_size = 0
        self._tail_parts: list[bytes] = []
        self._tail_size = 0
        self._total_seen = 0

    def append(self, chunk: bytes) -> None:
        """追加新分块：优先填充 head，超出后滚动维护 tail。"""
        data = chunk if isinstance(chunk, bytes) else bytes(chunk)
        if not data:
            return
        self._total_seen += len(data)

        remaining_head = self._head_limit - self._head_size
        if remaining_head > 0:
            head_piece = data[:remaining_head]
            if head_piece:
                self._head_parts.append(head_piece)
                self._head_size += len(head_piece)
            data = data[len(head_piece):]

        if not data:
            return

        self._tail_parts.append(data)
        self._tail_size += len(data)
        while self._tail_size > self._tail_limit and self._tail_parts:
            overflow = self._tail_size - self._tail_limit
            first = self._tail_parts[0]
            if len(first) <= overflow:
                self._tail_parts.pop(0)
                self._tail_size -= len(first)
            else:
                self._tail_parts[0] = first[overflow:]
                self._tail_size -= overflow

    def build_text(self) -> str:
        """生成供 token 提取和审计使用的截断文本。"""
        head = b"".join(self._head_parts)
        tail = b"".join(self._tail_parts)
        if self._total_seen <= self.max_bytes:
            return (head + tail).decode("utf-8", errors="replace")

        omitted = max(0, self._total_seen - len(head) - len(tail))
        marker = self._TRUNCATED_TEMPLATE.format(omitted=omitted).encode("utf-8")
        return (head + marker + tail).decode("utf-8", errors="replace")

    @property
    def truncated(self) -> bool:
        return self._total_seen > self.max_bytes


def _create_monitored_task(app: FastAPI, coro):
    """兼容旧逻辑的后台任务包装，当前仅保留给非审计类任务使用。"""
    monitor = getattr(app.state, "health_monitor", None)
    if monitor is not None:
        monitor.audit_task_started()

    async def _runner():
        ok = True
        try:
            await coro
        except Exception:
            ok = False
            raise
        finally:
            if monitor is not None:
                monitor.audit_task_finished(ok)

    return asyncio.create_task(_runner())


def _get_health_monitor(app: FastAPI) -> HealthMonitor | None:
    """统一获取健康监护实例，避免各链路散落 getattr 细节。"""
    monitor = getattr(app.state, "health_monitor", None)
    if isinstance(monitor, HealthMonitor):
        return monitor
    return None


def _runtime_memory_rss_bytes() -> int:
    """返回当前进程 RSS，按平台统一转换为字节。"""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    rss = int(getattr(usage, "ru_maxrss", 0) or 0)
    # macOS 返回字节，Linux 常见返回 KB；当前环境是 darwin，但这里保留兼容转换。
    if sys.platform.startswith("linux"):
        return rss * 1024
    return rss


def _count_open_fds() -> int | None:
    """尽量返回当前进程打开的 fd 数；当前平台不支持时返回 None。"""
    fd_dir = "/dev/fd"
    try:
        return len(os.listdir(fd_dir))
    except OSError:
        return None


def _build_runtime_debug_payload(app: FastAPI) -> dict:
    """构建轻量运行时快照，帮助复现“假死/卡死”时快速定责。"""
    monitor = _get_health_monitor(app)
    audit_queue = getattr(app.state, "audit_log_queue", None)
    http_client = getattr(app.state, "http_client", None)
    http_client_stats = (
        http_client.stats()
        if http_client is not None and getattr(http_client, "is_route_pool", False) is True
        else {}
    )
    if not isinstance(http_client_stats, dict):
        http_client_stats = {}
    return {
        "process": {
            "pid": os.getpid(),
            "platform": sys.platform,
            "python_version": sys.version.split()[0],
            "rss_bytes": _runtime_memory_rss_bytes(),
            "thread_count": threading.active_count(),
            "gc_counts": list(gc.get_count()),
            "open_fds": _count_open_fds(),
        },
        "health": monitor.detail_payload() if monitor is not None else {"status": "unknown", "reasons": [], "metrics": {}},
        "audit_queue": {
            "enabled": audit_queue is not None,
            "size": audit_queue.qsize() if audit_queue is not None else 0,
            "stopped": audit_queue.is_stopped() if audit_queue is not None else True,
            "worker_alive": audit_queue.worker_alive() if audit_queue is not None else False,
            "dropped": getattr(audit_queue, "dropped_count", 0),
            "failures": getattr(audit_queue, "failure_count", 0),
            "last_error": getattr(audit_queue, "last_error", ""),
        },
        "http_client": {
            "configured": http_client is not None,
            "class": http_client.__class__.__name__ if http_client is not None else "",
            **http_client_stats,
        },
    }


async def _submit_audit_log(app: FastAPI, data: dict) -> bool:
    """将审计日志提交到有界队列，并同步刷新监护指标。"""
    audit_queue = getattr(app.state, "audit_log_queue", None)
    monitor = _get_health_monitor(app)
    if audit_queue is None:
        if monitor is not None:
            monitor.audit_task_started()
        ok = True
        try:
            await write_log_async(data)
        except Exception:
            ok = False
            raise
        finally:
            if monitor is not None:
                monitor.audit_task_finished(ok)
        return True

    accepted = await audit_queue.submit(data)
    if monitor is not None:
        monitor.set_audit_backlog(
            pending=audit_queue.qsize(),
            dropped=audit_queue.dropped_count,
            failures=audit_queue.failure_count,
        )
    return accepted


def _build_http_client_pool_manager() -> HttpClientPoolManager:
    """构建按路由隔离的懒加载 HTTP client 池，并套用当前出站代理与连接池配置。"""
    cfg = load_config()
    proxy_url = resolve_http_proxy_url(cfg)
    # 连接池参数从配置读取，无配置时使用 HttpClientPoolManager 的默认值（8/2/64）
    max_connections = max(1, int(cfg.get("http_client_max_connections", 8) or 8))
    max_keepalive = max(0, int(cfg.get("http_client_max_keepalive", 2) or 2))
    max_pools = max(1, int(cfg.get("http_client_max_pools", 64) or 64))
    idle_ttl = max(30.0, float(cfg.get("http_client_idle_ttl_sec", 120.0) or 120.0))
    connect_timeout = max(1.0, float(cfg.get("http_client_connect_timeout_sec", 10.0) or 10.0))
    return HttpClientPoolManager(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive,
        max_pools=max_pools,
        idle_ttl_sec=idle_ttl,
        connect_timeout_sec=connect_timeout,
        proxy_url=proxy_url,
    )


async def _recreate_http_client_pool(app: FastAPI, reason: str, *, force: bool = False) -> bool:
    """软重建隔离 http_client 池，并通过锁避免并发请求重复执行该操作。

    force=True 供管理台「连接池」页面的手动重建与配置变更使用：跳过
    `should_recreate_http_client()` 的「上游连续失败次数」门槛（该计数由
    `record_http_client_recreated()` 在每次重建后清零）。它不是时限冷却，
    重建后上游仍连续失败时会再次自动触发。
    """
    lock = getattr(app.state, "http_client_lock", None)
    monitor = _get_health_monitor(app)
    if lock is None:
        lock = asyncio.Lock()
        app.state.http_client_lock = lock
    async with lock:
        if not force and monitor is not None and not monitor.should_recreate_http_client():
            return False
        old_client = getattr(app.state, "http_client", None)
        new_client = _build_http_client_pool_manager()
        app.state.http_client = new_client
        if old_client is not None:
            try:
                await old_client.aclose()
            except Exception:
                pass
        if monitor is not None:
            monitor.record_http_client_recreated(reason)
        return True


@app.get("/health")
async def health():
    """健康检查"""
    monitor = getattr(app.state, "health_monitor", None)
    if monitor is None:
        return {"status": "ok"}
    return monitor.live_payload()


@app.get("/health/live")
async def health_live():
    """存活探针：只回答进程是否仍在提供 HTTP 服务。"""
    monitor = getattr(app.state, "health_monitor", None)
    if monitor is None:
        return {"status": "ok"}
    return monitor.live_payload()


@app.get("/health/ready")
async def health_ready():
    """就绪探针：回答当前是否适合继续接收新流量。"""
    monitor = getattr(app.state, "health_monitor", None)
    if monitor is None:
        return {"status": "healthy", "ready": True, "reasons": []}
    body, status_code = monitor.ready_payload()
    return JSONResponse(status_code=status_code, content=body)


@app.get("/health/detail")
async def health_detail():
    """详细探针：返回聚合状态和关键运行时指标。"""
    monitor = getattr(app.state, "health_monitor", None)
    if monitor is None:
        return {"status": "healthy", "reasons": [], "metrics": {}}
    return monitor.detail_payload()


@app.get("/debug/runtime")
async def debug_runtime():
    """运行时诊断快照：用于排查“服务假活着”“整服卡死”等问题。"""
    return _build_runtime_debug_payload(app)


@app.get("/debug/runtime/history")
async def debug_runtime_history(limit: int = Query(default=50, ge=1, le=200)):
    """最近运行时事件环形缓冲：用于复盘自愈、退化和失败链路。"""
    monitor = _get_health_monitor(app)
    if monitor is None:
        return {"total_buffered": 0, "limit": limit, "events": []}
    return monitor.recent_events_payload(limit=limit)


def _get_route_pool(app: FastAPI) -> HttpClientPoolManager | None:
    """取当前按路由隔离的连接池管理器；未就绪或类型不符时返回 None。"""
    pool = getattr(app.state, "http_client", None)
    if pool is None or getattr(pool, "is_route_pool", False) is not True:
        return None
    return pool


def _build_pool_snapshot(app: FastAPI) -> dict | None:
    """构建连接池状态快照；管理器不可用时返回 None。"""
    pool = _get_route_pool(app)
    if pool is None:
        return None
    snapshot = pool.snapshot()
    return snapshot if isinstance(snapshot, dict) else None


def _pool_recent_events(app: FastAPI, limit: int = 20) -> list[dict]:
    """取最近运行时事件，供连接池页面展示操作/自愈轨迹。

    注意：这里不做按来源过滤 —— 连接池事件（`http_client.*`）之外的审计队列、
    DB 探针、健康状态变化等事件同样会返回，页面按事件名前缀着色区分。
    """
    monitor = _get_health_monitor(app)
    if monitor is None:
        return []
    payload = monitor.recent_events_payload(limit=limit)
    events = payload.get("events") if isinstance(payload, dict) else None
    return list(events or [])


@app.get("/api/pool/status")
async def api_pool_status():
    """连接池状态：聚合指标 + 每个上游路由池的实时连接与排队明细。"""
    snapshot = _build_pool_snapshot(app)
    if snapshot is None:
        return JSONResponse(status_code=503, content={"ok": False, "error": "HTTP 连接池未就绪"})
    return {"ok": True, "snapshot": snapshot, "events": _pool_recent_events(app)}


@app.post("/api/pool/action")
async def api_pool_action(request: Request):
    """连接池运维动作：清理空闲连接 / 回收空闲池 / 关闭单个池 / 重建连接池。

    每次动作后返回最新快照，前端无需再补一次请求即可刷新页面。
    """
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"ok": False, "error": "请求体必须是 JSON 对象"})
    action = str(body.get("action") or "").strip()
    allowed = {"close_idle_connections", "evict_idle_pools", "close_pool", "rebuild"}
    if action not in allowed:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"不支持的动作: {action or '(空)'}"})

    pool = _get_route_pool(app)
    if pool is None and action != "rebuild":
        return JSONResponse(status_code=503, content={"ok": False, "error": "HTTP 连接池未就绪"})

    result: dict = {}
    message = ""
    try:
        if action == "close_idle_connections":
            result = await pool.close_idle_connections()
            message = (
                f"已关闭 {result.get('closed_connections', 0)} 条空闲连接"
                f"（涉及 {result.get('affected_pools', 0)} 个路由池）"
            )
        elif action == "evict_idle_pools":
            result = await pool.evict_idle_pools()
            message = f"已回收 {result.get('evicted_pools', 0)} 个空闲路由池"
        elif action == "close_pool":
            pool_key = str(body.get("pool_key") or "").strip()
            if not pool_key:
                return JSONResponse(status_code=400, content={"ok": False, "error": "缺少 pool_key"})
            closed = await pool.close_pool(pool_key)
            result = {"pool_key": pool_key, "closed": closed}
            message = "已关闭该路由池" if closed else "该路由池已不存在"
        else:  # rebuild
            recreated = await _recreate_http_client_pool(
                app, "admin.pool_rebuild", force=True
            )
            result = {"recreated": bool(recreated)}
            message = "连接池已重建" if recreated else "连接池重建未生效（实例未就绪）"
    except Exception as exc:
        write_error_log(
            source="server.pool_action",
            error=f"连接池操作失败({action}): {exc}",
            traceback_str=traceback.format_exc(),
        )
        return JSONResponse(status_code=500, content={"ok": False, "error": f"操作失败: {exc}"})

    snapshot = _build_pool_snapshot(app)
    return {
        "ok": True,
        "action": action,
        "result": result,
        "message": message,
        "snapshot": snapshot,
        "events": _pool_recent_events(app),
    }


@app.get("/api/version")
async def api_version():
    """返回当前应用版本，供前端页面和外部脚本统一读取。"""
    return {"version": __version__}


@app.get("/favicon.ico")
@app.get("/logo.png")
async def favicon():
    """提供 logo 作为网页图标"""
    # 开发环境：项目根目录；打包环境：Resources 目录
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "logo.png"),
    ]
    if hasattr(sys, "frozen") or "Python" not in sys.executable:
        candidates.insert(0, os.path.join(os.path.dirname(sys.executable), "..", "Resources", "logo.png"))
    for path in candidates:
        if os.path.exists(path):
            return FileResponse(path, media_type="image/png")
    return Response(status_code=404)


# ── Key 管理 API ───────────────────────────────────────────

def _mask_key(api_key: str) -> str:
    """脱敏显示 API key，只保留前 8 位"""
    if not api_key:
        return ""
    return api_key[:8] + "..." if len(api_key) > 8 else api_key


def _sanitize_key_snapshot(key: dict | None) -> dict:
    """生成适合写入 keys.log 的 Key 审计快照，显式排除敏感字段。"""
    if not isinstance(key, dict):
        return {}
    return {
        "alias": str(key.get("alias") or ""),
        "provider": str(key.get("provider") or ""),
        "base_url": str(key.get("base_url") or ""),
        "models": str(key.get("models") or ""),
        "provider_models": key.get("provider_models") if isinstance(key.get("provider_models"), list) else [],
        "auth_header": str(key.get("auth_header") or ""),
        "priority": int(key.get("priority", 0) or 0),
        "status": str(key.get("status") or ""),
    }


def _write_key_change_log(event: str, alias: str, details: dict | None = None) -> None:
    """将 Key 配置/状态审计事件追加写入 ~/.akm/keys.log。"""
    payload = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "category": "key_audit",
        "scope": "configuration",
        "event": str(event or "unknown"),
        "alias": str(alias or ""),
        "details": details or {},
    }
    try:
        # 审计写入失败不该把「Key 已成功入库」的请求变成 500
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(get_keys_log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception as exc:
        logger.warning(f"keys.log 写入失败（{event} / {alias}）：{exc}")


def _load_keys_with_latency() -> tuple[list[dict], list]:
    """同步加载 Key 列表与「每个 Key 近 10 次成功请求的平均延迟」。

    单独抽成同步函数是为了能整体丢进 ``asyncio.to_thread``：这里全是同步
    SQLite 读取（keys 表 + audit_logs 聚合），直接在事件循环里跑会阻塞其它请求。
    返回 ``(keys, latency_rows)``，由调用方组装响应。
    """
    keys = list_keys()
    from akm.db import get_connection

    conn = get_connection()
    try:
        latency_rows = conn.execute(
            """
            SELECT
                k.alias AS alias,
                (
                    SELECT AVG(x.latency_ms)
                    FROM (
                        SELECT latency_ms
                        FROM audit_logs
                        WHERE key_alias = k.alias AND status_code = 200 AND latency_ms > 0
                        ORDER BY id DESC
                        LIMIT 10
                    ) AS x
                ) AS recent_avg_latency_ms,
                (
                    SELECT COUNT(1)
                    FROM (
                        SELECT 1
                        FROM audit_logs
                        WHERE key_alias = k.alias AND status_code = 200 AND latency_ms > 0
                        ORDER BY id DESC
                        LIMIT 10
                    ) AS y
                ) AS recent_latency_sample_count
            FROM keys AS k
            """
        ).fetchall()
    finally:
        # 聚合查询失败时也必须归还连接
        conn.close()
    return keys, latency_rows


@app.get("/api/keys")
async def api_list_keys():
    """列出所有 key（api_key 脱敏）"""
    # 该接口要读 keys 表并对 audit_logs 做「每 Key 近 10 次延迟」聚合，全是同步
    # SQLite IO；直接跑在 async 路由里会阻塞事件循环。统一丢到线程池执行，
    # 与 /api/stats、models.dev 同步等处的既有做法保持一致。
    keys, latency_rows = await asyncio.to_thread(_load_keys_with_latency)
    latency_map = {
        row["alias"]: {
            "recent_avg_latency_ms": round(float(row["recent_avg_latency_ms"]), 1)
            if row["recent_avg_latency_ms"] is not None else None,
            "recent_latency_sample_count": int(row["recent_latency_sample_count"] or 0),
        }
        for row in latency_rows
    }
    for k in keys:
        k["api_key"] = _mask_key(k["api_key"])
        latency = latency_map.get(k["alias"], {})
        k["recent_avg_latency_ms"] = latency.get("recent_avg_latency_ms")
        k["recent_latency_sample_count"] = latency.get("recent_latency_sample_count", 0)
        # 用量查询结果
        usage_data_raw = k.pop("usage_data", "") or ""
        k["usage_data"] = _safe_json_parse(usage_data_raw) if usage_data_raw else None
        k["usage_queried_at"] = k.pop("usage_queried_at", "") or ""
        k["usage_error"] = k.pop("usage_error", "") or ""
        k["usage_query_interval_m"] = int(k.pop("usage_query_interval_m", 0) or 0)
        # 用量查询开关独立返回：前端据此决定是否渲染用量行、以及开关的初始状态
        k["usage_query_enabled"] = bool(int(k.pop("usage_query_enabled", 0) or 0))
    return {"data": keys}


@app.post("/api/keys")
async def api_add_key(request: Request):
    """添加一个新的 API key"""
    body = await request.json()

    try:
        payload = await _resolve_key_save_payload(body)
        add_key(
            alias=payload["alias"],
            provider=payload["provider"],
            api_key=payload["api_key"],
            base_url=payload["base_url"],
            models=payload["models"],
            provider_models=payload["provider_models"],
            auth_header=payload["auth_header"],
            priority=payload["priority"],
        )
        created = get_key(payload["alias"])
        _write_key_change_log(
            event="key.config.created",
            alias=payload["alias"],
            details={
                "after": _sanitize_key_snapshot(created),
                "api_key_updated": True,
            },
        )
        return {"ok": True, "alias": payload["alias"], "provider_models_count": len(payload["provider_models"])}
    except ValueError as e:
        message = str(e)
        status_code = 409 if "已存在" in message else 400
        return JSONResponse(status_code=status_code, content={"detail": message})


@app.put("/api/keys/{alias:path}")
async def api_update_key(alias: str, request: Request):
    """更新 key 的配置（api_key、priority、base_url、models、auth_header）"""
    existing = get_key(alias)
    if existing is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})

    body = await request.json()

    try:
        payload = await _resolve_key_save_payload(body, existing)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})

    before = _sanitize_key_snapshot(existing)

    # 单事务写入：中途失败不会留下「改了一半」的配置
    update_key_fields(
        alias,
        provider=payload["provider"],
        base_url=payload["base_url"] or "",
        auth_header=payload["auth_header"],
        models=payload["models"],
        priority=payload["priority"],
        provider_models=payload["provider_models"],
        api_key=payload["api_key"] if ("api_key" in body and body.get("api_key")) else None,
    )

    after = get_key(alias)
    _write_key_change_log(
        event="key.config.updated",
        alias=alias,
        details={
            "before": before,
            "after": _sanitize_key_snapshot(after),
            "api_key_updated": bool("api_key" in body and body.get("api_key")),
        },
    )

    return {"ok": True, "alias": alias, "provider_models_count": len(payload["provider_models"])}


@app.patch("/api/keys/{alias:path}/status")
async def api_toggle_status(alias: str, request: Request):
    """切换 key 状态（active / disabled）"""
    existing = get_key(alias)
    if existing is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})

    body = await request.json()
    status = body.get("status", "active")
    if status not in ("active", "disabled"):
        return JSONResponse(status_code=400, content={"detail": "status 必须为 active 或 disabled"})

    before_status = existing.get("status", "")
    set_status(alias, status)
    _write_key_change_log(
        event="key.status.changed",
        alias=alias,
        details={
            "before_status": before_status,
            "after_status": status,
        },
    )
    return {"ok": True, "alias": alias, "status": status}


@app.delete("/api/keys/{alias:path}")
async def api_delete_key(alias: str):
    """删除指定 key"""
    existing = get_key(alias)
    if remove_key(alias):
        _write_key_change_log(
            event="key.config.deleted",
            alias=alias,
            details={
                "before": _sanitize_key_snapshot(existing),
            },
        )
        return {"ok": True, "alias": alias}
    return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})


@app.post("/api/keys/{alias:path}/test")
async def api_test_key(alias: str, request: Request):
    """测试 key 连通性。

    可选 body：{"api_path": "chat/completions|responses|messages", "model": "..."}。
    不传时保持原行为（按供应商能力选主接口、取模型列表第一项）。
    """
    key = get_key(alias)
    if key is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})
    api_path = None
    model = None
    # body 是可选的：老调用方不带 body 也能正常工作
    try:
        body = await request.json()
    except Exception:
        body = {}
    if isinstance(body, dict):
        api_path = str(body.get("api_path") or "").strip() or None
        model = str(body.get("model") or "").strip() or None
    result = await test_key_connectivity(key, api_path=api_path, model=model)
    return result


@app.get("/api/keys/export")
async def api_export_keys():
    """导出所有 Key 配置（含完整 api_key），用于备份迁移"""
    # 读取 + 逐个解密全部 Key 属于同步 SQLite/CPU 工作，丢到线程池执行
    keys = await asyncio.to_thread(list_keys)
    # 导出仅保留持久化字段，避免把 model_list 这类派生字段混入备份。
    full_keys = []
    for k in keys:
        full = await asyncio.to_thread(get_key, k["alias"])
        if full:
            full.pop("model_list", None)
            full_keys.append(full)
    return {"data": full_keys}


@app.post("/api/keys/refresh-models")
async def api_refresh_key_provider_models():
    """批量刷新所有 key 的提供商模型列表。"""
    refreshed = 0
    failed = []
    for key in await asyncio.to_thread(list_keys):
        try:
            before_models = list(key.get("provider_models") or [])
            provider_models = await _fetch_provider_models(
                key.get("provider", ""),
                key.get("api_key", ""),
                key.get("base_url") or None,
                key.get("auth_header") or "Bearer {api_key}",
            )
            set_provider_models(key["alias"], provider_models)
            _write_key_change_log(
                event="key.models.refresh_succeeded",
                alias=key["alias"],
                details={
                    "before_provider_models": before_models,
                    "after_provider_models": provider_models,
                    "before_count": len(before_models),
                    "after_count": len(provider_models),
                },
            )
            refreshed += 1
        except ValueError as exc:
            _write_key_change_log(
                event="key.models.refresh_failed",
                alias=key["alias"],
                details={
                    "error": str(exc),
                },
            )
            failed.append({
                "alias": key["alias"],
                "error": str(exc),
            })
    return {
        "ok": not failed,
        "refreshed": refreshed,
        "failed": failed,
    }


# ── 用量查询 API ────────────────────────────────────────────

@app.get("/api/keys/{alias:path}/usage-config")
async def api_get_usage_config(alias: str):
    """获取指定 key 的用量查询配置"""
    existing = get_key(alias)
    if existing is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})
    config = get_usage_query_config(alias, existing.get("provider", ""))
    return {"ok": True, "data": config}


@app.patch("/api/keys/{alias:path}/usage-config")
async def api_set_usage_config(alias: str, request: Request):
    """设置指定 key 的用量查询配置（开关 / 脚本 / 查询间隔）"""
    existing = get_key(alias)
    if existing is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})
    body = await request.json()
    script = body.get("script") if "script" in body else None
    interval_m = body.get("interval_m") if "interval_m" in body else None
    query_endpoint = body.get("query_endpoint") if "query_endpoint" in body else None
    # enabled 与 interval_m 互不影响：前端关掉开关时不再顺手把间隔写成 0
    enabled = body.get("enabled") if "enabled" in body else None
    if enabled is not None:
        enabled = bool(enabled)
    set_usage_query_config(
        alias,
        script=script,
        interval_m=interval_m,
        query_endpoint=query_endpoint,
        enabled=enabled,
    )
    config = get_usage_query_config(alias)
    return {"ok": True, "data": config}


@app.post("/api/keys/{alias:path}/usage-query")
async def api_query_key_usage(alias: str):
    """手动触发一次用量查询"""
    key = get_key(alias)
    if key is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})

    config = get_usage_query_config(alias)
    if config is None:
        return JSONResponse(status_code=400, content={"detail": "用量查询配置不存在"})

    script_raw = config.get("script", "")
    try:
        script_cfg = json.loads(script_raw)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "用量查询脚本 JSON 解析失败"})

    http_client = None
    if hasattr(app.state, "http_client") and app.state.http_client is not None:
        pool = app.state.http_client
        http_client = await pool.get_client(
            provider=key.get("provider", ""),
            key_alias=alias,
            model="usage_query",
            api_path="usage",
        )

    try:
        result = await execute_query_script(key, script_cfg, http_client)
        update_usage_data(alias, result)
        return {"ok": True, "data": result}
    except Exception as e:
        write_error_log(
            source="usage_query.execute",
            error=str(e),
            request_path=f"/api/keys/{alias}/usage-query",
            extra={"alias": alias},
        )
        result = {"ok": False, "error": "用量查询失败，请查看 error.log 了解详情"}
        update_usage_data(alias, result)
        return {"ok": False, "error": "用量查询失败，请查看 error.log 了解详情"}


@app.post("/api/keys/{alias:path}/usage-data")
async def api_update_usage_data(alias: str, request: Request):
    """前端 extractor 执行后将结果写库"""
    key = get_key(alias)
    if key is None:
        return JSONResponse(status_code=404, content={"detail": f"Key '{alias}' 不存在"})
    body = await request.json()
    usage_data = body.get("usage_data", {})
    update_usage_data(alias, usage_data)
    return {"ok": True}


@app.post("/api/keys/usage-query-all")
async def api_query_all_keys_usage():
    """批量触发所有已配置用量查询的 key（仅执行，不阻塞返回）"""
    keys = await asyncio.to_thread(list_keys)
    queried = 0
    results = []

    for key in keys:
        config = await asyncio.to_thread(get_usage_query_config, key["alias"])
        if config is None or not config.get("script"):
            continue
        # 只批量刷新「开关已打开」的 Key（开关与间隔已拆成两列，
        # 间隔 > 0 但开关关掉的 Key 不应被内部批量查询带上）
        if not config.get("enabled"):
            continue
        interval_m = config.get("interval_m", 0)
        if interval_m <= 0:
            continue
        try:
            script_cfg = json.loads(config["script"])
        except json.JSONDecodeError:
            continue

        result = await execute_query_script(key, script_cfg)
        update_usage_data(key["alias"], result)
        results.append({"alias": key["alias"], "ok": result.get("ok", False)})
        queried += 1

    return {"ok": True, "queried": queried, "results": results}


# ── 统计 API ───────────────────────────────────────────────

def _extract_tokens(response_body: str) -> dict | None:
    """从响应体中提取 token 用量，兼容 chat/completions 和 responses 格式"""
    if not response_body:
        return None

    def _parse_usage(usage: dict) -> dict | None:
        return _parse_usage_metrics_object(usage)

    # 1. 尝试直接解析为 JSON
    try:
        data = json.loads(response_body)
        usage = data.get("usage", {})
        result = _parse_usage(usage)
        if result:
            return result
    except (json.JSONDecodeError, TypeError):
        pass

    # 2. 尝试解析 SSE 流式响应（多行 data: {...} 格式）
    state = {
        "usage": None,
        "msg_input_tokens": 0,
        "msg_output_tokens": 0,
        "msg_cached_tokens": 0,
        # Anthropic Messages 的 cache_creation_input_tokens（缓存写入量），
        # 早期 state 没有这一项，导致该列始终写 0。
        "msg_cache_creation_tokens": 0,
    }
    for line in response_body.split("\n"):
        line = line.strip()
        if line.startswith("data: ") and not line.startswith("data: [DONE]"):
            try:
                chunk = json.loads(line[6:])
                _update_sse_usage_state(state, chunk)
            except (json.JSONDecodeError, TypeError):
                pass
    return _build_tokens_from_sse_usage_state(state)


# ── 换模型检测（上游实际返回的 model 与请求是否一致）──────────

# 模型名尾部的版本/日期后缀，比较时去掉（gpt-5.6-luna-2026-07-09 ≈ gpt-5.6-luna）
_MODEL_DATE_SUFFIX_RE = re.compile(r"[-_](?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4}|\d{3,4})$")


def _normalize_model_for_compare(model: str) -> str:
    """归一化模型名用于一致性比较：小写、去 vendor 前缀、去日期后缀。

    中转站常见两种无害差异，必须归一后再比，否则会满屏误报：
    - ``deepseek/deepseek-v4.1-flash`` 与 ``deepseek-v4.1-flash``（vendor 前缀）
    - ``gpt-5.6-luna-2026-07-09`` 与 ``gpt-5.6-luna``（日期后缀）
    """
    text = str(model or "").strip().lower()
    if not text:
        return ""
    bare = text.split("/")[-1]
    return _MODEL_DATE_SUFFIX_RE.sub("", bare)


def _is_model_mismatch(request_model: str, response_model: str) -> int | None:
    """判断上游是否换了模型，返回三态。

    - ``None``：响应里没有 model 字段（无法判断）。**绝不能返回 0**，
      否则「没证据」会被统计当成「确认一致」。
    - ``0``：归一后一致
    - ``1``：不一致（请求模型被换掉）
    """
    if not str(response_model or "").strip():
        return None
    left = _normalize_model_for_compare(request_model)
    right = _normalize_model_for_compare(response_model)
    if not left or not right:
        return None
    return 0 if left == right else 1


def _extract_response_model(payload) -> str:
    """从上游响应里提取 model 名，兼容 chat / responses / messages 三种协议。

    三种协议 model 字段的位置不同：
    - Chat / Messages 非流式：顶层 ``model``
    - Responses：``response.model``
    - Messages 流式：``message.model``（message_start 事件）
    """
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (json.JSONDecodeError, ValueError, TypeError):
            return ""
    if not isinstance(payload, dict):
        return ""
    for key in ("model",):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for container in ("response", "message"):
        inner = payload.get(container)
        if isinstance(inner, dict):
            value = inner.get("model")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""



def _extract_billing_usage(usage: dict) -> dict | None:
    """取出中转包装在 ``billing_usage.openai_usage`` 里的内层用量。

    背景：new-api 系中转会把 OpenAI 上游返回的用量原样塞进
    ``usage.billing_usage.openai_usage``，而外层 Anthropic 字段
    （``cache_read_input_tokens`` / ``cache_creation_input_tokens``）会被填成 0。
    只读外层就会把「缓存命中」记成 0，因此这里把内层单独取出来解析。
    """
    if not isinstance(usage, dict):
        return None
    billing = usage.get("billing_usage")
    if not isinstance(billing, dict):
        return None
    inner = billing.get("openai_usage")
    if not isinstance(inner, dict) or not inner:
        return None
    # 防御：内层若又带 billing_usage 会形成递归，这里直接放弃使用外层包装。
    if "billing_usage" in inner:
        return None
    return inner


def _pick_usage_int(usage: dict, keys: tuple[str, ...]) -> int:
    """按给定字段名顺序取第一个正整数，取不到返回 0。

    不同上游对同一语义用的字段名不一致：
    - Anthropic 官方 Messages：``cache_read_input_tokens`` / ``cache_creation_input_tokens``；
    - OpenAI / 兼容实现：``cached_tokens`` / ``cache_creation_tokens``。

    早期实现只认其中一种写法，导致另一种上游的缓存数据被整体漏记，
    这里统一按优先级兼容，避免再按 provider 猜字段名。
    """
    if not isinstance(usage, dict):
        return 0
    for key in keys:
        value = usage.get(key)
        if not value:
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0


def _is_cache_unknown(usage: dict) -> bool:
    """判断上游是否**明确表示缓存数据不可知**。

    背景：部分中转（本机实测 ``deepseek-v4.1-flash``）在 usage 里只回一个
    ``magpie_cache_unknown: true``，完全不提供 ``cached_tokens`` /
    ``cache_read_input_tokens`` / ``*_details`` 任何缓存字段。此时把缓存记成 0
    是**错的**——0 的语义是「确认没有命中」，而这里真实情况是「上游不上报」。
    两者在日志页看起来一模一样，用户会误以为缓存失效、去排查代理链路。

    因此这里显式识别该标记，让上层把 cached_tokens 记成 None（未知），
    日志页显示 ``-`` 而不是 0，统计页也不把它算进缓存命中率的分母。
    """
    if not isinstance(usage, dict):
        return False

    # 上游可能把标记放在顶层，也可能塞进 billing_usage 内层。
    for source in (usage, _extract_billing_usage(usage)):
        if isinstance(source, dict) and source.get("magpie_cache_unknown") is True:
            return True
    return False


def _parse_usage_metrics_object(usage: dict) -> dict | None:
    """从 usage 对象提取 token 数，统一兼容 chat、responses 与 messages 字段。

    这里抽成独立函数，是为了让“完整响应文本解析”和“流式增量解析”共用同一套口径，
    避免一个链路判定为真实 usage、另一个链路却退化成 EST。

    统一口径约定：
    1. `prompt_tokens` 始终表示“可再减去 cached_tokens 的总输入”；
    2. 因此 Anthropic Messages 的 `input_tokens` 需要先补回
       `cache_read_input_tokens`，再映射到统一的 `prompt_tokens`；
    3. 这样统计页和日志页都可以继续只认统一列，不必再按 provider 猜 token 语义。
    """
    if not isinstance(usage, dict):
        return None

    has_explicit_usage = any(
        key in usage
        for key in (
            "total_tokens",
            "prompt_tokens",
            "completion_tokens",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "prompt_tokens_details",
            "input_tokens_details",
        )
    )
    if not has_explicit_usage:
        return None

    # 缓存字段名在不同上游不一致，统一走 _pick_usage_int 兼容。
    # 说明：外层 Anthropic 字段被中转填 0 时，真实值可能只存在于
    # billing_usage.openai_usage；内层与顶层用同一套优先级，取到即用。
    billing = _extract_billing_usage(usage)
    cache_keys = ("cache_read_input_tokens", "cached_tokens")
    creation_keys = ("cache_creation_input_tokens", "cache_creation_tokens")

    total = usage.get("total_tokens", 0) or (billing or {}).get("total_tokens", 0) or 0
    completion = (
        usage.get("completion_tokens", 0)
        or usage.get("output_tokens", 0)
        or (billing or {}).get("completion_tokens", 0)
        or (billing or {}).get("output_tokens", 0)
        or 0
    )

    cache_creation = _pick_usage_int(usage, creation_keys)
    if not cache_creation and billing:
        cache_creation = _pick_usage_int(billing, creation_keys)

    cached = _pick_usage_int(usage, cache_keys)
    # Chat 系常把命中量放在 *_details.cached_tokens，作为最后一级兜底。
    if not cached:
        for key in ("prompt_tokens_details", "input_tokens_details"):
            details = usage.get(key)
            if isinstance(details, dict):
                cached = _pick_usage_int(details, ("cached_tokens",))
                if cached:
                    break
    if not cached and billing:
        for key in ("prompt_tokens_details", "input_tokens_details"):
            details = billing.get(key)
            if isinstance(details, dict):
                cached = _pick_usage_int(details, ("cached_tokens",))
                if cached:
                    break

    # 上游明确表示缓存不可知（如 ``magpie_cache_unknown: true``）时，
    # cached 记 None 而不是 0：0 表示「确认没命中」，None 表示「上游不上报」。
    # 两者在日志页要能区分（- vs 0），统计页也不该把未知算进命中率分母。
    cache_unknown = _is_cache_unknown(usage)
    if cache_unknown and cached == 0:
        cached = None

    prompt = usage.get("prompt_tokens", 0) or (billing or {}).get("prompt_tokens", 0) or 0
    if not prompt:
        prompt = usage.get("input_tokens", 0) or (billing or {}).get("input_tokens", 0) or 0
        # input_tokens 的语义在不同上游不一样，必须区分：
        # - Anthropic 官方 Messages：放的是「未命中缓存的净输入」，
        #   且顶层一定有 cache_read_input_tokens 字段（可能是 0），需要补回 cached；
        # - 中转（如 new-api 把 Messages 转成 OpenAI chat 再调上游）：
        #   input_tokens 已经是「总输入」，此时再补 cached 会把输入重复加大。
        # 用两个信号判定：只有「顶层显式带 cache_read_input_tokens」且
        # 「内层 billing_usage 不存在」时才按净输入处理。
        # cached 可能是 None（上游标记缓存未知），这里必须显式判空，
        # 否则 None > 0 会抛 TypeError 把整个 usage 解析打挂。
        if "cache_read_input_tokens" in usage and billing is None and (cached or 0) > 0:
            prompt += cached
    if total == 0 and (prompt > 0 or completion > 0):
        total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": cached,
        "cache_creation_tokens": cache_creation,
    }


def _build_tokens_from_sse_usage_state(state: dict) -> dict | None:
    """把 SSE 增量解析过程中收集到的 usage 状态整理成统一 token 结构。"""
    usage = state.get("usage")
    if usage:
        parsed = _parse_usage_metrics_object(usage)
        if parsed:
            # messages SSE 常见情况：message_delta.usage 只有 output_tokens，
            # input_tokens 需要从 message_start.message.usage 补齐。
            msg_input_tokens = int(state.get("msg_input_tokens", 0) or 0)
            msg_cached_tokens = int(state.get("msg_cached_tokens", 0) or 0)
            msg_creation_tokens = int(state.get("msg_cache_creation_tokens", 0) or 0)
            if parsed.get("prompt_tokens", 0) == 0 and msg_input_tokens > 0:
                # messages SSE 的 message_start 里记录的是净输入，
                # 这里需要和缓存命中量合并后，才能恢复成统一口径下的总输入 prompt_tokens。
                parsed["prompt_tokens"] = msg_input_tokens + msg_cached_tokens
                parsed["total_tokens"] = parsed.get("prompt_tokens", 0) + parsed.get("completion_tokens", 0)
            # 缓存量以 state 为准：message_delta 常只带 output_tokens，
            # 真正的 cache_read/cache_creation 在 message_start 里，
            # 早期实现只在 prompt_tokens==0 分支里回填，导致带 input_tokens 的
            # 上游响应把缓存整体记成 0。
            if msg_cached_tokens > 0:
                parsed["cached_tokens"] = msg_cached_tokens
            if msg_creation_tokens > 0:
                parsed["cache_creation_tokens"] = msg_creation_tokens
            return parsed

    msg_input_tokens = int(state.get("msg_input_tokens", 0) or 0)
    msg_output_tokens = int(state.get("msg_output_tokens", 0) or 0)
    msg_cached_tokens = int(state.get("msg_cached_tokens", 0) or 0)
    msg_creation_tokens = int(state.get("msg_cache_creation_tokens", 0) or 0)
    if msg_input_tokens > 0 or msg_output_tokens > 0:
        prompt_total = msg_input_tokens + msg_cached_tokens
        total = prompt_total + msg_output_tokens
        return {
            "prompt_tokens": prompt_total,
            "completion_tokens": msg_output_tokens,
            "total_tokens": total,
            "cached_tokens": msg_cached_tokens,
            "cache_creation_tokens": msg_creation_tokens,
        }
    return None


def _update_sse_usage_state(state: dict, chunk: dict) -> None:
    """从单个 SSE data 负载里提取 usage 线索。

    之所以按事件实时更新，而不是等流结束后再从截断文本里回看，
    是因为真正的 usage 往往出现在流尾部；一旦审计捕获上限触发，
    再依赖最终文本解析就会把“真实 usage”误判成“只能估算”。
    """
    if not isinstance(chunk, dict):
        return
    # 换模型检测：顺带记录上游实际返回的 model。
    # 这里本来就在逐行解析 SSE 取 usage，多解析一个字段是零额外开销。
    chunk_model = _extract_response_model(chunk)
    if chunk_model:
        state["model"] = chunk_model
    if "usage" in chunk and isinstance(chunk.get("usage"), dict):
        state["usage"] = chunk["usage"]
    if chunk.get("type") == "response.completed":
        response_obj = chunk.get("response", {}) if isinstance(chunk.get("response"), dict) else {}
        if isinstance(response_obj.get("usage"), dict):
            state["usage"] = response_obj["usage"]

    if chunk.get("type") == "message_start":
        msg = chunk.get("message", {}) if isinstance(chunk.get("message"), dict) else {}
        usage = msg.get("usage", {}) if isinstance(msg.get("usage"), dict) else {}
        state["msg_input_tokens"] = usage.get("input_tokens", state.get("msg_input_tokens", 0)) or state.get("msg_input_tokens", 0)
        # Anthropic 官方协议把缓存命中/写入量放在 message_start.message.usage 里，
        # 早期实现只读 message_delta 的 cached_tokens，导致这部分整体丢失。
        # 这里同时兼容两种字段名，命中即记录。
        start_cached = _pick_usage_int(usage, ("cache_read_input_tokens", "cached_tokens"))
        start_creation = _pick_usage_int(usage, ("cache_creation_input_tokens", "cache_creation_tokens"))
        if start_cached:
            state["msg_cached_tokens"] = start_cached
        if start_creation:
            state["msg_cache_creation_tokens"] = start_creation

    if chunk.get("type") == "message_delta":
        usage = chunk.get("usage", {}) if isinstance(chunk.get("usage"), dict) else {}
        state["msg_output_tokens"] = usage.get("output_tokens", state.get("msg_output_tokens", 0)) or state.get("msg_output_tokens", 0)
        # message_delta 同样兼容 cache_read_input_tokens（官方写法）与
        # cached_tokens（部分兼容实现写法）；取不到就沿用 message_start 的值。
        delta_cached = _pick_usage_int(usage, ("cache_read_input_tokens", "cached_tokens"))
        if delta_cached:
            state["msg_cached_tokens"] = delta_cached
        delta_creation = _pick_usage_int(usage, ("cache_creation_input_tokens", "cache_creation_tokens"))
        if delta_creation:
            state["msg_cache_creation_tokens"] = delta_creation


class _IncrementalSSEUsageTracker:
    """在流式转发过程中增量提取 usage，避免大响应被截断后丢失真实 token。

    这里不试图完整重组整个 SSE 响应，只维护一小段未闭合行缓冲，
    每当收到完整 `data: ...` 行就立刻解析并更新 usage 状态。
    这样即使后续审计正文因为体积过大被 head/tail 截断，
    真实 usage 也已经提前被保存，不会再退化成 `usage_estimated_light`。
    """

    def __init__(self):
        self._buffer = ""
        self._state = {
            "usage": None,
            "msg_input_tokens": 0,
            "msg_output_tokens": 0,
            "msg_cached_tokens": 0,
            "msg_cache_creation_tokens": 0,  # 缓存写入量（Anthropic Messages）
            "model": "",  # 上游实际返回的 model（换模型检测用）
        }

    def append(self, chunk: bytes | str) -> None:
        text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else str(chunk)
        if not text:
            return
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._consume_line(line.rstrip("\r"))

    def build_tokens(self) -> dict | None:
        if self._buffer:
            self._consume_line(self._buffer.rstrip("\r"))
            self._buffer = ""
        return _build_tokens_from_sse_usage_state(self._state)

    def response_model(self) -> str:
        """返回流式过程中捕获到的上游 model 名（未捕获则为空串）。"""
        if self._buffer:
            self._consume_line(self._buffer.rstrip("\r"))
            self._buffer = ""
        return str(self._state.get("model") or "")

    def _consume_line(self, line: str) -> None:
        line = line.strip()
        if not line or not line.startswith("data: ") or line.startswith("data: [DONE]"):
            return
        try:
            payload = json.loads(line[6:])
        except (json.JSONDecodeError, TypeError):
            return
        _update_sse_usage_state(self._state, payload)


class _SSENullEventFilter:
    """过滤上游 SSE 流中的裸 `data: null` 事件，避免透传后导致客户端解析失败。

    背景：agentrouter.org 等部分中转上游会在正常 chunk 之间插入一行
    `data: null`（SSE data 字段值为 JSON null）。OpenAI SSE 约定 data 应为
    JSON 对象或 `[DONE]`，裸 `null` 会让 opencode/@ai-sdk 在顶层 zod 校验失败，
    表现为 `Type validation failed: Value: null` / `invalid_union expected object
    received null path=[]`。

    实现按 SSE 事件维度处理：把事件内的连续 field 行先缓冲进 `_event_lines`，
    遇到空行（事件结束）时才决定整段输出或丢弃——只要该事件含 `data: null`
    就整事件丢弃（含其分隔空行），否则原样输出。这样即使事件带 `event:` 前缀
    也能被正确整段丢弃。事件通常只有一行 data，缓冲开销可忽略，仍近似实时透传。
    """

    def __init__(self) -> None:
        self._buffer = ""  # 未闭合行缓冲，处理跨 chunk 边界的 SSE 行
        self._event_lines: list[str] = []  # 当前事件内已收到、尚未输出的 field 行
        self._event_bad = False  # 当前事件是否含 data 值为 null 的字段

    def feed(self, chunk: bytes | str) -> list[bytes]:
        """喂入一块字节，返回应透传的过滤后字节列表（空事件已剔除）。"""
        text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else str(chunk)
        if not text:
            return []
        self._buffer += text
        out: list[bytes] = []
        start = 0
        while True:
            idx = self._buffer.find("\n", start)
            if idx == -1:
                break
            self._handle_line(self._buffer[start:idx], out)
            start = idx + 1
        self._buffer = self._buffer[start:]
        return out

    def flush(self) -> list[bytes]:
        """处理流结束时缓冲区残留的最后一个未闭合行。"""
        if not self._buffer:
            return []
        out: list[bytes] = []
        self._handle_line(self._buffer, out, final=True)
        self._buffer = ""
        return out

    def _handle_line(self, line: str, out: list[bytes], final: bool = False) -> None:
        # 空行 = SSE 事件分隔符（一个事件以空行结束）。
        if line in ("", "\r"):
            if self._finish_event(out):
                # 事件被判定丢弃（含 data:null），其分隔空行一并吞掉。
                return
            out.append(b"\n")
            return
        stripped = line.strip()
        if stripped.startswith("data:"):
            payload = stripped[len("data:"):].strip()
            # 上游发的裸 `data: null`（JSON null），标记当前事件待丢弃。
            if payload == "null":
                self._event_bad = True
        self._event_lines.append(line)
        if final:
            self._finish_event(out)

    def _finish_event(self, out: list[bytes]) -> bool:
        """结束当前事件：若事件含 data:null 则整段丢弃并返回 True，否则原样输出。"""
        bad = self._event_bad
        if not bad:
            for ev_line in self._event_lines:
                out.append(ev_line.encode("utf-8") + b"\n")
        self._event_lines = []
        self._event_bad = False
        return bad


def _estimate_tokens_light(request_body: dict, response_body: str = "") -> dict:
    """轻量 token 估算兜底（仅在真实 usage 缺失时使用）。

    说明：
    - 这是近似估算，不用于计费，仅用于日志可观测性避免全 0。
    - 估算策略尽量保守：按字符长度折算，英文/JSON 取约 4 字符/Token。
    """
    try:
        req_len = len(json.dumps(request_body or {}, ensure_ascii=False))
    except Exception:
        req_len = len(str(request_body or ""))

    prompt_tokens = max(1, req_len // 4) if req_len > 0 else 0

    resp_len = len(response_body or "")
    # 响应中包含大量 SSE 包装字段，做更保守折算，避免估算过高
    completion_tokens = max(0, resp_len // 8)

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cached_tokens": 0,
        "cache_creation_tokens": 0,
    }


async def _try_count_tokens_fallback(
    request: Request,
    request_body: dict,
    api_path: str,
    key_alias: str,
    provider: str,
) -> dict | None:
    """在 messages+anthropic 场景尝试用 /messages/count_tokens 回填输入 token。"""
    if api_path != "messages" or provider != "anthropic" or not key_alias:
        return None
    if not isinstance(request_body.get("messages"), list):
        return None

    key = get_key(key_alias)
    if not key:
        return None

    agent = get_agent(key.get("provider", "anthropic"))
    url = agent.resolve_url(key, "messages/count_tokens")
    headers = agent.build_headers(key, "messages")

    count_body = {
        "model": request_body.get("model", ""),
        "messages": request_body.get("messages", []),
    }
    if "system" in request_body:
        count_body["system"] = request_body.get("system")
    if "tools" in request_body:
        count_body["tools"] = request_body.get("tools")

    try:
        http_client = request.app.state.http_client
        if isinstance(http_client, HttpClientPoolManager):
            http_client = await http_client.get_client(
                provider=provider,
                key_alias=key_alias,
                model=str(count_body.get("model", "") or ""),
                api_path="messages/count_tokens",
            )
        resp = await http_client.post(url, json=count_body, headers=headers, timeout=20)
        if resp.status_code != 200:
            return None
        data = resp.json() if resp.content else {}
        input_tokens = int(data.get("input_tokens", 0) or 0)
        if input_tokens <= 0:
            return None
        return {
            "prompt_tokens": input_tokens,
            "completion_tokens": 0,
            "total_tokens": input_tokens,
            "cached_tokens": 0,
            "cache_creation_tokens": 0,
        }
    except Exception:
        return None


async def _build_usage_metrics(
    request: Request,
    request_body: dict,
    response_body: str,
    api_path: str,
    key_alias: str,
    provider: str,
    adapter,
    precomputed_tokens: dict | None = None,
) -> tuple[dict, list[str]]:
    """统一 usage 构建器：标准解析 -> CountTokens -> Adapter -> 轻量估算。"""
    flags: list[str] = []
    tokens = dict(precomputed_tokens or _extract_tokens(response_body) or {})
    # 上游明确表示缓存不可知时，tokens["cached_tokens"] 会是 None。
    # 这里补一个诊断 flag，日志页据此把缓存列显示成「?」而不是 0，
    # 避免用户误以为「缓存失效了」而去排查代理链路。
    if "cached_tokens" in tokens and tokens.get("cached_tokens") is None:
        flags.append(FLAG_CACHE_UNKNOWN)


    has_tokens = bool(tokens)
    if not has_tokens:
        ct = await _try_count_tokens_fallback(request, request_body, api_path, key_alias, provider)
        if ct:
            tokens = ct
            flags.append(FLAG_COUNT_TOKENS_FALLBACK)
            has_tokens = True

    if not has_tokens and adapter:
        last_usage = getattr(adapter, "_last_usage_tokens", None)
        if isinstance(last_usage, dict):
            p = int(last_usage.get("prompt_tokens", 0) or 0)
            c = int(last_usage.get("completion_tokens", 0) or 0)
            t = int(last_usage.get("total_tokens", 0) or (p + c))
            cached = int(last_usage.get("cached_tokens", 0) or 0)
            if any(
                key in last_usage
                for key in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "cached_tokens",
                    "cache_creation_tokens",
                )
            ):
                tokens = {
                    "prompt_tokens": p,
                    "completion_tokens": c,
                    "total_tokens": t,
                    "cached_tokens": cached,
                    "cache_creation_tokens": int(last_usage.get("cache_creation_tokens", 0) or 0),
                }
                flags.append(FLAG_USAGE_FALLBACK_ADAPTER)
                has_tokens = True

    if not has_tokens:
        tokens = _estimate_tokens_light(request_body, response_body)
        flags.append(FLAG_USAGE_ESTIMATED_LIGHT)

    return tokens, flags


# ── 统计内存缓存（30 秒过期，减少重复解析）──
_stats_cache: dict[str, tuple[float, dict]] = {}
# 统计接口跑在线程池里，缓存会被多线程同时读写；cache_key 含 fetched_at/配置签名，
# 每次 models.dev 同步都会产生新键，不淘汰就会无界增长。
_stats_cache_lock = threading.Lock()
_STATS_CACHE_MAX_ENTRIES = 64

#: 报错趋势折线图每个数据点展示的高频报错条数、单条报错截断长度、单桶保留的不同报错上限
_ERROR_TOP_N = 3
_ERROR_MESSAGE_MAX_LEN = 80
_ERROR_DISTINCT_CAP = 50


def _percentile(sorted_values, percent: int) -> int:
    """最近秩（nearest-rank）百分位，输入需已升序。"""
    if not sorted_values:
        return 0
    rank = (percent * len(sorted_values) + 99) // 100  # 向上取整
    return sorted_values[max(0, min(rank - 1, len(sorted_values) - 1))]


def _normalize_error_message(message, status_code: int = 0) -> str:
    """把审计日志的 error 文本压成便于聚合的单行短标签。

    换行/多空格折叠成单行并按长度截断，避免同一条报错因堆栈或长 URL 被拆成多组；
    error 列为空时退化成 HTTP 状态码，保证数据点悬浮提示仍有可读信息。
    """
    text = " ".join(str(message or "").split())
    if not text:
        return f"HTTP {status_code}" if status_code > 0 else "未知错误"
    return text[:_ERROR_MESSAGE_MAX_LEN]


@app.get("/api/stats")
async def api_stats(days: int = Query(default=1, ge=1, le=365)):
    """Token 统计概览，可按天数筛选（30 秒内存缓存）"""
    return await asyncio.to_thread(_get_stats, days)


def _get_stats(days: int) -> dict:
    """带缓存的统计查询"""
    from datetime import datetime, timezone, timedelta

    from akm.cost_estimate import (
        PriceResolver,
        add_cost,
        estimate_row_cost_detail,
        finalize_costs,
    )

    tz = timezone(timedelta(hours=8))
    cfg = load_config()
    include_estimated_usage = bool(cfg.get("stats_include_estimated_usage", False))
    cost_enabled = bool(cfg.get("cost_stats_enabled", False))
    cost_default_currency = "$"
    # 统一取价入口：价格唯一来源是 models.dev 目录（手写单价表已移除）
    cost_resolver = PriceResolver.from_config(cfg) if cost_enabled else None
    # 任一影响取价结果的配置变化都要换缓存键，避免展示旧费用。
    # 目录数据本身也会更新，所以把 fetched_at 一起进签名（否则同步完仍显示旧价）。
    from akm import models_dev as _models_dev

    cost_cache_sig = (
        f"{1 if cost_enabled else 0}:"
        f"{1 if cfg.get('models_dev_official_fallback') is not False else 0}:"
        f"{cfg.get('models_dev_prefer_providers')}:"
        f"{_models_dev.meta_get('fetched_at')}"
    )
    now = time.time()
    cache_key = f"days={days}|estimated={1 if include_estimated_usage else 0}|cost={cost_cache_sig}"
    with _stats_cache_lock:
        cached = _stats_cache.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < max(1, int(load_config().get("stats_cache_ttl_sec", 60) or 60)):
            result = dict(data)
            result["cached_at"] = datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M:%S")
            return result

    from akm.db import get_connection
    conn = get_connection()
    try:
        # 自然日范围：1=今天，7=最近7个自然日（含今天），30 同理。
        day_offset = 1 - days
        rows = conn.execute(
            """SELECT prompt_tokens, completion_tokens, total_tokens, cached_tokens,
                      cache_creation_tokens,
                      provider, model, upstream_model, key_alias, timestamp, response_body, request_headers, status_code,
                      error, latency_ms
               FROM audit_logs
               WHERE timestamp >= datetime(date('now', 'localtime', ? || ' days'))
               ORDER BY id DESC""",
            (str(day_offset),),
        ).fetchall()
    finally:
        # 统计查询是大范围扫描，异常时必须归还连接（本函数已在线程池中执行）
        conn.close()

    total_requests = 0
    total_prompt = 0
    total_completion = 0
    total_tokens = 0
    total_cached = 0
    by_provider = {}
    by_model = {}
    by_key = {}
    by_source = {}
    daily = {}
    global_costs: dict[str, float] = {}

    # ── 失败请求时序（报错趋势折线图）──
    # 口径：status_code 不在 2xx 即视为失败，与审计页 status=failed 一致；
    # 这里刻意不按 key_alias 过滤——选 Key 失败、前置报错往往没有 key_alias，
    # 而它们恰恰是用户最想看到的报错。
    # days=1 时按「今天每小时」分桶（24 点），其余按自然日分桶（days 个点）。
    # 同一批桶还承载「成功率 / P95 延迟」指标，供图表切换，三者口径完全一致。
    error_total = 0
    error_counts: dict[str, int] = {}
    # 每个时间桶内的高频报错（折线图数据点悬浮提示用）：bucket -> {归一化报错: 次数}
    error_messages: dict[str, dict[str, int]] = {}
    # 每个时间桶的请求量 / 成功数 / 成功请求延迟（成功率与 P95 指标用）
    bucket_requests: dict[str, int] = {}
    bucket_success: dict[str, int] = {}
    bucket_latencies: dict[str, list[int]] = {}
    if days == 1:
        error_bucket = "hour"
        error_buckets = [(f"{hour:02d}", f"{hour:02d}") for hour in range(24)]

        def _error_key(timestamp: str) -> str:
            return timestamp[11:13] if len(timestamp) >= 13 else ""
    else:
        error_bucket = "day"
        today = datetime.now().date()
        error_buckets = [
            (
                (today - timedelta(days=offset)).isoformat(),
                (today - timedelta(days=offset)).strftime("%m-%d"),
            )
            for offset in range(days - 1, -1, -1)
        ]

        def _error_key(timestamp: str) -> str:
            return timestamp[:10]

    def _ensure_bucket(store: dict, name: str) -> dict:
        if name not in store:
            store[name] = {
                "prompt": 0,
                "completion": 0,
                "total": 0,
                "cached": 0,
                "requests": 0,
                "cost": 0.0,
                "currency": cost_default_currency,
                "costs_by_currency": {},
                "cost_detail": {
                    "input_missed": {"tokens": 0, "cost": 0.0},
                    "input_cached": {"tokens": 0, "cost": 0.0},
                    "output": {"tokens": 0, "cost": 0.0},
                },
            }
        return store[name]

    for row in rows:
        r = dict(row)
        status_code = int(r.get("status_code", 0) or 0)
        bucket_key = _error_key(str(r.get("timestamp") or ""))
        # 请求量 / 成功率 / 延迟：与报错趋势同桶同口径（所有审计记录，不按 key_alias 过滤）
        if bucket_key:
            bucket_requests[bucket_key] = bucket_requests.get(bucket_key, 0) + 1
            if 200 <= status_code < 300:
                bucket_success[bucket_key] = bucket_success.get(bucket_key, 0) + 1
                latency = int(r.get("latency_ms", 0) or 0)
                # 只统计有实测延迟的成功请求，避免 0ms 占位值把分位数拉低
                if latency > 0:
                    bucket_latencies.setdefault(bucket_key, []).append(latency)
        # 失败请求先计入报错趋势（含没有 key_alias 的选 Key / 前置失败）。
        if not (200 <= status_code < 300):
            error_total += 1
            if bucket_key:
                error_counts[bucket_key] = error_counts.get(bucket_key, 0) + 1
                message = _normalize_error_message(r.get("error"), status_code)
                bucket_messages = error_messages.setdefault(bucket_key, {})
                # 只保留有限个不同报错，避免异常多的长尾文本把内存撑大
                if message in bucket_messages or len(bucket_messages) < _ERROR_DISTINCT_CAP:
                    bucket_messages[message] = bucket_messages.get(message, 0) + 1
        key_alias = str(r.get("key_alias") or "").strip()
        # 首页统计只关注真正落到某个 key 上的请求。
        # 没有 key_alias 的记录通常是选 key 失败或前置报错，不应混入总量与分组统计。
        if not key_alias:
            continue
        p = r.get("prompt_tokens", 0) or 0
        c = r.get("completion_tokens", 0) or 0
        t = r.get("total_tokens", 0) or 0
        cached = r.get("cached_tokens", 0) or 0
        cache_creation = r.get("cache_creation_tokens", 0) or 0
        ignore_estimated_tokens = False
        try:
            headers_obj = json.loads(r.get("request_headers") or "{}")
            flags_raw = str(headers_obj.get("x-akm-flags") or "")
            flags = {x.strip() for x in flags_raw.split(",") if x.strip()}
            ignore_estimated_tokens = (not include_estimated_usage) and (FLAG_USAGE_ESTIMATED_LIGHT in flags)
        except (json.JSONDecodeError, TypeError):
            ignore_estimated_tokens = False
        # 兼容旧数据：列值为 0 但有 response_body 时，仍从 body 提取
        if not ignore_estimated_tokens and not t and r.get("response_body"):
            tokens = _extract_tokens(r["response_body"])
            if tokens:
                if "prompt_tokens" in tokens:
                    p = tokens.get("prompt_tokens", 0)
                if "completion_tokens" in tokens:
                    c = tokens.get("completion_tokens", 0)
                if "total_tokens" in tokens:
                    t = tokens.get("total_tokens", 0)
                if "cached_tokens" in tokens:
                    cached = tokens.get("cached_tokens", 0)
                if "cache_creation_tokens" in tokens:
                    cache_creation = tokens.get("cache_creation_tokens", 0)
        if ignore_estimated_tokens:
            p = 0
            c = 0
            t = 0
            cached = 0
            cache_creation = 0

        # 首页 requests 口径与 token 口径保持一致：
        # 1. 始终排除失败请求；
        # 2. 当隐藏 estimated token 时，同时排除 estimated 请求，避免“请求数算了、token 没算”带来的错觉。
        include_request = (200 <= status_code < 300) and (not ignore_estimated_tokens)
        if not include_request:
            continue

        total_requests += 1

        provider = r.get("provider", "unknown")
        model = r.get("model", "unknown")
        source = extract_source(r.get("request_headers"))
        # 时间桶粒度必须与「报错趋势」严格对齐：days=1 按小时（24 桶，key 为 "00".."23"），
        # 其余按自然日（key 为 "YYYY-MM-DD"）。直接复用同一个 _error_key，避免两套口径
        # 漂移——前端按同一批下标取成功率，日/小时粒度只要错了位，曲线就整体错一格。
        # 1d 曾经恒按日聚合，整段只有「今天」一个桶，"每日用量"在 1d 视图里没有意义，
        # 前端索性整块隐藏；这里改成小时桶后，1d 才能画出「每时用量」。
        ts = _error_key(str(r.get("timestamp", "")))

        # 这里统一按归一化后的 token 列做减法：
        # - Chat/Responses: prompt_tokens 本就是总输入，cached_tokens 是其子集；
        # - Messages: 在解析层已把 input_tokens + cache_read_input_tokens
        #   归一成统一 prompt_tokens，因此这里不再需要按 provider 做特判。
        net_prompt = max(0, p - cached)

        total_prompt += net_prompt
        total_completion += c
        total_tokens += t
        total_cached += cached

        row_cost = 0.0
        row_currency = cost_default_currency
        row_cost_detail = {
            "input_missed": {"tokens": 0, "cost": 0.0},
            "input_cached": {"tokens": 0, "cost": 0.0},
            "output": {"tokens": 0, "cost": 0.0},
        }
        if cost_enabled:
            row_cost, row_currency, row_cost_detail = estimate_row_cost_detail(
                model=str(r.get("upstream_model") or model or ""),
                prompt_tokens=int(p or 0),
                completion_tokens=int(c or 0),
                cached_tokens=int(cached or 0),
                cache_creation_tokens=int(cache_creation or 0),
                provider=str(provider or ""),
                resolver=cost_resolver,
            )
            add_cost(global_costs, row_currency, row_cost)

        def _bump(bucket: dict):
            bucket["prompt"] += net_prompt
            bucket["completion"] += c
            bucket["total"] += t
            bucket["cached"] += cached
            bucket["requests"] += 1
            if cost_enabled:
                add_cost(bucket["costs_by_currency"], row_currency, row_cost)
                total_c, cur, cmap = finalize_costs(bucket["costs_by_currency"], 5)
                bucket["cost"] = total_c
                bucket["currency"] = cur
                bucket["costs_by_currency"] = cmap
                for part_name in ("input_missed", "input_cached", "output"):
                    part = bucket["cost_detail"][part_name]
                    row_part = row_cost_detail[part_name]
                    part["tokens"] += row_part["tokens"]
                    part["cost"] += row_part["cost"]

        _bump(_ensure_bucket(by_provider, provider))
        _bump(_ensure_bucket(by_model, model))
        _bump(_ensure_bucket(by_key, key_alias))
        _bump(_ensure_bucket(by_source, source))
        _bump(_ensure_bucket(daily, ts))

    primary_cost, primary_currency, costs_map = finalize_costs(global_costs, 5)
    # 收尾：确保 daily 按日期排序，并去掉关闭费用时的多余字段
    daily_sorted = {}
    for day, item in sorted(daily.items()):
        out = dict(item)
        if not cost_enabled:
            out.pop("cost", None)
            out.pop("currency", None)
            out.pop("costs_by_currency", None)
            out.pop("cost_detail", None)
        daily_sorted[day] = out

    def _strip_cost_fields(store: dict) -> dict:
        if cost_enabled:
            return store
        cleaned = {}
        for name, item in store.items():
            out = dict(item)
            out.pop("cost", None)
            out.pop("currency", None)
            out.pop("costs_by_currency", None)
            out.pop("cost_detail", None)
            cleaned[name] = out
        return cleaned

    def _bucket_metrics(key: str) -> dict:
        """单个时间桶的请求量 / 成功率 / 延迟分位数（无样本时返回 None）。"""
        latencies = bucket_latencies.get(key)
        if latencies:
            latencies.sort()
            avg_ms = int(round(sum(latencies) / len(latencies)))
            p50_ms = _percentile(latencies, 50)
            p95_ms = _percentile(latencies, 95)
        else:
            avg_ms = p50_ms = p95_ms = None
        requests = bucket_requests.get(key, 0)
        success = bucket_success.get(key, 0)
        return {
            "requests": requests,
            "success": success,
            "failed": max(0, requests - success),
            "success_rate": round(success * 100.0 / requests, 2) if requests else None,
            "avg_ms": avg_ms,
            "p50_ms": p50_ms,
            "p95_ms": p95_ms,
        }

    # 整段区间汇总（卡片右上角摘要用），延迟只取成功请求
    _all_latencies = sorted(v for values in bucket_latencies.values() for v in values)
    _range_requests = sum(bucket_requests.values())
    _range_success = sum(bucket_success.values())
    range_stats = {
        "requests": _range_requests,
        "success": _range_success,
        "failed": max(0, _range_requests - _range_success),
        "success_rate": (
            round(_range_success * 100.0 / _range_requests, 2) if _range_requests else None
        ),
        "avg_ms": int(round(sum(_all_latencies) / len(_all_latencies))) if _all_latencies else None,
        "p50_ms": _percentile(_all_latencies, 50) if _all_latencies else None,
        "p95_ms": _percentile(_all_latencies, 95) if _all_latencies else None,
    }

    result = {
        "total_requests": total_requests,
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_completion,
        "total_tokens": total_tokens,
        "total_cached_tokens": total_cached,
        "cost_stats_enabled": cost_enabled,
        "by_provider": _strip_cost_fields(by_provider),
        "by_model": _strip_cost_fields(by_model),
        "by_key": _strip_cost_fields(by_key),
        "by_source": _strip_cost_fields(by_source),
        "errors": {
            "total": error_total,
            "bucket": error_bucket,
            "stats": range_stats,
            "series": [
                {
                    "label": label,
                    "count": error_counts.get(key, 0),
                    # 悬浮提示展示该时段出现最多的前几条报错（按次数降序，次数相同按文本排序）
                    "top_errors": [
                        {"message": message, "count": num}
                        for message, num in sorted(
                            error_messages.get(key, {}).items(),
                            key=lambda item: (-item[1], item[0]),
                        )[:_ERROR_TOP_N]
                    ],
                    **_bucket_metrics(key),
                }
                for key, label in error_buckets
            ],
        },
        "daily": daily_sorted,
    }
    if cost_enabled:
        result["total_cost"] = round(primary_cost, 2)
        result["cost_currency"] = primary_currency
        result["costs_by_currency"] = costs_map
        result["cost_default_currency"] = cost_default_currency
    now_ts = time.time()
    result["cached_at"] = datetime.fromtimestamp(now_ts, tz).strftime("%Y-%m-%d %H:%M:%S")
    with _stats_cache_lock:
        if len(_stats_cache) >= _STATS_CACHE_MAX_ENTRIES:
            # 键里含 fetched_at，旧键永远等不到新请求复用，直接整体清掉最省事
            _stats_cache.clear()
        _stats_cache[cache_key] = (now_ts, result)
    return result


@app.get("/api/logs")
async def api_logs(
    limit: int = Query(default=12, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    provider: str = Query(default=None),
    order: str = Query(default="DESC"),
    hide_empty: bool = Query(default=False),
    hide_est: bool = Query(default=False),
    status: str = Query(default="all"),
    key_alias: str = Query(default=""),
    days: int = Query(default=0, ge=0, le=365),
    mismatch: bool = Query(default=False),
):
    """查询审计日志 API，支持分页、排序、过滤空记录、状态筛选、Key筛选和时间范围，返回 JSON"""
    from akm.cost_estimate import PriceResolver, estimate_row_cost_detail

    logs = await list_logs_async(provider=provider, limit=limit, offset=offset, order=order, hide_empty=hide_empty, hide_est=hide_est, status=status, key_alias=key_alias, days=days, mismatch=mismatch)
    total = await count_logs_async(provider=provider, hide_empty=hide_empty, hide_est=hide_est, status=status, key_alias=key_alias, days=days, mismatch=mismatch)
    cfg = load_config()
    cost_enabled = bool(cfg.get("cost_stats_enabled", False))
    # 统一取价入口（手写表 / models.dev 三段式 / 混合）
    cost_resolver = PriceResolver.from_config(cfg) if cost_enabled else None
    # 为每条日志附加 token 用量信息（优先读列，兼容旧数据才解析 body）
    for log in logs:
        p = log.get("prompt_tokens", 0) or 0
        c = log.get("completion_tokens", 0) or 0
        t = log.get("total_tokens", 0) or 0
        cached = log.get("cached_tokens", 0) or 0
        cache_creation = log.get("cache_creation_tokens", 0) or 0
        if not t and log.get("response_body"):
            tokens = _extract_tokens(log["response_body"])
            if tokens:
                if "prompt_tokens" in tokens:
                    p = tokens.get("prompt_tokens", 0)
                if "completion_tokens" in tokens:
                    c = tokens.get("completion_tokens", 0)
                if "total_tokens" in tokens:
                    t = tokens.get("total_tokens", 0)
                if "cached_tokens" in tokens:
                    cached = tokens.get("cached_tokens", 0)
                if "cache_creation_tokens" in tokens:
                    cache_creation = tokens.get("cache_creation_tokens", 0)
        log["prompt_tokens"] = p
        log["completion_tokens"] = c
        log["total_tokens"] = t
        log["cached_tokens"] = cached
        log["cache_creation_tokens"] = cache_creation

        # 解析层已经把各类 usage 统一成可减 cached 的 prompt_tokens，
        # 因此前端只需要消费一个 net_prompt_tokens 即可。
        log["net_prompt_tokens"] = max(0, p - cached)
        if cost_enabled:
            log["estimated_cost"], log["cost_currency"], log["cost_detail"] = estimate_row_cost_detail(
                model=str(log.get("upstream_model") or log.get("model") or ""),
                prompt_tokens=int(p or 0),
                completion_tokens=int(c or 0),
                cached_tokens=int(cached or 0),
                cache_creation_tokens=int(cache_creation or 0),
                provider=str(log.get("provider") or ""),
                resolver=cost_resolver,
            )

        # 补充转换告警派生字段，前端可直接展示可读文本，避免重复解析逻辑
        conv_codes: list[str] = []
        conv_labels: list[str] = []
        try:
            headers_obj = json.loads(log.get("request_headers") or "{}")
            raw = headers_obj.get("x-akm-conv-warnings", "")
            if isinstance(raw, str) and raw.strip():
                conv_codes = [x.strip() for x in raw.split(",") if x.strip()]
                conv_labels = [_CONV_WARNING_LABELS.get(code, code) for code in conv_codes]
        except (json.JSONDecodeError, TypeError):
            conv_codes = []
            conv_labels = []
        log["conv_warning_codes"] = conv_codes
        log["conv_warning_labels"] = conv_labels
        # 来源标签统一由后端推导（akm/request_source.py），前端只负责按标签着色，
        # 避免审计页与统计页「按来源」各写一份判定逻辑。
        log["source_label"] = extract_source(log.get("request_headers"))
    return {"data": logs, "total": total, "cost_stats_enabled": cost_enabled}


@app.get("/api/logs/size")
async def api_logs_size():
    """返回本地缓存占用（数据库 + WAL/SHM + .log 文件）大小。"""
    from akm.db import DB_DIR, get_db_path

    db_path = get_db_path()
    db_files = [db_path, f"{db_path}-wal", f"{db_path}-shm"]
    db_size = 0
    for path in db_files:
        try:
            db_size += os.path.getsize(path)
        except OSError:
            pass

    log_size = 0
    try:
        for entry in os.listdir(DB_DIR):
            if not entry.endswith(".log"):
                continue
            path = os.path.join(DB_DIR, entry)
            if not os.path.isfile(path):
                continue
            try:
                log_size += os.path.getsize(path)
            except OSError:
                pass
    except OSError:
        pass

    return {
        "size": db_size + log_size,
        "cache_size": db_size + log_size,
        "db_size": db_size,
        "log_size": log_size,
    }


@app.post("/api/logs/clean")
async def api_clean_logs(request: Request):
    """清空审计日志 API"""
    from datetime import datetime as _dt
    body = await request.json()
    if body.get("all") is True:
        before = "2999-01-01"
    else:
        before = body.get("before", _dt.now().strftime("%Y-%m-%d"))
    try:
        count = await clean_logs_async(before)
        return {"ok": True, "deleted": count}
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})


@app.post("/api/logs/clean-bodies")
async def api_clean_log_bodies():
    """清空审计日志正文和大体积请求头快照，保留来源头、统计字段与元数据"""
    count = await clean_log_bodies_async()
    return {"ok": True, "updated": count}


@app.post("/api/server/restart")
async def api_restart_server():
    """重启内置服务（由 menubar 主线程异步执行）"""
    from akm import trigger_server_restart
    trigger_server_restart()
    return {"ok": True, "action": "restart"}


@app.post("/api/server/shutdown")
async def api_shutdown_server():
    """关闭 AKM 应用"""
    import rumps
    rumps.quit_application()
    return {"ok": True, "action": "shutdown"}


@app.get("/api/config")
async def api_get_config():
    """获取配置"""
    return load_config()


@app.post("/api/config")
async def api_save_config(request: Request):
    """保存配置；若出站代理或连接池相关项变化则重建 HTTP 连接池使设置立即生效。"""
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"detail": "配置体必须是 JSON 对象"})
    before = load_config()
    save_config(body)
    after = load_config()
    pool_config_changed = (
        before.get("http_proxy_enabled") != after.get("http_proxy_enabled")
        or before.get("http_proxy_url") != after.get("http_proxy_url")
        or before.get("http_client_max_connections") != after.get("http_client_max_connections")
        or before.get("http_client_max_keepalive") != after.get("http_client_max_keepalive")
        or before.get("http_client_max_pools") != after.get("http_client_max_pools")
    )
    recreated = False
    if pool_config_changed:
        # 代理或连接池变更必须立刻换池，故 force=True 绕过自动触发门槛
        recreated = await _recreate_http_client_pool(
            request.app, "config.pool_settings_changed", force=True
        )
    return {"ok": True, "http_client_recreated": recreated}

# ── models.dev 目录数据（价格 / 上下文 / 能力元数据）────────


@app.post("/api/pricing/sync")
async def api_pricing_sync(request: Request):
    """同步 models.dev 目录数据。

    请求体可选 ``{"force": true}``：忽略 ETag 强制全量下载。返回同步统计
    （供应商数 / 模型数 / 被剔除供应商）。网络异常不会影响旧数据，仅返回
    ``skipped=true``。
    """
    from akm import models_dev

    force = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            force = body.get("force") is True
    except Exception:
        # 允许不传请求体（空 body 时 request.json() 会抛异常）
        force = False
    return await asyncio.to_thread(models_dev.sync_from_remote, force=force)


@app.get("/api/pricing/status")
async def api_pricing_status():
    """返回目录数据的同步状态（供设置页展示，不联网）。"""
    from akm import models_dev

    meta = await asyncio.to_thread(models_dev.meta_all)
    try:
        dropped = json.loads(meta.get("dropped_providers") or "[]")
    except (json.JSONDecodeError, TypeError):
        dropped = []
    return {
        "fetched_at": meta.get("fetched_at", ""),
        "provider_count": int(meta.get("provider_count") or 0),
        "model_count": int(meta.get("model_count") or 0),
        "dropped_providers": dropped if isinstance(dropped, list) else [],
    }


@app.get("/api/pricing/providers")
async def api_pricing_providers():
    """列出已入库的 models.dev 供应商（供 Key 管理页供应商下拉使用）。"""
    from akm import models_dev

    providers = await asyncio.to_thread(models_dev.list_providers)
    return {"data": providers}



@app.get("/api/agents")
async def api_list_agents():
    """列出所有 Agent（内置 + 自定义）"""
    return {"data": list_agents()}


@app.get("/api/agent-tools")
async def api_list_agent_tools():
    """列出 Agent 运行时已注册的工具名（只读，供客户端展示）。

    数据来源为 ToolRegistry 单例；若服务刚启动尚未初始化，
    返回空列表而非报错，客户端可稍后重试。
    """
    try:
        from akm.agent_runtime.loop import ToolRegistry

        tools = ToolRegistry.instance().list_tools()
        names = sorted(str(t["function"]["name"]) for t in tools if isinstance(t, dict))
        return {"data": names}
    except Exception as exc:  # noqa: BLE001
        return {"data": [], "error": str(exc)}


@app.post("/api/agents")
async def api_add_agent(request: Request):
    """添加自定义 Agent"""
    body = await request.json()
    name = body.get("name", "").strip()
    if not name:
        return JSONResponse(status_code=400, content={"detail": "供应商名称不能为空"})
    try:
        register_agent(
            name=name,
            default_base_url=body.get("default_base_url", ""),
            default_auth_header=body.get("default_auth_header", "Bearer {api_key}"),
            supports_responses=body.get("supports_responses", False),
            supports_chat=body.get("supports_chat", True),
            supports_messages=body.get("supports_messages", False),
            messages_use_anthropic_path=body.get("messages_use_anthropic_path", False),
            inject_max_completion_tokens=body.get("inject_max_completion_tokens", False),
            inject_reasoning_effort=body.get("inject_reasoning_effort", False),
            map_metadata_user_id_to_user=body.get("map_metadata_user_id_to_user", True),
            responses_force_thinking_enabled=body.get("responses_force_thinking_enabled", False),
            responses_default_reasoning_effort=body.get("responses_default_reasoning_effort"),
        )
        return {"ok": True, "name": name}
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})


@app.put("/api/agents/{name}")
async def api_update_agent(name: str, request: Request):
    """更新自定义供应商代理；名称以路径参数为准，不可改名。"""
    body = await request.json()
    target = (name or "").strip()
    if not target:
        return JSONResponse(status_code=400, content={"detail": "供应商名称不能为空"})
    # 仅允许改已有自定义项，避免 PUT 误当成新建
    existing = {a["name"]: a for a in list_agents()}.get(target)
    if existing is None:
        return JSONResponse(status_code=404, content={"detail": f"供应商不存在: {target}"})
    if not existing.get("is_custom"):
        return JSONResponse(status_code=400, content={"detail": f"不能修改内置供应商: {target}"})
    try:
        register_agent(
            name=target,
            default_base_url=body.get("default_base_url", existing.get("default_base_url", "")),
            default_auth_header=body.get(
                "default_auth_header",
                existing.get("default_auth_header", "Bearer {api_key}"),
            ),
            supports_responses=body.get("supports_responses", existing.get("supports_responses", False)),
            supports_chat=body.get("supports_chat", existing.get("supports_chat", True)),
            supports_messages=body.get("supports_messages", existing.get("supports_messages", False)),
            messages_use_anthropic_path=body.get(
                "messages_use_anthropic_path",
                existing.get("messages_use_anthropic_path", False),
            ),
            inject_max_completion_tokens=body.get(
                "inject_max_completion_tokens",
                existing.get("inject_max_completion_tokens", False),
            ),
            inject_reasoning_effort=body.get(
                "inject_reasoning_effort",
                existing.get("inject_reasoning_effort", False),
            ),
            map_metadata_user_id_to_user=body.get(
                "map_metadata_user_id_to_user",
                existing.get("map_metadata_user_id_to_user", True),
            ),
            responses_force_thinking_enabled=body.get(
                "responses_force_thinking_enabled",
                existing.get("responses_force_thinking_enabled", False),
            ),
            responses_default_reasoning_effort=body.get(
                "responses_default_reasoning_effort",
                existing.get("responses_default_reasoning_effort"),
            ),
        )
        return {"ok": True, "name": target}
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})


@app.delete("/api/agents/{name}")
async def api_delete_agent(name: str):
    """删除自定义 Agent"""
    try:
        unregister_agent(name)
        return {"ok": True}
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})


# ── 插件管理 API ─────────────────────────────────────────────

@app.get("/api/plugins")
async def list_plugins(request: Request):
    """返回插件列表（含启用/禁用状态）"""
    pm = request.app.state.plugin_manager
    return pm.get_plugin_list()


@app.post("/api/plugins/upload")
async def upload_plugin(file: UploadFile, request: Request):
    """上传 .zip 插件包，解压到 ~/.akm/plugins/"""
    pm = request.app.state.plugin_manager
    result = await pm.install_plugin(file)
    if result.get("ok"):
        return result
    return JSONResponse(result, status_code=400)


@app.post("/api/plugins/{name}/enable")
async def enable_plugin(name: str, request: Request):
    """启用插件（热生效：立即 on_load，无需重启）"""
    pm = request.app.state.plugin_manager
    result = await pm.toggle_plugin(name, True, hot=True)
    if result.get("ok"):
        return result
    return JSONResponse(result, status_code=400)


@app.post("/api/plugins/{name}/disable")
async def disable_plugin(name: str, request: Request):
    """禁用插件（热生效：立即 on_unload，无需重启）"""
    pm = request.app.state.plugin_manager
    result = await pm.toggle_plugin(name, False, hot=True)
    if result.get("ok"):
        return result
    return JSONResponse(result, status_code=400)


@app.post("/api/plugins/{name}/reload")
async def reload_plugin(name: str, request: Request):
    """热重载插件（手工更新源码后即时生效，无需重启）"""
    pm = request.app.state.plugin_manager
    result = await pm.reload_plugin(name)
    if result.get("ok"):
        return result
    return JSONResponse(result, status_code=400)


@app.delete("/api/plugins/{name}")
async def delete_plugin(name: str, request: Request):
    """删除第三方插件（热生效：先 on_unload 再删目录）"""
    pm = request.app.state.plugin_manager
    result = await pm.delete_plugin(name)
    if result.get("ok"):
        return result
    return JSONResponse(result, status_code=400)


@app.get("/api/plugin-menu")
async def plugin_menu(request: Request):
    """插件菜单（供侧边栏动态注入）"""
    return request.app.state.plugin_manager.get_menu()


@app.get("/api/plugin-market")
async def plugin_market(request: Request):
    """插件市场列表（来自 GitHub plugins/ 目录，带 5 分钟内存缓存）"""
    pm = request.app.state.plugin_manager
    return await pm.fetch_market_plugins()


@app.post("/api/plugin-market/{name}/install")
async def plugin_market_install(name: str, request: Request):
    """从 GitHub 市场安装/更新插件到 ~/.akm/plugins/{name}/"""
    pm = request.app.state.plugin_manager
    result = await pm.install_market_plugin(name)
    if result.get("ok"):
        return result
    return JSONResponse(result, status_code=400)


@app.get("/api/plugin-market/progress")
async def plugin_market_progress(name: str, request: Request):
    """查询插件市场安装/更新进度，前端轮询用于进度条展示"""
    pm = request.app.state.plugin_manager
    return pm.get_market_install_progress(name)


@app.get("/api/plugin-config/{name}")
async def plugin_get_config(name: str, request: Request):
    """读取插件配置"""
    pm = request.app.state.plugin_manager
    cfg = pm.get_config(name)
    if cfg is None:
        return JSONResponse({"error": "插件不存在"}, status_code=404)
    return cfg


@app.post("/api/plugin-config/{name}")
async def plugin_save_config(name: str, request: Request):
    """保存插件配置"""
    pm = request.app.state.plugin_manager
    body = await request.json()
    return pm.set_config(name, body)


@app.get("/agent-uploads/{filename}")
async def agent_upload_file(filename: str):
    """提供 Agent 上传文件（图片）的 HTTP 访问。

    Agent 上传的图片会保存到 agent_upload_dir 配置目录（默认
    ~/.akm/cache）。此路由允许按文件名访问该目录下的文件，便于前端或
    其他工具通过 http://127.0.0.1:{port}/agent-uploads/{filename} 获取。
    文件名仅接受单段安全名称（随机 UUID 加扩展名），防止路径穿越读取
    目录外的任意文件。
    """
    name = os.path.basename(filename)
    if not name or name in (".", "..") or name != filename:
        return JSONResponse({"error": "非法文件名"}, status_code=400)
    raw = str(load_config().get("agent_upload_dir") or "~/.akm/cache").strip()
    upload_dir = os.path.expanduser(raw)
    file_path = os.path.join(upload_dir, name)
    if not os.path.isfile(file_path):
        return JSONResponse({"error": "文件不存在"}, status_code=404)
    return FileResponse(file_path)


@app.get("/logs")
async def log_viewer(request: Request):
    """审计日志查看页面"""
    return HTMLResponse(_render_template("logs.html", title="审计", active="logs"))


@app.get("/keys")
async def keys_page(request: Request):
    """Key 管理页面"""
    return HTMLResponse(_render_template("keys.html", title="Key管理", active="keys", baseUrl="{{baseUrl}}", apiKey="{{apiKey}}", date="{{date}}"))


@app.get("/settings")
async def settings_page(request: Request):
    """设置页面"""
    return HTMLResponse(_render_template("settings.html", title="设置", active="settings"))


@app.get("/pool")
async def pool_page(request: Request):
    """连接池状态页面：展示实时连接分布，并提供清理 / 回收 / 重建动作。"""
    return HTMLResponse(_render_template("pool.html", title="连接池", active="pool"))


@app.get("/about")
async def about_page(request: Request):
    """关于页面"""
    return HTMLResponse(_render_template("about.html", title="关于", active="about", version=__version__))


@app.get("/admin")
async def admin_page(request: Request):
    """统计页面"""
    # 侧边栏插件菜单统一由 _render_template 注入。
    # 首页卡片区（通用插槽：启用且实现 dashboard_card() 的插件在此展示，
    # 无可用卡片时为空串，页面不渲染整区）
    plugin_cards_html = _build_plugin_dashboard_cards_section(request.app.state.plugin_manager)
    return HTMLResponse(_render_template(
        "dashboard.html", title="统计", active="admin",
        plugin_cards_html=plugin_cards_html,
    ))


@app.get("/plugins")
async def plugins_page(request: Request):
    """插件管理页面"""
    return HTMLResponse(_render_template("plugins.html", title="插件管理", active="plugins"))


@app.get("/plugins/{name}")
async def plugin_view(name: str, request: Request):
    """插件宿主页。

    这里不再直接返回插件自己的裸 HTML，而是复用 AKM 后台统一布局，
    让左侧菜单、顶部栏和整体交互壳保持一致。插件原始页面通过 iframe
    嵌入，尽量减少对现有插件前端的侵入。
    """
    pm = request.app.state.plugin_manager
    plugin = pm.plugins.get(name)
    if not plugin or not plugin.enabled:
        return JSONResponse({"error": "插件不存在或未启用"}, status_code=404)
    index_path = plugin._static_dir / "index.html"
    if not index_path.exists():
        return JSONResponse({"error": "该插件无前端界面"}, status_code=404)
    return HTMLResponse(_render_template(
        "plugin_host.html",
        title=plugin.meta.menu.get("title", plugin.meta.name),
        active=f"plugin:{name}",
        plugin_title=plugin.meta.menu.get("title", plugin.meta.name),
        plugin_description=plugin.meta.description or "",
        plugin_iframe_src=f"/plugins/{name}/raw",
    ))


def _inject_plugin_host_assets(html: str) -> str:
    """为插件页 HTML 注入管理台的通用前端资源（当前为 akm-ui.js）。

    为什么由宿主注入而不是让插件自己写 <script>：插件页可能是纯静态 HTML（没有
    模板引擎可用），没法带版本号做缓存击穿；而管理台静态资源用 `?v=<version>` 破缓存，
    插件硬编码版本号必然随 AKM 升级而漂移。由宿主注入可保证：
    - 路径与版本号始终与当前内核一致；
    - 页面自身不需要任何构建步骤就能用到组件库。

    插入位置在 </head> 之前（没有 </head> 则插到文档最前），保证组件在 body 脚本
    执行前完成注册。重复调用不会注入两次（按标记注释判断）。
    """
    marker = "<!-- akm-plugin-host-assets -->"
    if marker in html:
        return html
    script = (
        marker
        + f'<script src="/static/akm-ui.js?v={__version__}"></script>'
    )
    lower = html.lower()
    idx = lower.rfind("</head>")
    if idx != -1:
        return html[:idx] + script + html[idx:]
    return script + html


@app.get("/plugins/{name}/raw")
async def plugin_view_raw(name: str, request: Request):
    """返回插件原始前端文件，供宿主页 iframe 加载。

    返回前注入管理台通用资源（akm-ui.js），插件页因此可以直接使用
    `akm-modal` / `akm-combobox` / `akm-switch` 等组件，无需自带脚本引用。
    """
    pm = request.app.state.plugin_manager
    plugin = pm.plugins.get(name)
    if not plugin or not plugin.enabled:
        return JSONResponse({"error": "插件不存在或未启用"}, status_code=404)
    index_path = plugin._static_dir / "index.html"
    if not index_path.exists():
        return JSONResponse({"error": "该插件无前端界面"}, status_code=404)
    try:
        html = index_path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        # 读不出来时退回原始文件直传，不要因为注入失败而打不开插件页
        return FileResponse(str(index_path))
    return HTMLResponse(_inject_plugin_host_assets(html))


@app.get("/v1/models")
@app.get("/models")
async def list_models(
    capability: str = Query(default=""),
    detail: str = Query(default="full"),
):
    """返回所有 active key 支持的模型列表（OpenAI 兼容格式）。

    顶层保留 ``id`` / ``object`` / ``owned_by`` 三个标准字段；模型与供应商信息
    直接平铺在顶层（与 OpenRouter /models 惯例一致，不做命名空间包裹）。

    查询参数：

    - ``capability=chat``：只返回可对话模型（排除图像生成 / embedding / 重排）。
      不传则返回全量——插件配置页需要选 embedding 模型，不能被过滤掉。
    - ``detail=basic``：只回标准三字段，用于体积敏感场景。
    """
    from akm import models_dev

    want_chat = str(capability or "").strip().lower() == "chat"
    full_detail = str(detail or "").strip().lower() != "basic"
    # 官方兜底开关按当前配置走，与费用统计保持同一口径
    cfg = load_config()
    official_fallback = cfg.get("models_dev_official_fallback") is not False
    prefer_providers = str(cfg.get("models_dev_prefer_providers") or "")

    data = []
    seen = set()
    # 读取并解密全部 Key 是同步 SQLite/CPU 工作；models_dev 取元数据有进程内索引缓存，
    # 单次开销小，但 list_keys 每次都新建连接，放在事件循环里会阻塞并发请求。
    for k in await asyncio.to_thread(list_keys):
        if k.get("status") != "active":
            continue
        provider_name = str(k.get("provider") or "")
        key_alias = str(k.get("alias") or "")
        provider_info = models_dev.provider_meta(provider_name) if full_detail else None
        for raw in key_model_list(k):
            model_id = str(raw or "").strip()
            if not model_id or model_id in seen:
                continue
            upstream_id = resolve_upstream_model(k, model_id)
            meta = models_dev.model_meta(upstream_id) if full_detail else None
            if want_chat and not models_dev.is_chat_capable(upstream_id, meta):
                continue
            seen.add(model_id)
            item = {"id": model_id, "object": "model", "owned_by": provider_name}
            if not full_detail:
                data.append(item)
                continue

            if meta:
                item.update(
                    {
                        "name": model_id,  # 有 models.dev 元数据时下面会用其官方展示名覆盖
                        "context_length": meta.get("context") or 0,
                        "max_output_tokens": meta.get("max_output") or 0,
                        "modalities": {
                            "input": list(meta.get("input_modalities") or []),
                            "output": list(meta.get("output_modalities") or []),
                        },
                        "release_date": meta.get("release_date") or "",
                        "reasoning": bool(meta.get("reasoning")),
                        "tool_call": bool(meta.get("tool_call")),
                        "canonical_model_id": meta.get("canonical_model_id") or "",
                    }
                )
                # 模型展示名优先用 models.dev 的 name（若有），这里从元数据里补
                meta_name = meta.get("name")
                if model_id == upstream_id and isinstance(meta_name, str) and meta_name.strip():
                    item["name"] = meta_name.strip()
            # 单价：按三段式取（本供应商 → 官方兜底 → 无则不带 pricing 字段）
            found = models_dev.resolve_price(
                provider_name,
                upstream_id,
                official_fallback=official_fallback,
                prefer_providers=prefer_providers or None,
            )
            if found:
                prices, source = found
                item["pricing"] = {
                    "input": prices[0],
                    "cache_read": prices[1],
                    "output": prices[2],
                    "currency": "USD",
                    "unit": "per_1m_tokens",
                    "source": source,
                }
            # 供应商：单值结构，与顶层 owned_by 语义一致（first-wins 去重）
            item["provider"] = {
                "name": provider_name,
                "key_alias": key_alias,
                "base_url": str(k.get("base_url") or ""),
                "doc": str((provider_info or {}).get("doc") or ""),
            }
            if provider_info and provider_info.get("api") and not item["provider"]["base_url"]:
                item["provider"]["base_url"] = provider_info["api"]
            data.append(item)
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request):
    """OpenAI 兼容的 chat completions 端点"""
    return await _handle_ai_request(request, "chat/completions")


@app.post("/v1/messages")
@app.post("/messages")
async def messages(request: Request):
    """Anthropic Messages API 兼容端点"""
    return await _handle_ai_request(request, "messages")


@app.post("/v1/responses")
@app.post("/responses")
async def responses(request: Request):
    """OpenAI Responses API 端点"""
    return await _handle_ai_request(request, "responses")


@app.post("/v1/embeddings")
@app.post("/embeddings")
async def embeddings(request: Request):
    """OpenAI Embeddings API 端点。"""
    return await _handle_ai_request(request, "embeddings")


@app.post("/v1/rerank")
@app.post("/rerank")
async def rerank(request: Request):
    """Rerank API 端点。

    参考 embeddings 按普通 JSON 透传处理：
    1. 不参与协议转换；
    2. 不走流式链路；
    3. 直接把上游 JSON 原样返回给客户端。
    """
    return await _handle_ai_request(request, "rerank")


@app.post("/v1/images/generations")
@app.post("/images/generations")
async def image_generations(request: Request):
    """OpenAI Images Generations API 端点。

    当前按纯透传处理：
    1. 不参与协议转换；
    2. 不走流式链路；
    3. 直接把上游 JSON 原样返回给客户端。
    """
    logger.info(
        "[images/generations] route hit content-type=%s ua=%s",
        request.headers.get("content-type", ""),
        request.headers.get("user-agent", ""),
    )
    return await _handle_ai_request(request, "images/generations")


@app.post("/v1/images/edits")
@app.post("/images/edits")
async def image_edits(request: Request):
    """OpenAI Images Edits API 端点。

    当前按 multipart 纯透传处理：
    1. 接收 `multipart/form-data`；
    2. 将图片文件与普通表单字段原样转发给上游；
    3. 不参与协议转换。
    """
    return await _handle_ai_request(request, "images/edits")


async def _handle_ai_request(request: Request, api_path: str):
    """通用 AI API 请求处理：chat/completions / messages / responses / embeddings / rerank / images/generations / images/edits 复用"""
    monitor = _get_health_monitor(request.app)
    if monitor is not None:
        monitor.request_started()
    content_type = request.headers.get("Content-Type", "")
    try:
        cfg = load_config()
        image_models = _image_supported_models_from_config(cfg)
        default_image_model = image_models[0]

        if api_path == "images/edits":
            if "multipart/form-data" not in content_type:
                return JSONResponse(
                    status_code=415,
                    content={"detail": "不支持的 Content-Type，需要 multipart/form-data"},
                )
            # 文本表单字段默认上限 1MB（提示词/参数一长就超），与 Agent 上传上限对齐
            form = await request.form(max_part_size=20 * 1024 * 1024)
            fields: dict[str, str] = {}
            files: dict[str, tuple[str, bytes, str]] = {}
            body = {"__akm_multipart__": True, "__akm_form_fields__": fields, "__akm_form_files__": files}
            for key, value in form.multi_items():
                if isinstance(value, (UploadFile, StarletteUploadFile)):
                    content = await value.read()
                    files[key] = (
                        value.filename or "upload.bin",
                        content,
                        value.content_type or "application/octet-stream",
                    )
                else:
                    fields[key] = str(value)
            if not str(fields.get("model") or "").strip():
                if not _has_active_key_for_image_model(default_image_model):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "detail": (
                                f"未显式提供 model，且当前没有 active key 支持默认图片模型 "
                                f"'{default_image_model}'。请手动传 model，或为某个 key 同步以下任一模型：{', '.join(image_models)}。"
                            )
                        },
                    )
                fields["model"] = default_image_model
            body["model"] = str(fields.get("model") or "")
        else:
            if "application/json" not in content_type:
                return JSONResponse(
                    status_code=415,
                    content={"detail": "不支持的 Content-Type，需要 application/json"},
                )

            # 先看声明长度再解析：json() 会把整个 body 读进内存，超大请求
            # 直接拒绝比解析到一半 OOM 更好定位
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > _MAX_JSON_BODY_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={"detail": f"请求体过大（{declared} 字节），上限 {_MAX_JSON_BODY_BYTES} 字节"},
                )
            body = await request.json()
        if api_path == "images/generations" and not str(body.get("model") or "").strip():
            # 图片生成目前仅接了纯透传链路，这里仅在缺省时回填默认模型。
            # 但默认模型必须先确认“当前确实有 active key 支持它”，否则直接给出可读错误，
            # 避免请求继续下游后变成更难判断的 503/404/上游模型不存在错误。
            if not _has_active_key_for_image_model(default_image_model):
                return JSONResponse(
                    status_code=400,
                    content={
                        "detail": (
                            f"未显式提供 model，且当前没有 active key 支持默认图片模型 "
                            f"'{default_image_model}'。请手动传 model，或为某个 key 同步以下任一模型：{', '.join(image_models)}。"
                        )
                    },
                )
            body["model"] = default_image_model
        # ── 提取关键请求头用于溯源（User-Agent 区分 opencode/codex/curl）──
        # starlette 的 headers 是大小写不敏感的 MutableHeaders
        _trace_headers, request_headers_json = _build_trace_headers(request)
        # 客户端全量请求头（敏感头脱敏），始终记录，供审计链路追溯
        client_request_headers_for_log = _build_client_headers_for_log(request)
        # 读取日志存储配置
        save_request_body = cfg.get("log_request_body", False)
        save_response_body = cfg.get("log_response_body", False)
        # 客户端原始请求体，与上游请求体（request_body 列）分开记录，受 log_request_body 控制
        client_request_body_for_log = _safe_request_body_for_log(body) if save_request_body else ""
        stream_capture_max_bytes = int(cfg.get("stream_capture_max_bytes", 262144) or 262144)
        request_timeout = _image_request_timeout_seconds(cfg) if api_path in {"images/generations", "images/edits"} else None
        # 流式审计「首字延迟」计时起点：从请求到达本端点（含 key 选择与上游首字节等待）
        # 记为 TTFB。真正产生第一个输出字节的时刻在 stream_generator 里记录。
        stream_ttfb_start = time.time()
        result = await forward_request(
            body,
            request.app.state.http_client,
            api_path=api_path,
            plugin_manager=request.app.state.plugin_manager,
            request_timeout=request_timeout,
            original_user_agent=_trace_headers.get("user-agent", ""),
            passthrough_headers=dict(request.headers),
            client_headers=dict(request.headers),
        )
        request_body_for_log = str(result.get("request_body_for_log", "") or "")
        upstream_model = str(result.get("upstream_model") or "")

        # ── 503 无可用 key 时补充来源信息 ──
        if result["status_code"] == 503:
            ua = (_trace_headers.get("user-agent") or "").lower()
            source = ""
            if "opencode" in ua:
                source = "opencode"
            elif "claude-cli" in ua or "claude code" in ua:
                source = "claude"
            elif "codex" in ua:
                source = "codex"
            elif "cursor" in ua:
                source = "cursor"
            elif "curl" in ua:
                source = "curl"
            if source:
                result["error"] = f"[{source}] {result['error']}"

        if monitor is not None:
            if 200 <= int(result.get("status_code", 0) or 0) < 300:
                monitor.record_upstream_success()
            elif int(result.get("status_code", 0) or 0) >= 500 or result.get("error"):
                monitor.record_upstream_failure(result.get("error", ""))
                if monitor.should_recreate_http_client():
                    await _recreate_http_client_pool(
                        request.app,
                        reason=result.get("error", "upstream_failures_high"),
                    )

        # ── 流式响应：逐块转发，边收边发 ──
        if result.get("stream"):
            resp = result["response"]
            adapter = result.get("adapter")
            key_alias = result["key_alias"]
            provider = result["provider"]
            model = result["model"]
            # 请求级上下文：插件 bag（如 reverse_map）与改写后的 request 都在 ctx 上。
            # 优先使用 proxy 回传的 request_context；旧路径回退 local_request。
            stream_ctx = result.get("request_context")
            if stream_ctx is None:
                stream_request = (
                    result.get("local_request")
                    if isinstance(result.get("local_request"), dict)
                    else body
                )
                from akm.plugins.context import RequestContext as _RequestContext

                stream_ctx = _RequestContext(
                    stream_request if isinstance(stream_request, dict) else body,
                    api_path=api_path,
                    client_user_agent=str(getattr(request, "headers", {}).get("user-agent", "") or ""),
                    client_headers=dict(request.headers) if getattr(request, "headers", None) else None,
                )
                # 兼容旧插件把 reverse_map 塞进 request 的路径
                if isinstance(stream_request, dict):
                    legacy_map = stream_request.get("__akm_reverse_map__")
                    if isinstance(legacy_map, dict) and legacy_map:
                        stream_ctx.bag_set("data_filter_guard.reverse_map", legacy_map)
            stream_request = stream_ctx.request if stream_ctx is not None else body

            if monitor is not None:
                monitor.stream_started()

            async def stream_generator():
                capture = _BoundedStreamCapture(stream_capture_max_bytes)
                # 上游原始响应捕获（插件/协议转换前），供审计记录原始响应体
                raw_capture = _BoundedStreamCapture(stream_capture_max_bytes)
                usage_tracker = _IncrementalSSEUsageTracker()
                # 首个输出字节时刻（TTFB）；None 表示尚未产出任何字节
                _first_byte_at: float | None = None
                stream_error = ""
                security_action = ""
                security_reason = ""
                security_changed = False
                # ── 可逆占位符还原（data_filter_guard 请求脱敏后的响应还原，并发隔离） ──
                _pm = getattr(request.app.state, "plugin_manager", None)
                _dfg = _pm.plugins.get("data_filter_guard") if _pm else None
                _raw_rev = (
                    stream_ctx.bag_get("data_filter_guard.reverse_map")
                    if stream_ctx is not None
                    else None
                )
                # 兼容：仍可读 request 上的遗留字段
                if not isinstance(_raw_rev, dict) or not _raw_rev:
                    _raw_rev = (
                        stream_request.get("__akm_reverse_map__")
                        if isinstance(stream_request, dict)
                        else None
                    )
                _rev_map = (
                    _raw_rev
                    if (isinstance(_raw_rev, dict) and _raw_rev and _dfg and _dfg.enabled)
                    else None
                )
                _rev_state = _dfg.reverse_stream_state() if _rev_map and _dfg is not None else None
                # 流式安全保护默认关闭。开启后边 yield 边做字段级滑动窗口扫描
                # （stream_guard_cache_chars），与占位符换回截流同思路；命中即中断。
                _stream_guard_active = bool(_dfg and _dfg.is_stream_guard_active())
                _stream_guard_state = (
                    _dfg.create_stream_guard_state()
                    if _stream_guard_active and _dfg is not None
                    else None
                )
                _stream_guard_blocked = False

                def _guard_stream_chunk(chunk: bytes) -> tuple[list[bytes], bool]:
                    """处理已完成占位符还原的流式片段，返回可输出内容与终止标记。"""
                    nonlocal _stream_guard_blocked
                    nonlocal security_action, security_reason, security_changed
                    if (
                        not _stream_guard_active
                        or _dfg is None
                        or _stream_guard_state is None
                    ):
                        return [chunk], False

                    payload_text = chunk.decode("utf-8", errors="replace")
                    state, blocked, reason, action = _dfg.inspect_stream_chunk(
                        api_path, payload_text, _stream_guard_state
                    )
                    _stream_guard_state.update(state)
                    if action:
                        security_action = action
                        security_reason = reason
                    if not blocked:
                        return [chunk], False

                    _stream_guard_blocked = True
                    security_changed = True
                    return [_dfg._build_safe_stream_payload(api_path).encode("utf-8")], True

                async def _iter_upstream():
                    """统一的上游字节迭代：先输出 proxy 预读的首字节（first_chunk），再继续读剩余流。

                    首字节超时保护在 proxy 侧预读了第一个响应体字节并缓存到
                    result["first_chunk"]，若不在这里先输出，该块会因底层流已被
                    部分消费而丢失。空串（空流 EOF）不输出，直接进入剩余流迭代。
                    """
                    prefetched = result.get("first_chunk") if isinstance(result, dict) else None
                    if prefetched:
                        yield prefetched
                    # 优先复用 proxy 预读时创建的同一生成器：httpx 的 aiter_raw 只能
                    # 消费一次，重新调用 resp.aiter_bytes() 会抛 StreamConsumed，且
                    # gzip/deflate 解码器有跨块状态不能重建。无预读（如超时保护关闭
                    # 或兼容旧调用方）时才由这里首次创建。
                    upstream_aiter = result.get("aiter") if isinstance(result, dict) else None
                    if upstream_aiter is not None:
                        async for chunk in upstream_aiter:
                            yield chunk
                    else:
                        async for chunk in resp.aiter_bytes():
                            yield chunk

                async def _emit_stream_response_meta(status: int, latency: int, body_str: str):
                    """在流式请求真正结束时统一触发 on_response 生命周期。"""
                    current_pm = getattr(request.app.state, "plugin_manager", None)
                    if not current_pm:
                        return {"status_code": status, "response_body": body_str}
                    meta = {
                        "ok": 200 <= status < 300,
                        "phase": "upstream",
                        "status_code": status,
                        "key_alias": key_alias,
                        "provider": provider,
                        "model": model,
                        "latency_ms": latency,
                        "error": stream_error,
                        "api_path": api_path,
                        "stream": True,
                        "response_body": body_str,
                    }
                    if security_action:
                        meta["security_action"] = security_action
                    if security_reason:
                        meta["security_reason"] = security_reason
                    try:
                        # 必须传入同一 request_context，才能读到 bag 中的 reverse_map
                        hook_result = await current_pm.run_hook(
                            "on_response", ctx=stream_ctx, response=meta
                        )
                        if hasattr(hook_result, "response") and isinstance(hook_result.response, dict):
                            return hook_result.response
                        if isinstance(hook_result, dict) and isinstance(hook_result.get("response"), dict):
                            return hook_result["response"]
                    except Exception:
                        pass
                    return meta

                try:
                    if adapter:
                        async def _raw_tee():
                            async for raw_chunk in _iter_upstream():
                                raw_capture.append(raw_chunk)
                                yield raw_chunk

                        async for line in adapter.convert_sse_stream(_raw_tee()):
                            chunk = line.encode("utf-8") if isinstance(line, str) else line
                            if _rev_state is not None and _dfg is not None:
                                text = chunk.decode("utf-8", errors="replace")
                                processed = _dfg.reverse_stream_chunk(text, _rev_state, reverse_map=_rev_map)
                                if not processed:
                                    continue
                                chunk = processed.encode("utf-8")
                            guarded_chunks, stop_stream = _guard_stream_chunk(chunk)
                            for guarded_chunk in guarded_chunks:
                                if _first_byte_at is None:
                                    _first_byte_at = time.time()
                                capture.append(guarded_chunk)
                                usage_tracker.append(guarded_chunk)
                                yield guarded_chunk
                            if stop_stream:
                                break
                    else:
                        # 纯字节透传路径：过滤上游偶发的裸 `data: null` 事件，
                        # 避免透传后 opencode/@ai-sdk 解析顶层 null 报
                        # `invalid_union expected object received null path=[]`。
                        sse_null_filter = _SSENullEventFilter()

                        async def _pump_sse(streamer):
                            """对过滤后的每个通透 chunk 执行 reverse→guard→yield。"""
                            nonlocal _first_byte_at
                            for _chunk in streamer:
                                if _rev_state is not None and _dfg is not None:
                                    text = _chunk.decode("utf-8", errors="replace")
                                    processed = _dfg.reverse_stream_chunk(text, _rev_state, reverse_map=_rev_map)
                                    if not processed:
                                        continue
                                    _chunk = processed.encode("utf-8")
                                guarded_chunks, stop_stream = _guard_stream_chunk(_chunk)
                                for guarded_chunk in guarded_chunks:
                                    if _first_byte_at is None:
                                        _first_byte_at = time.time()
                                    capture.append(guarded_chunk)
                                    usage_tracker.append(guarded_chunk)
                                    yield guarded_chunk
                                if stop_stream:
                                    return

                        async for raw_chunk in _iter_upstream():
                            raw_capture.append(raw_chunk)
                            async for out_chunk in _pump_sse(sse_null_filter.feed(raw_chunk)):
                                yield out_chunk
                        async for out_chunk in _pump_sse(sse_null_filter.flush()):
                            yield out_chunk
                    # ── 刷新反向还原缓冲（流结束时） ──
                    if _rev_state is not None and _dfg is not None and not _stream_guard_blocked:
                        pending = _dfg.reverse_stream_flush(_rev_state, reverse_map=_rev_map)
                        if pending:
                            chunk = pending.encode("utf-8")
                            guarded_chunks, _ = _guard_stream_chunk(chunk)
                            for guarded_chunk in guarded_chunks:
                                if _first_byte_at is None:
                                    _first_byte_at = time.time()
                                capture.append(guarded_chunk)
                                usage_tracker.append(guarded_chunk)
                                yield guarded_chunk
                except Exception as exc:
                    stream_error = f"上游连接中断: {exc}"
                    logger.warning(f"[{key_alias}] {provider} model={model} → {stream_error}")
                finally:
                    await resp.aclose()
                    if monitor is not None:
                        monitor.stream_finished()
                    # 「首字延迟」：从请求到达端点到首个输出字节的耗时；
                    # 若从未产出字节（空流/失败）则取请求总耗时作为回退口径。
                    latency = int(((_first_byte_at or time.time()) - stream_ttfb_start) * 1000)
                    body_str = capture.build_text()
                    raw_body_str = raw_capture.build_text()
                    status = 200 if not stream_error else 502
                    response_meta = await _emit_stream_response_meta(status, latency, body_str)
                    if isinstance(response_meta, dict):
                        status = int(response_meta.get("status_code", status) or status)
                        body_str = str(response_meta.get("response_body", body_str) or "")
                        security_action_from_meta = str(response_meta.get("security_action", security_action) or "")
                        security_reason_from_meta = str(response_meta.get("security_reason", security_reason) or "")
                        if security_action_from_meta:
                            security_action = security_action_from_meta
                        if security_reason_from_meta:
                            security_reason = security_reason_from_meta
                        stream_error = str(response_meta.get("error", stream_error) or "")
                    tokens, usage_flags = await _build_usage_metrics(
                        request=request,
                        request_body=body,
                        response_body=body_str,
                        api_path=api_path,
                        key_alias=key_alias,
                        provider=provider,
                        adapter=adapter,
                        precomputed_tokens=usage_tracker.build_tokens(),
                    )
                    request_headers_for_log = request_headers_json
                    try:
                        headers_obj = json.loads(request_headers_json) if request_headers_json else {}
                        flags = []
                        if adapter and getattr(adapter, "_fallback_thinking_to_text", False):
                            flags.append("fallback_thinking_to_text")
                        if 200 <= status < 300 and not stream_error:
                            if tokens.get("prompt_tokens", 0) == 0 and tokens.get("completion_tokens", 0) == 0:
                                flags.append(FLAG_MISSING_USAGE_UPSTREAM)
                        if capture.truncated:
                            flags.append("stream_capture_truncated")
                        flags.extend(usage_flags)
                        if adapter and getattr(adapter, "_tool_trace_events", None):
                            if any("loop_guard_drop" in x for x in getattr(adapter, "_tool_trace_events", [])):
                                flags.append(FLAG_LOOP_GUARD_TRIGGERED)
                        tool_trace = ""
                        if adapter and getattr(adapter, "_tool_trace_events", None):
                            tool_trace = "; ".join(getattr(adapter, "_tool_trace_events", []))
                            if tool_trace:
                                headers_obj["x-akm-tool-trace"] = tool_trace[:2000]
                        if adapter and getattr(adapter, "_conversion_warnings", None):
                            conv_warn = ",".join(getattr(adapter, "_conversion_warnings", []))
                            if conv_warn:
                                headers_obj["x-akm-conv-warnings"] = conv_warn[:2000]
                        if security_action:
                            headers_obj["x-akm-security"] = f"{security_action}:{security_reason}"[:2000]
                        if security_changed and security_action not in ("", "warn"):
                            flags.append("security_response_rewritten")
                        elif security_action == "warn":
                            flags.append("security_response_warned")
                        if flags:
                            headers_obj["x-akm-flags"] = ",".join(flags)
                            request_headers_for_log = json.dumps(headers_obj, ensure_ascii=False)
                        elif tool_trace or security_action:
                            request_headers_for_log = json.dumps(headers_obj, ensure_ascii=False)
                        elif adapter and getattr(adapter, "_conversion_warnings", None):
                            request_headers_for_log = json.dumps(headers_obj, ensure_ascii=False)
                    except Exception:
                        request_headers_for_log = request_headers_json
                    # 换模型检测：取出上游实际返回的 model（buffer 已在上面的 build 中 flush，幂等）
                    _stream_response_model = usage_tracker.response_model()
                    await _submit_audit_log(request.app, {
                        "provider": provider,
                        "key_alias": key_alias,
                        "model": model,
                        "request_body": request_body_for_log if save_request_body else "",
                        "response_body": body_str if save_response_body else "",
                        "status_code": status,
                        "latency_ms": latency,
                        "error": stream_error or (f"{security_action}:{security_reason}" if security_action else ""),
"request_headers": request_headers_for_log,
                        "prompt_tokens": tokens.get("prompt_tokens", 0),
                        "completion_tokens": tokens.get("completion_tokens", 0),
                        "total_tokens": tokens.get("total_tokens", 0),
                        # cached_tokens 可能是 None（上游标记缓存未知），DB 列是 INTEGER，
                        # 落库统一写 0；「未知」语义靠 x-akm-flags 的 cache_unknown 标记区分
                        "cached_tokens": tokens.get("cached_tokens") or 0,
                        "cache_creation_tokens": tokens.get("cache_creation_tokens", 0),
                        "client_request_headers": client_request_headers_for_log if save_request_body else "",
                        "client_request_body": client_request_body_for_log,
                        "upstream_request_headers": str(result.get("upstream_headers_for_log", "") or "") if save_request_body else "",
                        "upstream_response_body": raw_body_str if save_response_body else "",
                        "attempts": _attempts_to_log(result),
                        "converted": 1 if adapter else 0,
                        # 换模型检测：从上游原始 SSE 里捕获的 model（不是转换后给客户端的）
                        "response_model": _stream_response_model,
                        "upstream_model": upstream_model,
                        "model_mismatch": _is_model_mismatch(upstream_model or model, _stream_response_model),
                    })
                    logger.info(f"[{key_alias}] {provider} model={model} → {status} {latency}ms (stream)")

            return StreamingResponse(
                stream_generator(),
                status_code=result["status_code"],
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        # ── 非流式响应 ──
        tokens, usage_flags = await _build_usage_metrics(
            request=request,
            request_body=body,
            response_body=result.get("body", ""),
            api_path=api_path,
            key_alias=result.get("key_alias", ""),
            provider=result.get("provider", ""),
            adapter=result.get("adapter"),
        )
        request_headers_for_log = request_headers_json
        try:
            headers_obj = json.loads(request_headers_json) if request_headers_json else {}
            adapter_for_log = result.get("adapter")
            if adapter_for_log and getattr(adapter_for_log, "_conversion_warnings", None):
                conv_warn = ",".join(getattr(adapter_for_log, "_conversion_warnings", []))
                if conv_warn:
                    headers_obj["x-akm-conv-warnings"] = conv_warn[:2000]
                    request_headers_for_log = json.dumps(headers_obj, ensure_ascii=False)
            if usage_flags:
                prev = headers_obj.get("x-akm-flags", "")
                merged = [x.strip() for x in (prev.split(",") if prev else []) if x.strip()]
                if result.get("security_action") == "warn":
                    if "security_response_warned" not in merged:
                        merged.append("security_response_warned")
                elif result.get("security_action") in ("mask", "block"):
                    if "security_response_rewritten" not in merged:
                        merged.append("security_response_rewritten")
                if result.get("security_action") and result.get("security_reason"):
                    headers_obj["x-akm-security"] = f"{result.get('security_action')}:{result.get('security_reason')}"[:2000]
                for f in usage_flags:
                    if f not in merged:
                        merged.append(f)
                headers_obj["x-akm-flags"] = ",".join(merged)
                request_headers_for_log = json.dumps(headers_obj, ensure_ascii=False)
            elif result.get("security_action") and result.get("security_reason"):
                headers_obj["x-akm-security"] = f"{result.get('security_action')}:{result.get('security_reason')}"[:2000]
                if result.get("security_action") == "warn":
                    headers_obj["x-akm-flags"] = "security_response_warned"
                else:
                    headers_obj["x-akm-flags"] = "security_response_rewritten"
                request_headers_for_log = json.dumps(headers_obj, ensure_ascii=False)
        except Exception:
            request_headers_for_log = request_headers_json
        # 换模型检测：必须用「转换前」的上游原始响应——result["body"] 是转换后
        # 给客户端的内容，协议转换器可能重写 model 字段，会导致误报
        _resp_model = _extract_response_model(result.get("upstream_response_body_for_log"))
        await _submit_audit_log(request.app, {
            "provider": result["provider"],
            "key_alias": result["key_alias"],
            "model": result["model"],
            "request_body": request_body_for_log if save_request_body else "",
            "response_body": result["body"] if save_response_body else "",
            "status_code": result["status_code"],
            "latency_ms": result["latency_ms"],
            "error": result["error"],
            "request_headers": request_headers_for_log,
            "prompt_tokens": tokens.get("prompt_tokens", 0),
            "completion_tokens": tokens.get("completion_tokens", 0),
            "total_tokens": tokens.get("total_tokens", 0),
            # cached_tokens 可能是 None（上游标记缓存未知），DB 列是 INTEGER，
            # 落库统一写 0；「未知」语义靠 x-akm-flags 的 cache_unknown 标记区分
            "cached_tokens": tokens.get("cached_tokens") or 0,
            "cache_creation_tokens": tokens.get("cache_creation_tokens", 0),
            "client_request_headers": client_request_headers_for_log if save_request_body else "",
            "client_request_body": client_request_body_for_log,
            "upstream_request_headers": str(result.get("upstream_headers_for_log", "") or "") if save_request_body else "",
            "upstream_response_body": str(result.get("upstream_response_body_for_log", "") or "") if save_response_body else "",
            "attempts": _attempts_to_log(result),
            "converted": 1 if result.get("adapter") else 0,
            # 换模型检测：上游原始响应里的 model + 三态标记（None=没取到）
            "response_model": _resp_model,
            "upstream_model": upstream_model,
            "model_mismatch": _is_model_mismatch(upstream_model or result["model"], _resp_model),
        })

        if result["key_alias"]:
            status = result["status_code"]
            elapsed = f"{result['latency_ms']}ms"
            err = f" error={result['error']}" if result["error"] else ""
            logger.info(
                f"[{result['key_alias']}] {result['provider']} "
                f"model={result['model']} → {status} {elapsed}{err}"
            )
        else:
            logger.warning(
                f"[{api_path}] model={result['model']} → {result['error']}"
            )

        if result["status_code"] == 503:
            write_error_log(
                source="proxy.forward",
                error=result["error"],
                request_path=api_path,
                extra={"model": result.get("model", ""), "key_alias": result.get("key_alias", "")},
            )
            return JSONResponse(status_code=503, content={"detail": "服务暂时不可用，请稍后重试"})
        if result["status_code"] == 502:
            write_error_log(
                source="proxy.forward",
                error=result["error"],
                request_path=api_path,
                extra={"model": result.get("model", ""), "key_alias": result.get("key_alias", "")},
            )
            return JSONResponse(status_code=502, content={"detail": "上游服务异常，请稍后重试"})

        return Response(
            content=result["body"],
            status_code=result["status_code"],
            media_type="application/json",
        )
    finally:
        if monitor is not None:
            monitor.request_finished()
