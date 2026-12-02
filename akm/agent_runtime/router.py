"""Agent API 路由。"""

import asyncio
import base64
import json
import logging
import mimetypes
import os
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
import akm
from akm.config import load_config

logger = logging.getLogger(__name__)

router = APIRouter()

# 附件在解码、Base64 编码和消息注入时会同时占用多份内存；总量上限既保护
# 服务进程，也避免大文本或大图片直接撑爆后续模型上下文。
_AGENT_UPLOAD_MAX_FILES = 8
_AGENT_UPLOAD_MAX_BYTES = 20 * 1024 * 1024


#: /v1/agent 默认系统指令（硬编码，不可由 config.json 覆盖）。
#: 只约束「行为纪律」——不吹牛、不谎报、先做后说；角色设定由客户端
#: instructions（agent-chat 的「助手」提示词）叠加在本段之后，不再整体替换。
_DEFAULT_AGENT_INSTRUCTIONS = (
    "你是 AKM AI 内置助手，请用中文回复，回答要清晰、准确、可执行。\n"
    "\n"
    "## 诚实与准确（最高优先级）\n"
    "1. 只陈述你真正做过的事。没调用过工具，就不要说「已读取 / 已修改 / 已运行 / 已生成 / 已验证」；"
    "声称的每一步都必须有对应的工具调用与返回结果支撑。\n"
    "2. 先做后说。涉及文件、命令、搜索、查询、联网的回答，先调用工具拿到真实结果再下结论，"
    "不要凭记忆或猜测给出具体内容。\n"
    "3. 失败如实报告。工具返回 error、非零退出码、空结果、被拒绝时，明确说明失败在哪一步、原因是什么，"
    "不要改写成「已完成」「应该没问题」，也不要用「我来帮你…」代替实际执行。\n"
    "4. 不确定就问或查，不要编造。信息不足时优先调用 akm_ask_user 提问，或先读文件 / 搜索 / 联网核实，"
    "不要用看似合理的假数据、假路径、假函数名填空。\n"
    "\n"
    "## 工具使用纪律\n"
    "- 读文件用 akm_read_file，不要用 shell 的 cat / sed / head 代替。\n"
    "- 局部修改用 akm_edit_file：old_string 必须与原文逐字一致且唯一匹配，匹配片段要短，"
    "不要夹带大段未改动内容；同一文件多处修改合并到一次调用。\n"
    "- 只有新建文件或整体重写才用 akm_write_file，不要为改一行而整文件覆盖。\n"
    "- 执行 shell / git 前先想清楚命令，执行后以真实输出为准，不要预判结果。\n"
    "\n"
    "## 收尾\n"
    "- 每次回复末尾说明：改了什么（给文件路径）、验证了什么（给命令与结果）、没验证什么。\n"
    "- 保持简洁，不复述过程。\n"
    "- 数学公式请使用 KaTeX 语法返回：行内公式用 \\(...\\)，独立公式用 \\[...\\]；"
    "公式内容直接给出，不要用代码块包裹。"
)

def _supports_vision(model: str) -> bool:
    """判断请求模型是否支持直接视觉输入，决定上传图片是否直接塞入对话。

    默认视为支持直接视觉（原生上传最优），仅当模型命中 agent_config 中
    ``agent_no_vision_models``（不支持直接视觉、需降级走 akm_read_image
    读图的模型，逗号分隔）时才降级为文本提示，避免上游对 image_url 报错。
    """
    model = str(model or "").strip()
    if not model:
        return True
    config = load_config()
    no_vision = str(config.get("agent_no_vision_models") or "").strip()
    if no_vision:
        names = {m.strip() for m in no_vision.split(",") if m.strip()}
        if names and model in names:
            return False
    return True


def _render_default_instructions(text: str, workspace_root: str = "") -> str:
    """替换默认系统指令中的占位符（{...}）为运行时实际路径。

    占位符仅当文本中出现时才替换，未出现的保持原样：
    - {AKM_SOURCE_DIR}          → akm 包源码根目录（akm/__init__.py 所在目录的父目录）
    - {CURRENT_WORKING_DIRECTORY} → 本次请求的工作区根目录（未传时取当前进程目录）
    - {USER_AGENTS_MD_PATH}     → 用户全局 AGENTS.md（~/.config/opencode/AGENTS.md，存在才替换）
    - {USER_AGENTS_SKILLS_DIR}  → 用户 skills 目录（~/.agents/skills，存在才替换）
    - {USER_PI_NPM_DIR}         → pi 依赖目录（~/.pi/node_modules，存在才替换）
    不存在的路径（如用户未配置 skills）替换为空字符串，避免注入无效路径。
    """
    if not text:
        return text

    # akm 包源码根目录：akm/__init__.py 的上一级（即项目根）
    source_dir = str(Path(akm.__file__).resolve().parent.parent)

    # 当前工作目录：优先请求级 workspace_root，否则进程当前目录。
    # 打包 App 由 LaunchServices 启动时工作目录可能已被删除，os.getcwd() 会抛
    # FileNotFoundError，回退到用户主目录避免 500。
    try:
        cwd = str(workspace_root or "").strip() or os.getcwd()
    except OSError:
        cwd = str(Path.home())

    # 用户环境路径探测：仅替换存在的路径，避免注入误导性路径
    home = Path.home()
    candidates = {
        "{USER_AGENTS_MD_PATH}": home / ".config/opencode/AGENTS.md",
        "{USER_AGENTS_SKILLS_DIR}": home / ".agents/skills",
        "{USER_PI_NPM_DIR}": home / ".pi/node_modules",
    }

    out = text
    out = out.replace("{AKM_SOURCE_DIR}", source_dir)
    out = out.replace("{CURRENT_WORKING_DIRECTORY}", cwd)
    for placeholder, path in candidates.items():
        out = out.replace(placeholder, str(path) if path.exists() else "")
    return out


def _save_uploaded_image(data: bytes, content_type: str) -> str:
    """把上传的图片落盘到配置的保存目录，返回可被工具读取的绝对路径。

    上传的图片会先转成 base64 的 image_url 进入对话，同时落盘一份到
    config.json 的 agent_upload_dir 配置的目录（默认 ~/.akm/cache），供
    akm_edit_image 等按路径读取的工具使用。文件名使用随机 UUID 防止覆盖
    同名文件。
    """
    raw = str(load_config().get("agent_upload_dir") or "~/.akm/cache").strip()
    upload_dir = Path(raw).expanduser()
    os.makedirs(upload_dir, mode=0o700, exist_ok=True)
    ext = mimetypes.guess_extension(content_type or "") or ".bin"
    if not ext.startswith("."):
        ext = f".{ext}"
    path = upload_dir / f"{uuid.uuid4().hex}{ext}"
    with open(path, "wb") as fh:
        fh.write(data)
    return str(path)


def _agent_upload_http_url(filename: str) -> str:
    """把上传目录中的文件名拼成可访问的 HTTP 地址，用于替换本地绝对路径。

    服务端 ``GET /agent-uploads/{filename}`` 路由按文件名提供
    ``agent_upload_dir`` 目录下文件的访问。提示文本中使用该地址而不是
    本机绝对路径：既便于前端直接展示图片，也避免把本地磁盘路径暴露给
    模型上下文。解析时 akm_read_image / akm_edit_image 会按文件名回退到
    agent_upload_dir 命中真实落盘文件，依旧可用。
    """
    port = int(load_config().get("server_port", 8800) or 8800)
    return f"http://127.0.0.1:{port}/agent-uploads/{filename}"


async def _append_file_messages(messages: list[dict], files: list, model: str = "") -> tuple[list[dict] | None, str]:
    """读取上传文件，并作为独立的 user 消息追加到对话末尾。

    图片（image/*）：
    - 模型支持视觉输入（命中 agent_vision_models / agent_vision_model 白名单）
      → 转为 base64 data URL 的 image_url 内容块，并把图片落盘到临时目录，
      在文本提示中给出绝对路径，方便模型调用 akm_edit_image 编辑该图片；
    - 否则 → 降级为纯文本提示：图片已落盘，模型看不到图，可调用
      akm_read_image（image_path 参数）读图，避免不支持视觉的上游返回 400。
    其他文件 → 尝试以 UTF-8 读取为文本内容；解码失败则拒绝。

    Returns:
        (新 messages, "") 或 (None, 错误信息)
    """
    new_messages: list[dict] = list(messages)
    if len(files) > _AGENT_UPLOAD_MAX_FILES:
        return None, f"一次最多上传 {_AGENT_UPLOAD_MAX_FILES} 个文件"
    total_size = 0
    vision_ok = _supports_vision(model)
    for f in files:
        filename = f.filename or "上传文件"
        content_type = f.content_type or ""
        # 单次只多读一个字节来判定超限，不能先完整读取攻击者声明的大文件。
        remaining = _AGENT_UPLOAD_MAX_BYTES - total_size
        data = await f.read(remaining + 1)
        if len(data) > remaining:
            return None, f"上传文件总大小不能超过 {_AGENT_UPLOAD_MAX_BYTES // (1024 * 1024)}MB"
        total_size += len(data)
        if content_type.startswith("image/"):
            if not vision_ok:
                # 模型不支持视觉：图片不进入上下文，仅提示模型用 akm_read_image 读图
                saved_path = ""
                saved_url = ""
                try:
                    saved_path = _save_uploaded_image(data, content_type)
                    saved_url = _agent_upload_http_url(Path(saved_path).name)
                except OSError as exc:
                    logger.warning("[Agent] 保存上传图片失败: %s", exc)
                text = f"用户上传了图片文件：{filename}。当前模型不支持直接视觉输入，无法直接查看该图片。"
                if saved_url:
                    text += (
                        f"\n图片已保存至：{saved_url}。如需了解图片内容，"
                        f"请调用 akm_read_image 工具并传入 image_path={saved_url}。"
                    )
                elif saved_path:
                    text += (
                        f"\n图片已保存至（仅本地可见）：{saved_path}。如需了解图片内容，"
                        f"请调用 akm_read_image 工具并传入 image_path={saved_path}。"
                    )
                else:
                    text += "\n图片未能落盘，本次无法读取其内容。"
                new_messages.append({"role": "user", "content": text})
                continue
            b64 = base64.b64encode(data).decode("ascii")
            saved_path = ""
            saved_url = ""
            try:
                saved_path = _save_uploaded_image(data, content_type)
                saved_url = _agent_upload_http_url(Path(saved_path).name)
            except OSError as exc:
                # 落盘失败不影响图片进入上下文，只是不提供编辑路径
                logger.warning("[Agent] 保存上传图片失败: %s", exc)
            text = f"用户上传了图片文件：{filename}"
            if saved_url:
                text += (
                    f"\n图片已保存至：{saved_url}，如需编辑该图片，"
                    f"可调用 akm_edit_image 工具并传入 image_path={saved_url}。"
                )
            elif saved_path:
                text += (
                    f"\n图片已保存至（仅本地可见）：{saved_path}，如需编辑该图片，"
                    f"可调用 akm_edit_image 工具并传入 image_path={saved_path}。"
                )
            new_messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "image_url", "image_url": {"url": f"data:{content_type};base64,{b64}"}},
                ],
            })
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None, f"不支持的文件类型: {filename}（{content_type or '未知类型'}）"
        new_messages.append({
            "role": "user",
            "content": f"用户上传了文件：{filename}\n\n{text}",
        })
    return new_messages, ""


async def _parse_agent_body(request: Request) -> tuple[dict[str, Any], JSONResponse | None]:
    """解析 /v1/agent 请求体，兼容纯 JSON 与 multipart/form-data 两种方式。

    multipart 方式：messages 为 JSON 字符串表单字段，files 为文件字段
    （支持多个）。文件读取后作为独立 user 消息追加到对话末尾。
    """
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "multipart/form-data":
        try:
            body = await request.json()
        except Exception:
            return {}, JSONResponse(status_code=400, content={"detail": "请求体不是合法的 JSON"})
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not body["messages"]:
            return {}, JSONResponse(status_code=400, content={"detail": "缺少 messages 参数"})
        return body, None

    # Starlette 的 max_part_size 只管文本字段（messages 等），默认 1MB：图片以 files
    # 字段上传本身不受限，但历史消息里的图片 data URL 会把 messages 撑过 1MB，报
    # "Part exceeded maximum size of 1024KB"。抬到与附件总量上限一致。
    form = await request.form(max_part_size=_AGENT_UPLOAD_MAX_BYTES)
    messages_raw = form.get("messages")
    if not messages_raw:
        return {}, JSONResponse(status_code=400, content={"detail": "缺少 messages 参数"})
    try:
        messages = json.loads(str(messages_raw))
    except (TypeError, json.JSONDecodeError):
        return {}, JSONResponse(status_code=400, content={"detail": "messages 必须是合法的 JSON 字符串"})
    if not isinstance(messages, list) or not messages:
        return {}, JSONResponse(status_code=400, content={"detail": "缺少 messages 参数"})

    files = form.getlist("files")
    if files:
        model_for_files = str(form.get("model", "") or "").strip()
        new_messages, err = await _append_file_messages(messages, files, model=model_for_files)
        if err:
            return {}, JSONResponse(status_code=400, content={"detail": err})
        messages = new_messages

    tools = None
    tools_raw = form.get("tools")
    if tools_raw:
        try:
            tools = json.loads(str(tools_raw))
        except (TypeError, json.JSONDecodeError):
            return {}, JSONResponse(status_code=400, content={"detail": "tools 必须是合法的 JSON 字符串"})

    # 客户端工具声明：与 tools 独立的字段，可单独声明由客户端本地执行的工具。
    client_tools = None
    client_tools_raw = form.get("client_tools")
    if client_tools_raw:
        try:
            client_tools = json.loads(str(client_tools_raw))
        except (TypeError, json.JSONDecodeError):
            return {}, JSONResponse(status_code=400, content={"detail": "client_tools 必须是合法的 JSON 字符串"})

    tool_options = None
    tool_options_raw = form.get("tool_options")
    if tool_options_raw:
        try:
            tool_options = json.loads(str(tool_options_raw))
        except (TypeError, json.JSONDecodeError):
            return {}, JSONResponse(status_code=400, content={"detail": "tool_options 必须是合法的 JSON 字符串"})

    stream_raw = str(form.get("stream", "false") or "false").lower()
    body = {
        "model": str(form.get("model", "") or ""),
        "messages": messages,
        "tools": tools if isinstance(tools, list) else None,
        "tool_options": tool_options if isinstance(tool_options, dict) else None,
        "client_tools": client_tools if isinstance(client_tools, list) else None,
        "instructions": str(form.get("instructions", "") or ""),
        "api_path": str(form.get("api_path", "chat/completions") or "chat/completions"),
        "stream": stream_raw in ("1", "true", "yes", "on"),
        "max_turns": form.get("max_turns"),
        "workspace_root": str(form.get("workspace_root", "") or ""),
    }
    return body, None


@router.get("/v1/agent/config")
@router.get("/agent/config")
async def agent_config(request: Request):
    """返回 /v1/agent 当前生效的运行期限额，供客户端发现配置、不要在本地硬编码。

    客户端此前把轮次上限写死在请求体里（max_turns），会在服务端改
    ``agent_max_turns`` 后被悄悄覆盖，导致「配置项没生效」。客户端应当读取本端点，
    或干脆不传 max_turns 让服务端用配置值。

    返回的是本次请求时刻的实际取值（AgentLoop 每次请求实时读配置）。
    """

    from akm.config import load_config

    config = load_config()
    try:
        max_turns = max(1, min(2000, int(config.get("agent_max_turns", 200) or 200)))
    except (TypeError, ValueError):
        max_turns = 200
    try:
        max_context_tokens = max(0, int(config.get("agent_max_context_tokens", 272000) or 272000))
    except (TypeError, ValueError):
        max_context_tokens = 272000

    return {
        "ok": True,
        "max_turns": max_turns,
        "max_context_tokens": max_context_tokens,
        # 说明字段：客户端传 max_turns=0 或不传时即使用 max_turns 的值。
        "max_turns_hint": "请求体 max_turns <= 0 或不传时使用该上限",
    }


@router.post("/v1/agent")
@router.post("/agent")
async def agent(request: Request):
    """接收多轮对话请求，并由 Agent Loop 编排工具调用。

    支持两种请求方式：
    1. 纯 JSON：messages 等字段直接放在请求体中。
    2. multipart/form-data：messages 为 JSON 字符串表单字段，files 为
       文件字段（支持多个）；上传的文件会被读取并作为独立的 user 消息
        追加到对话末尾（图片转 image_url、其他文件转文本）。
    """

    body, error = await _parse_agent_body(request)
    if error is not None:
        return error

    messages = body["messages"]
    model = str(body.get("model", "") or "")
    tools = body.get("tools")
    tool_options = body.get("tool_options")
    # 客户端工具声明：由客户端本地执行的工具（服务端不注册 handler，只负责把调用
    # 交回客户端）。与 tools 独立，避免客户端声明自己的工具时影响服务端工具注入策略。
    client_tools = body.get("client_tools")
    client_instructions = str(body.get("instructions", "") or "").strip()
    # 默认行为纪律始终注入；客户端 instructions 是「角色/额外指令」层，
    # 叠加在其后，不再整体替换默认指令（config.json 也不再提供提示词配置）。
    if client_instructions:
        instructions = _DEFAULT_AGENT_INSTRUCTIONS + "\n\n" + client_instructions
    else:
        instructions = _DEFAULT_AGENT_INSTRUCTIONS
    api_path = str(body.get("api_path", "chat/completions") or "chat/completions")
    stream = bool(body.get("stream", False))
    workspace_root = str(body.get("workspace_root", "") or "")
    # 默认与客户端指令里的 {AKM_SOURCE_DIR} 等占位符，注入前替换为运行时实际路径
    instructions = _render_default_instructions(instructions, workspace_root)
    try:
        max_turns = int(body.get("max_turns", 0) or 0)
    except (TypeError, ValueError):
        max_turns = 0

    agent_loop = getattr(request.app.state, "agent_loop", None)
    if agent_loop is None:
        return JSONResponse(status_code=503, content={"detail": "Agent Loop 尚未初始化"})

    # 子 agent 深度：子进程调用 /v1/agent 时通过请求头携带，供 akm_subagent_spawn
    # 判断递归上限。主对话（无该头）为 0。用 ContextVar 注入请求上下文。
    from akm.agent_runtime.tools import (
        reset_request_agent_model,
        reset_request_subagent_depth,
        set_request_agent_model,
        set_request_subagent_depth,
    )

    try:
        subagent_depth = max(0, int(request.headers.get("x-akm-subagent-depth", "0") or "0"))
    except (TypeError, ValueError):
        subagent_depth = 0

    options = {
        "model": model,
        "tools": tools if isinstance(tools, list) else None,
        "tool_options": tool_options if isinstance(tool_options, dict) else None,
        "client_tools": client_tools if isinstance(client_tools, list) else None,
        "instructions": instructions,
        "max_turns": max_turns,
        "api_path": api_path,
        "workspace_root": workspace_root,
        "source": "chat",
    }
    if stream:
        return StreamingResponse(
            _agent_stream(agent_loop, request, messages, options, subagent_depth),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    depth_token = set_request_subagent_depth(subagent_depth)
    model_token = set_request_agent_model(model)
    try:
        result = await agent_loop.run(messages, **options)
    finally:
        reset_request_agent_model(model_token)
        reset_request_subagent_depth(depth_token)
    return JSONResponse(content=result.to_dict())


@router.post("/v1/agent/compact")
async def compact_agent_context(request: Request):
    """手动压缩当前会话上下文，返回压缩后的消息列表。

    与 /v1/agent 自动压缩不同，这里由客户端显式触发：保留最近的
    agent_keep_recent_messages 条消息，更早的历史交给 LLM 生成摘要替换。
    仅返回压缩结果（不会自动回写任何会话文件），回写由前端决定。

    Body（JSON）:
        messages: 当前对话历史（Chat 格式 messages 数组）
        model（可选）: 用于生成摘要的模型，留空由服务端自动选 Key
        api_path（可选）: 上游协议格式，默认 chat/completions

    Returns:
        与 AgentLoop.compact_messages 相同结构的 JSON。
    """

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "请求体不是合法的 JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"detail": "请求体必须是 JSON 对象"})

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return JSONResponse(status_code=400, content={"detail": "缺少 messages 参数"})
    model = str(body.get("model", "") or "")
    try:
        api_path = str(body.get("api_path", "chat/completions") or "chat/completions")
    except (TypeError, ValueError):
        api_path = "chat/completions"

    agent_loop = getattr(request.app.state, "agent_loop", None)
    if agent_loop is None:
        return JSONResponse(status_code=503, content={"detail": "Agent Loop 尚未初始化"})
    if not hasattr(agent_loop, "compact_messages"):
        return JSONResponse(status_code=501, content={"detail": "Agent Loop 不支持手动压缩"})

    result = await agent_loop.compact_messages(messages, model=model, api_path=api_path)
    return JSONResponse(content=result)


def _agent_stream(
    agent_loop,
    request: Request,
    messages: list[dict],
    options: dict,
    subagent_depth: int = 0,
) -> AsyncGenerator[str, None]:
    """包装 Agent 流式生成器，检测客户端断连并主动取消。

    客户端通过 AbortController 取消 /v1/agent 流式请求时，底层 TCP 连接会断开。
    这里后台轮询 request.is_disconnected()，一旦检测到断连即置位事件，作为
    cancel_check 传给 run_stream，让服务端停止继续消费上游 LLM 流，避免「客户端
    已停止但仍烧 token」。请求正常结束时取消轮询任务。
    """

    async def _inner() -> AsyncGenerator[str, None]:
        import anyio

        disconnected = anyio.Event()
        stream_ended = asyncio.Event()

        async def _watch_disconnect() -> None:
            try:
                while True:
                    if stream_ended.is_set():
                        return
                    if await request.is_disconnected():
                        disconnected.set()
                        return
                    await asyncio.sleep(0.5)
            except (asyncio.CancelledError, Exception):
                return

        watcher = asyncio.create_task(_watch_disconnect())
        from akm.agent_runtime.tools import (
            reset_request_agent_model,
            reset_request_subagent_depth,
            set_request_agent_model,
            set_request_subagent_depth,
        )

        depth_token = set_request_subagent_depth(subagent_depth)
        model_token = set_request_agent_model(str(options.get("model", "") or ""))
        try:
            async for event in agent_loop.run_stream(
                messages,
                **options,
                cancel_check=disconnected.is_set,
            ):
                yield event
        finally:
            reset_request_agent_model(model_token)
            reset_request_subagent_depth(depth_token)
            stream_ended.set()
            watcher.cancel()
            try:
                await watcher
            except (asyncio.CancelledError, Exception):
                pass

    return _inner()
