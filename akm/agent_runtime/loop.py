"""Agent Loop — 多轮工具调用编排器

与 proxy.py 的分工：
- proxy.py：单次 LLM 调用的转发、重试、协议转换、Key 选择
- agent_loop.py：多轮编排，循环调用 LLM → 解析 tool_calls → 执行工具 → 回传结果
"""

import asyncio
import json
import inspect
import logging
import time
from typing import Any, AsyncGenerator, Awaitable, Callable, Optional

from akm.agent_runtime import skills as _skills
from akm.config import load_config

logger = logging.getLogger("akm.agent_runtime.loop")

# 未传 tools 时默认不注入的内置工具（联网搜索、图片生成/编辑等涉及外部服务
# 调用与资源消耗的工具；客户端如需使用须在 tools 中显式声明）。
# 注意：写文件（write/edit/make_dir/delete）与 shell/git 工具**不在**排除之列，
# 它们始终注册并默认下发。
_DEFAULT_EXCLUDED_TOOLS: frozenset[str] = frozenset(
    {
        "tavily_search",
        "akm_generate_image",
        "akm_edit_image",
    }
)

# Chat 客户端的轻量开关协议：普通工具完全由服务端当前注册状态决定，只有联网
# 搜索和图片生成/编辑工具可由界面显式启用。读图不受 chat 图片开关控制：只有
# agent_read_image_enabled 开启、工具已在服务启动时注册后，才会随普通工具自动注入，
# 这样非视觉模型上传图片时仍可获取描述。与 _DEFAULT_EXCLUDED_TOOLS 分开，避免改变
# 未升级客户端未传 tool_options 时的既有默认行为。
_CHAT_OPTIONAL_TOOLS: frozenset[str] = frozenset(
    {
        "tavily_search",
        "akm_generate_image",
        "akm_edit_image",
    }
)

# 框架工具：除上下文管理外，还包括「向用户澄清提问」的交互工具。
# 与业务工具不同，这些工具不注册到 ToolRegistry（其 handler 需要访问当前
# 运行的 AgentLoop 上下文），而是由 AgentLoop 在 run/run_stream 内部内联
# 拦截处理。默认模式下随内置工具注入；白名单模式下需客户端显式声明。
# 交互澄清工具 akm_ask_user 在默认注入（未传 tools）与白名单注入（传了
# tools）时都可用，只有显式传空数组 [] 时才会被排除。
# 客户端工具标记：调用方在工具声明上加 "x-akm-client-tool": true，表示该工具
# 由客户端本地执行（服务端不注册 handler，只负责把调用交回客户端）。标记只写在
# 请求体里，注入上游前会被剥掉，避免未知字段影响第三方 API 的严格校验。
# 同名规则见 AgentLoop._plan_tools：服务端已注册的工具优先。
_CLIENT_TOOL_FLAG: str = "x-akm-client-tool"


_AGENT_ASK_USER_TOOL: str = "akm_ask_user"
_AGENT_CONTEXT_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": _AGENT_ASK_USER_TOOL,
            "description": (
                "当你需要向用户确认信息才能继续时调用本工具：用户上一条消息"
                "信息不完整、存在歧义、缺少关键参数，或你需要用户做选择时，"
                "把想确认的内容作为 question 传给本工具，等待用户回答后继续。"
                "问题要具体、一次只问一件事，避免让用户费解。"
                "如果不传 options，用户以自由文本回答；传了 options 则用户从"
                "选项中挑选（multiple=true 可多选，否则单选）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "需要向用户确认的问题，需具体明确",
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "可选的候选答案列表。不传时用户自由文本回答；"
                            "传入后用户从这些选项中挑选回答"
                        ),
                    },
                    "multiple": {
                        "type": "boolean",
                        "description": (
                            "传了 options 时是否允许用户多选（默认 false 单选）。"
                            "不传 options 时本字段无意义"
                        ),
                    },
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "akm_context_status",
            "description": (
                "查询当前对话上下文的 token 占用情况：返回估算的已用 token 数、"
                "上限与剩余空间，用于判断是否需要压缩早期历史。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "akm_compact_context",
            "description": (
                "主动压缩当前对话的早期历史为一段摘要，保留最近约 agent_keep_recent_messages 条消息"
                "（工具调用与配对消息会自动完整保留），用于在上下文接近上限时释放空间，不丢失关键信息。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

# ── 工具网关（按需加载）────────────────────────────────────────────────────
# 注册表工具数超过 agent_tool_gateway_threshold 时，只把「常用工具」直接写进 tools，
# 其余长尾工具折叠成两个网关工具：
#   akm_list_tools  查询工具名/描述，按 name 取完整 parameters
#   akm_call_tool   按名字执行一个被折叠的工具
# 为什么值得折叠：tools 声明是每次上游请求的固定前缀（当前 44 个工具约 22KB），
# 长尾工具的 schema 只有真被调用时才需要进入上下文。常驻名单刻意选「每一步都可能
# 用到」的工具——把它们也折叠会让每个基础操作多花 list+call 两轮，反而更慢更贵。
_TOOL_GATEWAY_LIST_NAME: str = "akm_list_tools"
_TOOL_GATEWAY_CALL_NAME: str = "akm_call_tool"
_TOOL_GATEWAY_NAMES: frozenset[str] = frozenset({
    _TOOL_GATEWAY_LIST_NAME,
    _TOOL_GATEWAY_CALL_NAME,
})

#: 折叠后仍然直接下发的工具名：渲染、知识库、skill、读图、联网搜索。
#: 名字必须与 tools.py 里注册的工具名一致；改名时两处要同步（`akm_render` 与
#: render_schema 的一致性由 tests/test_agent_tool_gateway.py 兜住）。
#:
#: **文件与工作区工具（read/write/edit/list/glob/grep/shell/git 等）刻意不常驻**：
#: 按当前配置这 12 个占全部 tools 声明的大头，而多数对话并不改文件；需要时由模型
#: 走 akm_list_tools + akm_call_tool 两轮换取 schema。代价是「真正要连续读写文件」
#: 的任务每次都多两轮，可用 agent_tool_gateway_enabled=false 回退成全量下发。
#: 联网搜索与图片类保留直连——它们是高频且用完即弃的单次调用，折叠只增加延迟。
_GATEWAY_PINNED_TOOLS: frozenset[str] = frozenset({
    "akm_render",
    # 渲染字段查阅：与 akm_render 配套，折叠它会让「查字段」变成
    # akm_list_tools → akm_call_tool → akm_render_schema 三层，得不偿失。
    "akm_render_schema",
    "akm_search_kb",
    "akm_load_skill",
    "akm_read_image",
    "akm_generate_image",
    "akm_edit_image",
    "tavily_search",
    "akm_fetch_url",
    # MCP 代理入口：它本身是「网关式」工具，折叠它会让使用链路变成三层
    # （akm_call_tool → akm_load_mcp → 真正的 MCP 工具）。未启用 MCP 时该工具
    # 根本不注册，这里写名字不影响折叠结果。
    "akm_load_mcp",
})

#: 未声明 ``max_result_chars`` 的工具的兜底结果上限（字符）。工具结果会原样进
#: messages 并在后续每轮重复计费，没有兜底上限时单个工具吐 1MB 就能把上下文吃穿。
#: 取 200k（≈50k token）只拦异常大的输出，正常工作流里的结果撞不到这条线。
_DEFAULT_MAX_RESULT_CHARS: int = 200_000

#: 上下文摘要请求的输入上限（字符）。摘要要把旧历史整体序列化后发给上游，超长时
#: 必然 400，然后降级丢掉**全部**旧历史；有了上限就只摘要装得下的部分，
#: 至少能保住最近这段。120k ≈ 30k token，对摘要这种一次性调用已经足够宽裕。
_SUMMARY_INPUT_MAX_CHARS: int = 120_000

#: 折叠生效时追加给模型的系统指引。不写这段，模型看到工具清单里没有某个能力，
#: 会直接回答「我做不到」，而不是先去 akm_list_tools 查一次。
_TOOL_GATEWAY_GUIDE = """
## 工具按需加载

为了控制上下文体积，本次对话只直接列出常用工具，其余工具已折叠——**不在工具清单里
不代表没有这个能力**。需要用到清单外的能力时：

1. 先调 `akm_list_tools`：传 `query` 关键词找工具名，或传 `name` 取该工具的完整参数结构；
2. 再调 `akm_call_tool`：`name` 填工具名，`arguments` 按上一步的 `parameters` 组织。

不要因为工具没有直接出现就回答「做不到」，也不要用 shell / 写文件去绕过本来存在的工具。
"""


def _tool_exec_timeout_sec() -> float:
    """单次工具执行超时秒数；0 表示不限制。

    每次现读配置，避免改了设置要重启进程才生效（与 _effective_max_turns 同口径）。
    """
    try:
        value = int(load_config().get("agent_tool_exec_timeout_sec", 300) or 0)
    except (TypeError, ValueError):
        return 300.0
    return float(max(0, value))


def _inject_tool_gateway_guide(working_messages: list[dict]) -> None:
    """把按需加载引导追加到 system 消息（就地修改；没有 system 消息时插到最前）。"""
    if not working_messages:
        return
    first = working_messages[0]
    if isinstance(first, dict) and first.get("role") == "system":
        first["content"] = str(first.get("content", "")) + "\n\n" + _TOOL_GATEWAY_GUIDE
    else:
        working_messages.insert(0, {"role": "system", "content": _TOOL_GATEWAY_GUIDE})

def _inject_skills_index(working_messages: list[dict]) -> None:
    """把 skills 索引追加到 system 消息（就地修改；没有 system 消息时插到最前）。

    索引只是名字+描述，不是正文：全量正文实测约 55k token，无法常驻。
    索引的引导话术和「工具按需加载」的措辞保持同一口径，避免模型把 skill
    和工具网关当成两套机制去理解。
    """
    index_text = _skills.build_index_text()
    if not index_text:
        return
    if not working_messages:
        return
    first = working_messages[0]
    if isinstance(first, dict) and first.get("role") == "system":
        first["content"] = str(first.get("content", "")) + "\n\n" + index_text
    else:
        working_messages.insert(0, {"role": "system", "content": index_text})


#: 工具模式（akm_render）开启时追加给模型的系统指引。


def _gateway_inner_name(tc_name: str, tc_args: object) -> str:
    """网关调用时返回内层工具名，其余情况返回空串。

    仅用于 SSE 事件与日志展示：模型看到的工具是 ``akm_call_tool``，但用户真正关心的是
    它内层执行了哪个工具。事件里额外带一个 ``inner_name`` 字段，旧前端忽略它也不会坏。
    """
    if tc_name != _TOOL_GATEWAY_CALL_NAME or not isinstance(tc_args, dict):
        return ""
    return str(tc_args.get("name") or "").strip()
#: 不注入这段，模型默认只会用 markdown 描述，基本不会主动调用渲染工具。
#: 只写「什么时候用 / 一次几块 / 别重复正文」三件事，避免把 system prompt 撑长。
_RENDER_GUIDE = """
## 结构化卡片（akm_render）

回答里出现下列内容时，**优先调用 akm_render 直接出卡片**，不要只用文字或 markdown 描述：
关键指标数字、多维对比、时间线、趋势与分布、进度占比、分栏任务。

- 一次调用**只渲染 2~3 个块**；内容多就分**多次调用**（每轮 2~3 块），让卡片随回答逐步出现，
  不要一次性堆满整屏（用户界面会突然跳出一大块，观感很差）。
- 调用前先用一句话说明这张卡片回答什么问题；调用后不要再重复描述卡片里的数据。
- 段落、标题、代码块、普通表格、列表交给正文 markdown，不要塞进卡片。
"""


def _render_guide() -> str:
    """按配置返回渲染指引：工具模式开启时才有内容，关闭时返回空串（零行为变化）。"""
    try:
        return _RENDER_GUIDE if load_config().get("agent_render_enabled") is True else ""
    except Exception:  # noqa: BLE001 - 配置读取异常绝不能影响请求本身
        return ""


# Agent Loop 最大迭代次数，防止工具调用无限循环（可通过 config.json 覆盖）


def _strip_client_tool_flag(declared: dict) -> dict:
    """去掉工具声明里的客户端标记，其余字段原样保留。

    标记只用于服务端识别执行方，不应随工具定义发给上游 LLM（部分供应商对
    tools 里的未知字段做严格校验会直接报 400）。
    """
    return {key: value for key, value in declared.items() if key != _CLIENT_TOOL_FLAG}


class ToolDef:
    """工具定义，兼容 OpenAI function calling 格式"""

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict,
        handler: Callable,
        max_result_chars: int = 0,
    ):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler
        # 结果字符预算：0 表示不裁剪。文本型工具（shell/grep/glob）声明上限，
        # 避免单次工具结果把 messages 上下文预算吃穿；结构化结果（如 akm_render
        # 的 layout JSON）保持 0，裁剪会破坏前端渲染所需的 JSON 结构。
        self.max_result_chars = max(0, int(max_result_chars or 0))

    def to_openai(self) -> dict:
        """转为 OpenAI tool 格式"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """全局工具注册中心

    Agent Loop 通过 execute() 查找并执行工具。
    """

    _instance: Optional["ToolRegistry"] = None

    def __init__(self):
        self._tools: dict[str, ToolDef] = {}

    @classmethod
    def instance(cls) -> "ToolRegistry":
        """获取全局单例"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        """重置注册表（主要用于测试）"""
        if cls._instance is not None:
            cls._instance._tools.clear()
        cls._instance = None

    def register(self, tool_def: ToolDef) -> None:
        """注册一个工具"""
        if tool_def.name in self._tools:
            logger.warning("[ToolRegistry] 工具名冲突，将覆盖: %s", tool_def.name)
        self._tools[tool_def.name] = tool_def
        logger.info("[ToolRegistry] 注册工具: %s (共 %d 个)", tool_def.name, len(self._tools))

    def unregister(self, name: str) -> None:
        """注销一个工具"""
        self._tools.pop(name, None)
        logger.info("[ToolRegistry] 注销工具: %s (剩余 %d 个)", name, len(self._tools))

    def get_handler(self, name: str) -> Optional[Callable]:
        """获取工具的执行函数"""
        tool = self._tools.get(name)
        return tool.handler if tool else None

    def get_definition(self, name: str) -> Optional[ToolDef]:
        """获取服务端注册的完整工具定义，供覆盖同名客户端声明。"""
        return self._tools.get(name)

    def list_tools(self) -> list[dict]:
        """以 OpenAI 格式返回所有已注册工具的定义"""
        return [t.to_openai() for t in self._tools.values()]

    def __len__(self) -> int:
        return len(self._tools)

    async def execute(self, name: str, arguments: dict) -> str:
        """执行指定工具，返回序列化后的结果字符串

        Args:
            name: 工具名称
            arguments: 工具参数（key-value dict）

        Returns:
            工具执行结果序列化后的字符串（JSON 或纯文本）
        """
        handler = self.get_handler(name)
        if handler is None:
            error_msg = f"未找到工具: {name}"
            logger.warning("[ToolRegistry] %s", error_msg)
            return json.dumps({"error": error_msg}, ensure_ascii=False)

        try:
            if inspect.iscoroutinefunction(handler):
                result = await handler(**arguments)
            else:
                result = handler(**arguments)
        except Exception as e:
            error_msg = f"工具执行异常: {e}"
            logger.warning("[ToolRegistry] %s(%s) 异常: %s", name, arguments, error_msg)
            return json.dumps({"error": str(e)}, ensure_ascii=False)

        if isinstance(result, str):
            return self._clip_result(name, result)
        try:
            return self._clip_result(name, json.dumps(result, ensure_ascii=False))
        except (TypeError, ValueError):
            return self._clip_result(name, str(result))

    def _clip_result(self, name: str, text: str) -> str:
        """按工具声明的结果预算裁剪超长输出；未声明时用兜底上限。

        为什么需要：工具结果会原样进 messages 并在后续每一轮重复计费，单个工具
        吐 1MB 就能把上下文预算吃穿。裁剪保留首尾、中间省略，并显式标注「被截断」，
        避免模型误以为拿到了完整内容。

        ``max_result_chars=0``（未声明）不再等于「不限制」，而是回落到
        ``_DEFAULT_MAX_RESULT_CHARS``：全库 45 个工具里只有 7 个声明了预算，
        ``akm_call_tool`` / ``tavily_search`` 这类透传外部输出的工具此前完全没有
        上限。需要「绝对不许截断」的工具（如 ``akm_render`` 的 layout JSON，
        截断会产生非法 JSON）必须显式声明一个足够大的预算，而不是靠 0。
        """
        definition = self.get_definition(name)
        budget = getattr(definition, "max_result_chars", 0) if definition else 0
        if not budget:
            budget = _DEFAULT_MAX_RESULT_CHARS
        if len(text) <= budget:
            return text
        head = budget // 2
        tail = budget - head
        return (
            text[:head]
            + f"\n...(工具结果超过 {budget} 字符，已截断；原始 {len(text)} 字符，中间内容省略)\n"
            + text[-tail:]
        )


def _extract_tool_calls_from_response(response_body: str) -> list[dict]:
    """从 LLM 非流式响应中提取 tool_calls，兼容 Chat/Responses/Messages 三种协议

    Returns:
        [{"id": "", "name": "", "arguments": "{}"}, ...]
    """
    try:
        data = json.loads(response_body)
    except (TypeError, json.JSONDecodeError):
        return []

    if not isinstance(data, dict):
        return []

    # Chat 格式：choices[0].message.tool_calls
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message", {})
        if isinstance(msg, dict):
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                return [
                    {
                        "id": tc.get("id", ""),
                        "name": (tc.get("function", {}) or {}).get("name", ""),
                        "arguments": (tc.get("function", {}) or {}).get("arguments", "{}"),
                    }
                    for tc in tool_calls
                    if isinstance(tc, dict)
                ]

    # Responses 格式：output[] 中的 function_call
    output = data.get("output")
    if isinstance(output, list):
        result = []
        for item in output:
            if isinstance(item, dict) and item.get("type") == "function_call":
                result.append({
                    "id": item.get("call_id", item.get("id", "")),
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", "{}"),
                })
        if result:
            return result

    # Messages 格式：content[] 中的 tool_use 块
    content = data.get("content")
    if isinstance(content, list):
        result = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                result.append({
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                })
        if result:
            return result

    return []


def _extract_text_content(response_body: str) -> str:
    """从 LLM 非流式响应中提取纯文本内容，兼容 Chat/Responses/Messages 三种协议"""
    try:
        data = json.loads(response_body)
    except (TypeError, json.JSONDecodeError):
        return ""

    if not isinstance(data, dict):
        return ""

    # Chat 格式：choices[0].message.content
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message", {})
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str):
                return content

    # Responses 格式：output[].content[].text
    output = data.get("output")
    if isinstance(output, list):
        texts = []
        for item in output:
            if isinstance(item, dict) and item.get("type") == "message":
                for part in (item.get("content") or []):
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        texts.append(part.get("text", ""))
        if texts:
            return "\n".join(texts)

    # Messages 格式：content[].text
    content = data.get("content")
    if isinstance(content, list):
        texts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(block.get("text", ""))
        return "\n".join(texts)

    return ""


def _extract_reasoning_content(response_body: str) -> str:
    """从 LLM 非流式响应中提取 Chat 格式的推理内容。"""
    try:
        data = json.loads(response_body)
    except (TypeError, json.JSONDecodeError):
        return ""

    if not isinstance(data, dict):
        return ""

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    message = choices[0].get("message", {})
    if not isinstance(message, dict):
        return ""
    reasoning = message.get("reasoning_content")
    return reasoning if isinstance(reasoning, str) else ""


def _estimate_text_tokens(text: str) -> int:
    """粗略估算一段文本的 token 数（不含消息结构开销）

    中文等 CJK 字符约 1 token/字符，其余字符约 4 字符 ≈ 1 token。
    仅用于触发上下文压缩的粗粒度判断，不追求精确。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + other // 4


def _estimate_messages_tokens(messages: list[dict]) -> int:
    """粗略估算整个对话历史的 token 数

    兼容 content 为字符串或内容块列表（text / image_url 等）两种形态，
    并把 tool_calls 参数 JSON 计入；每条消息额外加少量固定结构开销。
    """
    total = 0
    for msg in messages or []:
        content = msg.get("content")
        if isinstance(content, str):
            total += _estimate_text_tokens(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    total += _estimate_text_tokens(str(block.get("text", "")))
                elif block.get("type") == "image_url":
                    # 图片内容按固定 token 估算，避免 base64 数据撑爆估算
                    total += 1000
                else:
                    total += _estimate_text_tokens(json.dumps(block, ensure_ascii=False))
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if isinstance(tc, dict):
                    total += _estimate_text_tokens(json.dumps(tc, ensure_ascii=False))
        total += 4  # 每条消息固定结构开销
    return total


class AgentResult:
    """Agent Loop 运行结果"""

    def __init__(
        self,
        ok: bool,
        final_message: dict | None = None,
        messages: list[dict] | None = None,
        turns: int = 0,
        error: str = "",
        usage: dict | None = None,
        compacted: int = 0,
        ask_user: dict | None = None,
        client_tool_call: dict | None = None,
        layout: dict | None = None,
    ):
        self.ok = ok
        self.final_message = final_message or {}
        self.messages = messages or []
        self.turns = turns
        self.error = error
        self.usage = usage or {}
        self.compacted = compacted  # 本次运行中上下文被压缩的次数
        self.ask_user = ask_user  # 非空表示 AI 需要向用户澄清提问（见 akm_ask_user）
        self.client_tool_call = client_tool_call  # 非空表示本次轮次等待客户端执行该工具
        # 结构化布局（AG-UI，见 layout_agent.py）：None 表示未启用/正文过短/生成失败
        self.layout = layout

    def to_dict(self) -> dict:
        """转为可序列化的 dict"""
        return {
            "ok": self.ok,
            "final_message": self.final_message,
            "messages": self.messages,
            "turns": self.turns,
            "error": self.error,
            "usage": self.usage,
            "compacted": self.compacted,
            "ask_user": self.ask_user,
            "client_tool_call": self.client_tool_call,
            # 结构化布局（AG-UI）：只有配置了布局模型且生成成功时才有值。
            # 纯增字段——旧客户端忽略它照样按 markdown 显示（见兼容约定条目）
            "layout": self.layout,
        }


def _extract_cached_tokens(usage) -> tuple[int, int]:
    """从 usage 提取缓存命中/写入 token 数（兼容 Chat / Messages / Responses）。

    统一口径与 server._extract_tokens 一致：
    - 优先 Chat 的 cached_tokens；
    - 其次 Anthropic Messages 的 cache_read_input_tokens；
    - 再退到 prompt_tokens_details / input_tokens_details 里的 cached_tokens。
    返回 (cached_tokens, cache_creation_tokens)。
    """
    if not isinstance(usage, dict):
        return 0, 0
    cached = int(usage.get("cached_tokens", 0) or 0)
    if not cached:
        cached = int(usage.get("cache_read_input_tokens", 0) or 0)
    if not cached:
        for key in ("prompt_tokens_details", "input_tokens_details"):
            details = usage.get(key)
            if isinstance(details, dict):
                cached = int(details.get("cached_tokens", 0) or 0)
                if cached:
                    break
    creation = int(usage.get("cache_creation_input_tokens", 0) or 0)
    return cached, creation


class _SSEStreamAccumulator:
    """SSE 流式累加器

    从上游 SSE 增量流中提取可见文本和工具调用。无论上游使用 Chat、
    Responses 还是 Messages 事件，均重建为内部统一的 Chat 响应，避免
    Agent API 向客户端泄露或混杂上游协议帧。
    """

    def __init__(self):
        self._line_buf = ""  # 行缓冲区，处理跨 chunk 边界的 SSE 行
        self._content_parts: list[str] = []  # 文本增量累积
        self._reasoning_parts: list[str] = []  # 推理内容增量累积 (delta.reasoning_content)
        self._pending_reasoning: list[str] = []  # 本段 feed 新到的推理增量，供 drain_reasoning_deltas 取走
        # 当前处于开启状态的段名（``reasoning`` / ``text`` / None），用于结算段边界：
        # 推理与正文互斥，切段时必须先关旧段再开新段，客户端才能拿到准确的段耗时。
        self._open_segment_name: str | None = None
        self._tool_calls: dict[int, dict] = {}  # index → 累积后的 tool_call
        self._usage: dict = {}
        self._model = ""

    def drain_reasoning_deltas(self) -> list[str]:
        """取出并清空累积的推理内容增量，供 reasoning_delta 事件实时下发。

        正文增量由 feed() 直接返回，而推理内容（思考过程）不混入正文，
        由调用方在每次 feed 后主动 drain，保证思考先于正文/工具事件流出。
        """
        deltas = self._pending_reasoning
        self._pending_reasoning = []
        return deltas

    def feed(self, text: str) -> list[tuple[str, str | None]]:
        """喂入一段 SSE 文本，返回本段产生的**有序**流事件。

        返回 ``(事件名, 文本增量)`` 序列，事件名取值 ``reasoning_start`` /
        ``reasoning_delta`` / ``reasoning_end`` / ``text_start`` / ``model_delta`` /
        ``text_end``；段边界事件的增量为 None。

        段边界由累加器自己结算（推理段与正文段互斥，切段时先关旧段再开新段），
        客户端只需原样下发。此前不发边界事件，客户端只能靠「下一个事件是正文还是
        思考」反推上一段何时结束 —— 思考段尤其缺结束时刻，只能拿后续事件的 ``ts``
        凑，段耗时因此带误差。
        """
        self._line_buf += text
        return self._extract_stream_events()

    def finish(self) -> list[tuple[str, str | None]]:
        """处理流结束时未以换行结尾的最后一个 SSE 数据行，并结算仍在开启的段。"""
        events: list[tuple[str, str | None]] = []
        if self._line_buf:
            self._line_buf += "\n"
            events += self._extract_stream_events()
        events += self._close_open_segment()
        return events

    def _open_segment(self, kind: str) -> list[tuple[str, str | None]]:
        """确保 ``kind`` 段已开启。

        ``kind`` 为 ``reasoning`` 或 ``text``。与当前开启的段不同则先结算旧段
        （``*_end``）再开新段（``*_start``），保证同一时刻最多一个段处于开启状态。
        """
        if kind == self._open_segment_name:
            return []
        events: list[tuple[str, str | None]] = []
        if self._open_segment_name is not None:
            events.append((f"{self._open_segment_name}_end", None))
        self._open_segment_name = kind
        events.append((f"{kind}_start", None))
        return events

    def _close_open_segment(self) -> list[tuple[str, str | None]]:
        """结算仍在开启的段：流结束时调用，保证每个 ``*_start`` 都有对应的 ``*_end``。"""
        if self._open_segment_name is None:
            return []
        kind = self._open_segment_name
        self._open_segment_name = None
        return [(f"{kind}_end", None)]

    def _extract_stream_events(self) -> list[tuple[str, str | None]]:
        """解析缓冲区中的完整 SSE 行，产出有序的流事件（含段边界）。

        每行先取推理增量、再取正文增量，与「先思考后正文」的输出顺序一致；
        哪一侧有内容就先开启（必要时结算）对应段，因此不依赖上游把两种增量
        放在不同帧里 —— 同帧同时出现时也能得到正确的段边界。
        """
        events: list[tuple[str, str | None]] = []
        while "\n" in self._line_buf:
            idx = self._line_buf.index("\n")
            line = self._line_buf[:idx].rstrip("\r")
            self._line_buf = self._line_buf[idx + 1 :]
            line = line.strip()
            if not line.startswith("data: "):
                continue
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                continue
            try:
                content = self._process_chunk(json.loads(data_str))
            except json.JSONDecodeError:
                continue
            for reasoning in self.drain_reasoning_deltas():
                events += self._open_segment("reasoning")
                events.append(("reasoning_delta", reasoning))
            if content:
                events += self._open_segment("text")
                events.append(("model_delta", content))
        return events

    def _update_usage(self, usage: dict) -> None:
        """兼容三种协议的字段名，且保留上游给出的 total_tokens。"""
        self._usage.update(usage)
        if "input_tokens" in usage and "prompt_tokens" not in usage:
            self._usage["prompt_tokens"] = usage["input_tokens"]
        if "output_tokens" in usage and "completion_tokens" not in usage:
            self._usage["completion_tokens"] = usage["output_tokens"]

    def _tool_call(self, index: int) -> dict:
        if index not in self._tool_calls:
            self._tool_calls[index] = {
                "id": "",
                "type": "function",
                "function": {"name": "", "arguments": ""},
            }
        return self._tool_calls[index]

    def _process_chunk(self, data: dict) -> str:
        """解析单个协议帧并返回其中的可见文本增量。"""
        if not self._model:
            self._model = str(data.get("model", "") or "")

        usage = data.get("usage")
        if isinstance(usage, dict):
            self._update_usage(usage)

        visible_parts: list[str] = []
        for choice in (data.get("choices") or []):
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta", {})
            if not isinstance(delta, dict):
                continue
            # 文本增量
            content = delta.get("content")
            if isinstance(content, str) and content:
                self._content_parts.append(content)
                visible_parts.append(content)
            # 推理内容增量（thinking/reasoning，如 deepseek-reasoner 的 reasoning_content）
            reasoning = delta.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                self._reasoning_parts.append(reasoning)
                self._pending_reasoning.append(reasoning)
            # 工具调用增量（OpenAI Chat 流式 tool_calls 以 delta 形式分片到达）
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    try:
                        idx = int(tc.get("index", 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    cur = self._tool_call(idx)
                    if "id" in tc and tc["id"]:
                        cur["id"] = str(tc["id"])
                    if "type" in tc:
                        cur["type"] = str(tc["type"])
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        if fn.get("name"):
                            cur["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            cur["function"]["arguments"] += str(fn["arguments"])

        event_type = str(data.get("type", "") or "")
        if event_type == "response.output_text.delta":
            content = data.get("delta")
            if isinstance(content, str) and content:
                self._content_parts.append(content)
                visible_parts.append(content)
        elif event_type == "response.output_item.added":
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                try:
                    index = int(data.get("output_index", len(self._tool_calls)) or 0)
                except (TypeError, ValueError):
                    index = len(self._tool_calls)
                cur = self._tool_call(index)
                cur["id"] = str(item.get("call_id", item.get("id", "")) or "")
                cur["function"]["name"] = str(item.get("name", "") or "")
                cur["function"]["arguments"] = str(item.get("arguments", "") or "")
        elif event_type == "response.function_call_arguments.delta":
            try:
                index = int(data.get("output_index", 0) or 0)
            except (TypeError, ValueError):
                index = 0
            cur = self._tool_call(index)
            if data.get("call_id"):
                cur["id"] = str(data["call_id"])
            content = data.get("delta")
            if isinstance(content, str):
                cur["function"]["arguments"] += content
        elif event_type == "content_block_start":
            block = data.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                try:
                    index = int(data.get("index", 0) or 0)
                except (TypeError, ValueError):
                    index = 0
                cur = self._tool_call(index)
                cur["id"] = str(block.get("id", "") or "")
                cur["function"]["name"] = str(block.get("name", "") or "")
                input_data = block.get("input")
                cur["function"]["arguments"] = (
                    json.dumps(input_data, ensure_ascii=False)
                    if input_data else ""
                )
        elif event_type == "content_block_delta":
            delta = data.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                content = delta.get("text")
                if isinstance(content, str) and content:
                    self._content_parts.append(content)
                    visible_parts.append(content)
            elif isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                try:
                    index = int(data.get("index", 0) or 0)
                except (TypeError, ValueError):
                    index = 0
                partial_json = delta.get("partial_json")
                if isinstance(partial_json, str):
                    self._tool_call(index)["function"]["arguments"] += partial_json
        elif event_type == "message_start":
            message = data.get("message")
            if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                self._update_usage(message["usage"])

        return "".join(visible_parts)

    @property
    def prompt_tokens(self) -> int:
        return int(self._usage.get("prompt_tokens", 0) or 0)

    @property
    def completion_tokens(self) -> int:
        return int(self._usage.get("completion_tokens", 0) or 0)

    @property
    def total_tokens(self) -> int:
        total = self._usage.get("total_tokens")
        if total is not None:
            return int(total or 0)
        return self.prompt_tokens + self.completion_tokens

    @property
    def cached_tokens(self) -> int:
        return _extract_cached_tokens(self._usage)[0]

    @property
    def cache_creation_tokens(self) -> int:
        return _extract_cached_tokens(self._usage)[1]

    @property
    def response_body(self) -> str:
        """重建非流式完整响应 JSON，供 _extract_tool_calls_from_response 等复用"""
        sorted_calls = [self._tool_calls[i] for i in sorted(self._tool_calls)]
        reasoning = "".join(self._reasoning_parts) or None
        return json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "".join(self._content_parts) or None,
                            "reasoning_content": reasoning,
                            "tool_calls": sorted_calls if sorted_calls else None,
                        }
                    }
                ],
                "usage": self._usage,
            },
            ensure_ascii=False,
        )


class AgentLoop:
    """Agent Loop 编排器

    职责：
    1. 接收 messages 和 tools 定义
    2. 循环：调用 LLM → 解析 tool_calls → 执行工具 → 回传结果
    3. 达到最大轮次或无 tool_calls 时返回最终结果

    每次 LLM 调用通过 proxy.forward_request 透传，
    自动复用 Key 选择、协议转换、重试等所有现有能力。
    """

    def __init__(
        self,
        http_client,
        plugin_manager=None,
        tool_registry: Optional[ToolRegistry] = None,
        audit_submitter: Optional[Callable[[dict], Awaitable[Any]]] = None,
    ):
        """初始化 AgentLoop

        Args:
            http_client: httpx.AsyncClient 实例
            plugin_manager: PluginManager 实例，传给 forward_request 用
            tool_registry: 工具注册中心，默认使用全局单例
            audit_submitter: 审计日志异步回调，接收 dict 参数写入 DB
        """
        self._http_client = http_client
        self._plugin_manager = plugin_manager
        self._tool_registry = tool_registry or ToolRegistry.instance()
        # 构造期先读一次给出默认值；每次请求开始时 _refresh_tunables() 会重读，
        # 界面上改这些旋钮下一次请求就生效，不必重启服务（改完不生效会让人以为
        # 配置没写对）。
        self._max_turns = self._effective_max_turns()
        self._refresh_tunables()
        self._audit_submitter = audit_submitter

    def _refresh_tunables(self) -> None:
        """每轮请求重新读取可调参数，避免整进程只认启动那一刻的配置。"""
        cfg = load_config()
        self._max_context_tokens = max(0, int(cfg.get("agent_max_context_tokens", 272000) or 272000))
        self._keep_recent_messages = max(2, int(cfg.get("agent_keep_recent_messages", 10) or 10))
        self._context_warning_ratio = max(
            0.0, min(1.0, float(cfg.get("agent_context_warning_ratio", 0.8) or 0.8))
        )
        # 自愈重试：工具调用失败后允许强制模型修正参数再试的最大轮次（0 关闭）
        self._tool_retry_max = max(0, int(cfg.get("agent_tool_retry_max_retries", 1) or 0))
        self._max_tool_calls = max(1, int(cfg.get("agent_max_tool_calls", 30) or 30))

    async def _try_audit(
        self,
        result: dict,
        model: str,
        request_body: dict,
        response_body: str,
        status_code: int,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        error: str = "",
        source: str = "chat",
        cached_tokens: int = 0,
        cache_creation_tokens: int = 0,
        client_request_body: dict | list | None | str = None,
    ) -> None:
        """如果注册了审计回调，则写入审计日志。

        来源标记通过 request_headers 的 x-akm-source 字段区分：
        chat（/v1/agent 直接调用）、task（定时任务触发）。

        cached_tokens / cache_creation_tokens 记录上游上下文缓存命中与写入的
        token 数（上游支持自动缓存时可能大于 0）。

        client_request_body 是客户端发来的原始请求体（与 request_body 加工后的
        上游请求体区分，对应 audit_logs.client_request_body 列）。未传时回退
        使用 request_body，保证直连路径与 agent 路径在该列上口径一致。
        """
        if self._audit_submitter is None:
            return
        try:
            from akm.config import load_config

            cfg = load_config()
            save_request_body = bool(cfg.get("log_request_body", False))
            save_response_body = bool(cfg.get("log_response_body", False))

            resp_for_log = ""
            if save_response_body:
                resp_for_log = response_body
                if len(resp_for_log) > 64000:
                    resp_for_log = resp_for_log[:32000] + f"\n...(截断，共 {len(resp_for_log)} 字符)" + resp_for_log[-32000:]
            req_body_for_log = ""
            client_req_for_log = ""
            if save_request_body:
                req_body_for_log = json.dumps(request_body, ensure_ascii=False)
                client_req_src = request_body if client_request_body is None else client_request_body
                if isinstance(client_req_src, str):
                    client_req_for_log = client_req_src
                else:
                    client_req_for_log = json.dumps(client_req_src, ensure_ascii=False, default=str)
            up_resp_for_log = ""
            if save_response_body:
                up_resp_for_log = str(result.get("upstream_response_body_for_log", "") or "") or resp_for_log
                if len(up_resp_for_log) > 64000:
                    up_resp_for_log = up_resp_for_log[:32000] + f"\n...(截断，共 {len(up_resp_for_log)} 字符)" + up_resp_for_log[-32000:]
            attempts_for_log = ""
            raw_attempts = result.get("attempts")
            if raw_attempts:
                try:
                    if isinstance(raw_attempts, str):
                        attempts_for_log = raw_attempts
                    else:
                        attempts_for_log = json.dumps(raw_attempts, ensure_ascii=False, default=str)[:120000]
                except Exception:
                    attempts_for_log = ""
            await self._audit_submitter({
                "provider": str(result.get("provider", "") or ""),
                "key_alias": str(result.get("key_alias", "") or ""),
                "model": model,
                "request_body": req_body_for_log,
                "response_body": resp_for_log,
                "status_code": status_code,
                "latency_ms": int(result.get("latency_ms", 0) or 0),
                "error": error,
                "request_headers": json.dumps({"user-agent": "agent/1.0", "x-akm-source": source}),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "cached_tokens": cached_tokens,
                "cache_creation_tokens": cache_creation_tokens,
                "client_request_headers": str(result.get("client_request_headers_for_log", "") or "") if save_request_body else "",
                "client_request_body": client_req_for_log,
                "upstream_request_headers": str(result.get("upstream_headers_for_log", "") or "") if save_request_body else "",
                "upstream_response_body": up_resp_for_log,
                "attempts": attempts_for_log,
            })
        except Exception:
            logger.warning("[AgentLoop] 审计日志写入失败", exc_info=True)

    async def _maybe_render_layout(self, content: str, api_path: str) -> dict | None:
        """按配置决定是否为本轮回答生成结构化布局（AG-UI）。

        生效条件：``agent_layout_model`` 非空（唯一开关）。留空就返回 None ——
        不注入工具、不发事件、不产生额外上游请求，前端按 markdown 显示。

        布局是**增强层**：这里吞掉一切异常只返回 None，绝不影响回答收尾与落库
        （原始 markdown 正文始终完整保留，见「兼容约定」条目）。
        """
        config = load_config()
        # 工具模式（akm_render）优先：模型已在生成过程中直接交出 blocks 并由前端原位渲染，
        # 再跑一次后置布局会重复出卡片，所以这里直接跳过（两种模式互斥）。
        if config.get("agent_render_enabled") is True:
            return None
        model = str(config.get("agent_layout_model") or "").strip()
        if not model:
            return None

        from akm.agent_runtime.layout_agent import render_layout

        def _int_cfg(key: str, default: int) -> int:
            """读整数配置：缺失用默认值，非法值回落默认值（0 视为合法）。"""
            raw = config.get(key)
            if raw is None:
                return default
            try:
                return int(raw)
            except (TypeError, ValueError):
                return default

        async def _audit_attempt(
            result: dict | None,
            body: dict,
            response_body: str,
            status_code: int,
            error: str,
        ) -> None:
            """把一次布局模型调用写入审计日志（source=layout）。

            布局是主 Agent 之后的一次独立上游请求，会真实消耗 token。不记录的话，
            审计日志与统计页都看不到这次消耗；记录后统计页「按来源」里单独成组
            （Layout），与主对话（Chat）区分开，便于看清「回答 + 布局」的真实成本。

            Args:
                result: ``forward_request`` 的返回 dict；超时 / 异常时为 None。
                body: 本次发给上游的请求体。
                response_body: 上游响应体（未开启 log_response_body 时不落库内容）。
                status_code: 上游 HTTP 状态码；未拿到响应时为 0。
                error: 超时 / 异常说明，正常为空串。
            """
            prompt_tokens = 0
            completion_tokens = 0
            cached_tokens = 0
            cache_creation_tokens = 0
            # 布局请求统一是非流式，usage 直接从响应体里取
            usage: Any = {}
            if response_body:
                try:
                    parsed = json.loads(response_body)
                except (json.JSONDecodeError, TypeError):
                    parsed = None
                if isinstance(parsed, dict):
                    usage = parsed.get("usage") or {}
            if isinstance(usage, dict) and usage:
                prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                cached_tokens, cache_creation_tokens = _extract_cached_tokens(usage)
            await self._try_audit(
                result or {},
                model,
                body,
                response_body,
                status_code,
                prompt_tokens,
                completion_tokens,
                prompt_tokens + completion_tokens,
                error=error,
                source="layout",
                cached_tokens=cached_tokens,
                cache_creation_tokens=cache_creation_tokens,
            )

        try:
            return await render_layout(
                content=content,
                model=model,
                http_client=self._http_client,
                api_path=api_path,
                plugin_manager=self._plugin_manager,
                timeout_sec=float(config.get("agent_layout_timeout_sec") or 8.0),
                # 注意不能写 `int(x or 1)`：0 是合法值（不重试），`or` 会把它换成 1
                # （项目里 agent_max_turns 踩过同一个坑），所以这里显式区分 None
                max_retries=_int_cfg("agent_layout_max_retries", 1),
                max_blocks=_int_cfg("agent_layout_max_blocks", 12),
                # 每次布局请求（含 400 后的重试）都回调一次，由调用方写入审计日志
                on_attempt=_audit_attempt,
            )
        except Exception as exc:  # 增强层兜底：任何异常都不允许打断回答
            logger.warning("[AgentLoop] 布局生成异常，已忽略: %s", exc)
            return None

    async def _summarize_history(
        self,
        messages: list[dict],
        model: str,
        api_path: str,
    ) -> str:
        """让 LLM 把一段历史消息压缩成一段简短摘要，供上下文压缩复用。

        复用 forward_request 的 Key 选择 / 协议转换 / 重试链路，用非流式调用，
        不注入任何工具，避免模型自主调用工具。摘要失败（HTTP 错误、空内容等）
        时返回空字符串，由调用方决定降级策略。

        Args:
            messages: 需要被压缩的历史消息（Chat 格式）
            model: 当前主循环使用的模型
            api_path: 上游协议格式（与主循环一致）

        Returns:
            压缩后的摘要文本；失败或为空时返回 ""
        """
        from akm.proxy import forward_request

        # 把历史序列化成易读的对话回放，交给模型总结。
        # 输入必须有上限：整段历史直接发上游，超长时必然 400，随后降级丢掉**全部**
        # 旧历史。这里从最新往前装箱，只摘要装得下的部分——宁可少摘要几条，也不要
        # 一次 400 把整段历史全丢掉。
        parts: list[str] = []
        used = 0
        for msg in reversed(messages):
            chunk = json.dumps(msg, ensure_ascii=False, default=str)
            if used + len(chunk) > _SUMMARY_INPUT_MAX_CHARS:
                break
            parts.append(chunk)
            used += len(chunk)
        if parts:
            parts.reverse()
            history = "[" + ",".join(parts) + "]"
            skipped = len(messages) - len(parts)
            if skipped:
                logger.info(
                    "[AgentLoop] 摘要输入超限，只摘要最近 %d 条（跳过更早 %d 条）",
                    len(parts),
                    skipped,
                )
        else:
            # 连最新一条都装不下：截断它的序列化文本，至少给出开头部分，
            # 比发一个空历史（模型只会回一句废话）更有用。
            history = json.dumps(messages[-1], ensure_ascii=False, default=str)[
                :_SUMMARY_INPUT_MAX_CHARS
            ]
            logger.info(
                "[AgentLoop] 单条消息即超过摘要输入上限，已截断后摘要（原始 %d 条历史）",
                len(messages),
            )
        prompt = (
            "下面是一段多轮对话历史，请用简洁的中文要点总结其中已发生的关键内容："
            "用户的核心诉求、已完成的工具调用及其结果、已经得出的结论。"
            "保留后续仍可能需要的细节（如文件路径、数值、已确认的事实）。"
            "直接输出总结，不要复述原文，不要添加额外说明。\n\n"
            f"对话历史：\n{history}"
        )
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是一个对话摘要助手。"},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
        }
        result = await forward_request(
            body,
            self._http_client,
            api_path=api_path,
            plugin_manager=self._plugin_manager,
        )
        status_code = int(result.get("status_code", 0) or 0)
        response_body = str(result.get("body", "") or "")
        failed = status_code < 200 or status_code >= 300
        # 摘要是一次独立的上游请求（真实消耗 token），必须进审计：不记录的话，
        # 上下文压缩的成本在统计页里完全不可见（source=summary 单独成组）。
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        cache_creation_tokens = 0
        usage: Any = {}
        try:
            parsed = json.loads(response_body)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            usage = parsed.get("usage") or {}
        if isinstance(usage, dict) and usage:
            prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(usage.get("completion_tokens", 0) or 0)
            cached_tokens, cache_creation_tokens = _extract_cached_tokens(usage)
        await self._try_audit(
            result,
            model,
            body,
            response_body,
            status_code,
            prompt_tokens,
            completion_tokens,
            prompt_tokens + completion_tokens,
            error=str(result.get("error", "") or "") if failed else "",
            source="summary",
            cached_tokens=cached_tokens,
            cache_creation_tokens=cache_creation_tokens,
        )
        if failed:
            logger.warning("[AgentLoop] 上下文摘要调用失败: HTTP %s", status_code)
            return ""
        summary = _extract_text_content(response_body).strip()
        if not summary:
            logger.warning("[AgentLoop] 上下文摘要调用返回空内容")
            return ""
        return summary

    async def _compact_context(
        self,
        working_messages: list[dict],
        model: str,
        api_path: str,
        force: bool = False,
    ) -> tuple[list[dict], int]:
        """估算上下文 token 数，超过阈值时压缩早期历史。

        保留最近的 agent_keep_recent_messages 条消息（工具消息与其配对的
        assistant tool_calls 整体保留），更早的历史用一次 LLM 摘要替换；
        摘要失败时降级为直接截断。未超阈值或配置为 0（禁用）时原样返回。

        Args:
            working_messages: 当前对话历史（Chat 格式）
            model: 当前主循环使用的模型
            api_path: 上游协议格式（与主循环一致）
            force: True 时跳过阈值判断，强制压缩（供 AI 主动压缩工具使用）

        Returns:
            (压缩后的 messages 列表, 被压缩移除的旧消息条数；未压缩时为 (原列表, 0))
        """
        if self._max_context_tokens <= 0:
            return working_messages, 0
        if not force and _estimate_messages_tokens(working_messages) <= self._max_context_tokens:
            return working_messages, 0

        keep_recent = self._keep_recent_messages

        # 定位保留边界：从尾部向前取 keep_recent 条，但工具消息必须与其
        # 配对的 assistant tool_calls 消息一起保留，避免产生游离 tool 消息。
        split = len(working_messages)
        keep_count = 0
        i = len(working_messages) - 1
        while i >= 0 and keep_count < keep_recent:
            msg = working_messages[i]
            # 遇到 tool 消息时向前找到配对的 assistant（带 tool_calls），整组保留
            if msg.get("role") == "tool":
                j = i
                while j >= 0 and working_messages[j].get("role") != "assistant":
                    j -= 1
                # 保护：若找不到配对 assistant，则最多保留到该 tool 为止
                if j >= 0 and working_messages[j].get("tool_calls"):
                    keep_count += i - j + 1
                    i = j - 1
                    continue
            keep_count += 1
            i -= 1
        split = i + 1

        # 至少保留首条 system（instructions 所在），且必须真的压缩掉一些内容
        if split <= 1 or split >= len(working_messages):
            return working_messages, 0

        old_head = working_messages[:split]
        kept_tail = working_messages[split:]
        summary = ""
        summary_msg: list[dict] = []
        if old_head:
            summary = await self._summarize_history(old_head, model, api_path)
        if summary:
            # 摘要成功：用一条 system 摘要消息替换旧历史（放在保留区之前）
            summary_msg = [{"role": "system", "content": f"以下是对较早对话历史的摘要：\n{summary}"}]
        else:
            # 摘要失败：降级为直接丢弃旧历史，只保留最近的 keep_recent 条
            logger.warning("[AgentLoop] 上下文摘要失败，降级为截断旧历史（丢弃 %d 条）", len(old_head))
        new_messages = summary_msg + kept_tail
        return new_messages, len(old_head)

    async def compact_messages(
        self,
        messages: list[dict],
        *,
        model: str = "",
        api_path: str = "chat/completions",
    ) -> dict:
        """手动压缩一段对话历史，供 HTTP 接口 /v1/agent/compact 调用。

        与自动压缩（run 循环内的阈值触发）不同，这里强制压缩：保留最近的
        agent_keep_recent_messages 条消息，更早的历史交给 LLM 生成摘要替换。
        这是对外公开的只读改造，不修改任何已保存的会话文件（是否回写由
        调用方决定，前端拿到结果后自行替换会话内的历史消息）。

        Args:
            messages: 需要被压缩的对话历史（Chat 格式）
            model: 用于生成摘要的模型；为空时由 forward_request 自动选 Key
            api_path: 上游协议格式（与主循环一致）

        Returns:
            字典：
            - ok: 是否处理成功
            - messages: 压缩后的消息列表（不可压缩时与入参相同）
            - summary: 摘要消息的内容（含 system system 前缀）或 ""
            - removed_count: 被移除的旧消息条数（0 表示未压缩）
            - before_count / after_count: 压缩前后消息条数
            - estimated_tokens: 压缩后上下文的 token 估算值
        """
        if not isinstance(messages, list) or not messages:
            return {"ok": False, "detail": "messages 不能为空"}

        try:
            new_messages, removed = await self._compact_context(
                messages, model, api_path, force=True
            )
        except Exception as exc:
            logger.warning("[AgentLoop] 手动压缩上下文失败", exc_info=True)
            return {"ok": False, "detail": f"压缩上下文失败: {exc}"}

        summary = ""
        if new_messages and new_messages[0].get("role") == "system":
            head_content = str(new_messages[0].get("content", "") or "")
            prefix = "以下是对较早对话历史的摘要："
            if head_content.startswith(prefix):
                summary = head_content[len(prefix):].strip()

        return {
            "ok": True,
            "messages": new_messages,
            "summary": summary,
            "removed_count": removed,
            "before_count": len(messages),
            "after_count": len(new_messages),
            "estimated_tokens": _estimate_messages_tokens(new_messages),
        }

    async def _execute_context_tool(
        self,
        tc_name: str,
        tc_args: dict,
        working_messages: list[dict],
        model: str,
        api_path: str,
        compacted_count: int,
    ) -> tuple[Optional[str], list[dict], int]:
        """处理上下文管理框架工具（akm_context_status / akm_compact_context）。

        这两个工具不注册到 ToolRegistry，由 AgentLoop 在工具执行处内联拦截：
        - akm_context_status：返回当前上下文 token 估算、上限与剩余空间
        - akm_compact_context：强制压缩早期历史，返回压缩结果

        Args:
            tc_name: 工具名
            tc_args: 工具参数（框架工具无参数，保留字段兼容）
            working_messages: 当前对话历史（Chat 格式）
            model: 当前主循环使用的模型
            api_path: 上游协议格式（与主循环一致）
            compacted_count: 本轮已累计的压缩次数

        Returns:
            (工具结果字符串 或 None, 可能被压缩替换后的 messages, 更新后的压缩次数)；
            非框架工具返回 (None, working_messages, compacted_count)，由调用方走 ToolRegistry。
        """
        if tc_name == "akm_context_status":
            estimated = _estimate_messages_tokens(working_messages)
            result = json.dumps({
                "estimated_tokens": estimated,
                "max_tokens": self._max_context_tokens,
                "remaining_tokens": max(0, self._max_context_tokens - estimated),
                "message_count": len(working_messages),
            }, ensure_ascii=False)
            return result, working_messages, compacted_count

        if tc_name == "akm_compact_context":
            new_messages, removed = await self._compact_context(
                working_messages, model, api_path, force=True
            )
            if removed:
                compacted_count += 1
                logger.info(
                    "[AgentLoop] AI 主动压缩上下文（移除 %d 条旧消息）", removed
                )
            result = json.dumps({
                "compacted": bool(removed),
                "removed_messages": removed,
                "estimated_tokens": _estimate_messages_tokens(new_messages),
            }, ensure_ascii=False)
            return result, new_messages, compacted_count

        return None, working_messages, compacted_count

    def _effective_max_turns(self) -> int:
        """本次请求生效的 Agent Loop 轮次上限。

        实时读配置（而非只用构造期缓存），使界面/`config.json` 改动立即生效；
        夹到 [1, 2000] 与 config.py 的归一化保持一致，非法值回退默认 200。
        """
        raw = load_config().get("agent_max_turns")
        # 注意不能用 `raw or 200`：0 是合法输入（应夹到下限 1），
        # 而 `or` 会把它当成缺省值替换掉。只有 None 才算缺省。
        if raw is None:
            raw = 200
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 200
        return max(1, min(2000, value))

    def _plan_tools(
        self,
        tools: list[dict] | None,
        tool_options: dict | None,
        client_tools: list[dict] | None = None,
    ) -> tuple[list[dict], set[str], set[str], set[str], frozenset[str] | None]:
        """规划本次请求实际下发给模型的工具，并区分服务端/客户端工具。

        工具注入策略：调用方显式传 ``tools`` 时只注入调用方声明的工具（未声明的
        内置工具不注入，LLM 不会自主调用）；显式传空数组 ``[]`` 表示不注入任何工具；
        未传 ``tools``（None）时注入除 ``_DEFAULT_EXCLUDED_TOOLS``（联网搜索、图片
        生成/编辑）外的全部内置工具。Chat 可传 ``tool_options``（search/image）切换
        搜索和图片生成/编辑；读图与普通工具始终以服务端当前注册状态为准，前端无需
        维护工具 schema。上下文管理框架工具始终注入，除非显式传空数组 ``[]``。

        客户端工具由客户端本地执行，不进服务端 ToolRegistry：服务端只负责把它下发给
        模型，并在模型调用时把调用交回客户端（见 ``client_tool_call`` 事件）。两种声明
        方式等价：

        - 请求顶层 ``client_tools``：推荐用法。与 ``tools`` 相互独立，因此客户端只声明
          自己要执行的工具即可，不会因为传了 ``tools`` 而丢掉服务端的默认注入策略。
        - ``tools`` 里带 ``"x-akm-client-tool": true`` 的声明：适合客户端本来就要自己
          列全部工具的场景。

        **同名规则：服务端已注册的工具优先**——名字命中 ToolRegistry 的声明一律按
        服务端工具处理，客户端标记被忽略并记警告，避免客户端静默替换服务端实现，
        保证审计日志里的工具名始终代表真实执行方。客户端工具名一律进授权名单，
        否则模型伪造一个未声明的名字即可触发客户端执行。

        Args:
            tools: 客户端声明的工具列表（OpenAI function calling 格式），None 表示未声明。
            tool_options: Chat 轻量工具开关（search/image），仅在未传 tools 时生效。
            client_tools: 客户端要本地执行的工具声明，与 tools 独立、按同一规则合并。

        Returns:
            ``(deduped_tools, allowed_tool_names, client_tool_names,
            unregistered_tool_names, folded_tool_names)``：去重后的工具定义、本次请求的
            执行授权名单、由客户端执行的工具名集合、未注册且未打客户端标记的工具名集合
            （用于在模型试图调用时给出可操作的报错）、被工具网关折叠掉的工具名集合
            （``None`` 表示本次未折叠）。

        工具网关（按需加载）：默认注入与 ``tool_options`` 两条自动注入路径下，若可下发的
        服务端工具数超过 ``agent_tool_gateway_threshold``，长尾工具会被折叠，只下发常用
        工具 + ``akm_list_tools`` / ``akm_call_tool``（见 ``_fold_tools_with_gateway``）。
        显式传 ``tools`` 的白名单路径不折叠——调用方已经明确列出了自己要的工具。
        """
        registered_tools = self._tool_registry.list_tools()
        registered_names = {
            (tool.get("function", {}) or {}).get("name", "") for tool in registered_tools
        }
        # 两个网关工具不参与「普通工具」注入：未折叠时它们不该白占声明，折叠时由
        # _fold_tools_with_gateway 按需追加（白名单路径仍允许客户端显式声明它们）。
        injectable_tools = [
            tool
            for tool in registered_tools
            if (tool.get("function", {}) or {}).get("name", "") not in _TOOL_GATEWAY_NAMES
        ]
        # 被折叠的工具名集合；None 表示本次没有折叠（网关执行上下文与授权提示据此区分）。
        gateway_tool_names: frozenset[str] | None = None
        client_tool_names: set[str] = set()
        # 未注册又没打客户端标记的声明：名字不可执行（既不进授权名单，也不会被
        # 误当作客户端工具），只用于识别模型是否试图调用它，从而给出可操作的报错。
        unregistered_tool_names: set[str] = set()
        if tools is not None:
            all_tools = []
            for declared in tools:
                if not isinstance(declared, dict):
                    continue
                name = (declared.get("function", {}) or {}).get("name", "")
                registered = self._tool_registry.get_definition(name)
                if registered is not None:
                    # 内置/插件已注册工具必须使用服务端 schema，不能由客户端伪造
                    # 同名参数描述误导模型，再由本地 handler 按另一份契约执行。
                    if declared.get(_CLIENT_TOOL_FLAG):
                        logger.warning(
                            "[AgentLoop] 客户端工具声明 %s 与服务端已注册工具同名，"
                            "按服务端工具执行（客户端标记被忽略）",
                            name,
                        )
                    all_tools.append(registered.to_openai())
                    continue
                if name and declared.get(_CLIENT_TOOL_FLAG):
                    # 客户端工具：服务端不注册 handler，但名字进授权名单，否则
                    # 模型伪造一个未声明的名字即可触发客户端执行。
                    client_tool_names.add(name)
                    all_tools.append(_strip_client_tool_flag(declared))
                else:
                    # 保持原有的只读安全默认：仅凭客户端声明不能凭空授权一个服务端
                    # 执行的名字。合法用途应打客户端标记，或由服务端注册。
                    if name:
                        unregistered_tool_names.add(name)
                    all_tools.append(declared)
            if all_tools:
                all_tools.extend(_AGENT_CONTEXT_TOOLS)
        elif isinstance(tool_options, dict):
            search_enabled = bool(tool_options.get("search", False))
            image_enabled = bool(tool_options.get("image", False))
            all_tools = []
            for tool in injectable_tools:
                name = (tool.get("function", {}) or {}).get("name", "")
                if name in _CHAT_OPTIONAL_TOOLS:
                    if name == "tavily_search" and not search_enabled:
                        continue
                    if name != "tavily_search" and not image_enabled:
                        continue
                all_tools.append(tool)
            all_tools, gateway_tool_names = self._fold_tools_with_gateway(
                all_tools, registered_tools
            )
            all_tools.extend(_AGENT_CONTEXT_TOOLS)
        else:
            all_tools = [
                t
                for t in injectable_tools
                if (t.get("function", {}) or {}).get("name", "")
                not in _DEFAULT_EXCLUDED_TOOLS
            ]
            all_tools, gateway_tool_names = self._fold_tools_with_gateway(
                all_tools, registered_tools
            )
            all_tools.extend(_AGENT_CONTEXT_TOOLS)

        # 顶层 client_tools：与 tools 相互独立的客户端工具声明，在上述任一注入策略
        # 之下都追加，保证「只声明自己的客户端工具」不会顺带改变服务端工具注入行为。
        for declared in client_tools or []:
            if not isinstance(declared, dict):
                continue
            name = (declared.get("function", {}) or {}).get("name", "")
            if not name:
                continue
            if self._tool_registry.get_definition(name) is not None:
                logger.warning(
                    "[AgentLoop] 客户端工具 %s 与服务端已注册工具同名，"
                    "按服务端工具执行（客户端声明被忽略）",
                    name,
                )
                continue
            client_tool_names.add(name)
            all_tools.append(_strip_client_tool_flag(declared))

        # 按 function name 去重；已注册的同名工具在构建 all_tools 时已被服务端
        # schema 替换，客户端只能声明授权，不能覆盖服务端参数契约。
        seen_names: set[str] = set()
        deduped_tools: list[dict] = []
        for t in all_tools:
            name = (t.get("function", {}) or {}).get("name", "")
            if name and name not in seen_names:
                seen_names.add(name)
                deduped_tools.append(t)
        # 工具定义同时也是本次请求的执行授权名单。不能只控制发给模型的
        # tools 字段，否则模型仍可伪造一个未声明的 tool_call 触发客户端执行。
        # 未注册且未打客户端标记的声明不进名单：只传 schema 拿不到执行权，
        # 维持「服务端只读安全默认」，避免客户端凭空授权一个不存在的服务端工具。
        # 框架工具（akm_ask_user / akm_context_status / akm_compact_context）不注册在
        # ToolRegistry，由 AgentLoop 内联处理，必须与已注册工具、客户端工具并列可执行。
        framework_names = {
            (tool.get("function", {}) or {}).get("name", "") for tool in _AGENT_CONTEXT_TOOLS
        }
        executable_names = set(registered_names) | client_tool_names | framework_names
        return (
            deduped_tools,
            seen_names & executable_names,
            client_tool_names,
            unregistered_tool_names,
            gateway_tool_names,
        )

    def _fold_tools_with_gateway(
        self,
        base_tools: list[dict],
        registered_tools: list[dict],
    ) -> tuple[list[dict], frozenset[str] | None]:
        """把长尾工具折叠成两个网关工具（按需加载）。

        折叠口径：
        - 只作用于「服务端自动注入」的两条路径（默认注入 / tool_options），白名单
          （调用方显式传 ``tools``）保持原样——调用方已经明确列出了自己要什么；
        - ``_GATEWAY_PINNED_TOOLS`` 里的常用工具始终直接下发，避免每个基础操作
          都要多花 ``akm_list_tools`` + ``akm_call_tool`` 两轮；
        - 可下发工具数未超过 ``agent_tool_gateway_threshold`` 时不折叠（工具本来就少，
          折叠只会增加一轮交互）。

        Args:
            base_tools: 本次准备直接下发的注册工具（已按 tool_options 过滤）。
            registered_tools: 注册表全量工具定义，用于取两个网关工具的 schema。

        Returns:
            ``(tools, folded_names)``：折叠后的工具定义，以及被折叠的工具名集合；
            ``None`` 表示本次未折叠（开关关闭、未超阈值、网关未注册或没有可折叠项）。
        """
        try:
            cfg = load_config()
        except Exception:  # noqa: BLE001 - 配置读取异常绝不能影响请求本身
            return base_tools, None
        # 默认开启：只有显式设 false 才回到全量下发。
        if cfg.get("agent_tool_gateway_enabled") is False:
            return base_tools, None
        try:
            threshold = int(cfg.get("agent_tool_gateway_threshold", 10) or 10)
        except (TypeError, ValueError):
            threshold = 10
        if len(base_tools) <= max(1, threshold):
            return base_tools, None

        gateway_defs: dict[str, dict] = {}
        for tool in registered_tools:
            name = (tool.get("function", {}) or {}).get("name", "")
            if name in _TOOL_GATEWAY_NAMES:
                gateway_defs[name] = tool
        # 网关工具没注册（例如自定义 registry）时不折叠：宁可全量下发，也不能让模型
        # 看到 akm_call_tool 却执行不了任何被折叠的工具。
        if len(gateway_defs) != len(_TOOL_GATEWAY_NAMES):
            return base_tools, None

        kept: list[dict] = []
        folded_names: set[str] = set()
        for tool in base_tools:
            name = (tool.get("function", {}) or {}).get("name", "")
            if name in _GATEWAY_PINNED_TOOLS:
                kept.append(tool)
            elif name:
                folded_names.add(name)
        # 没有可折叠的长尾工具：保持原样，避免白加两个声明。
        if not folded_names:
            return base_tools, None
        # 顺序固定（list 在前、call 在后），让每轮 tools 前缀稳定，便于上游 prompt 缓存命中。
        kept.append(gateway_defs[_TOOL_GATEWAY_LIST_NAME])
        kept.append(gateway_defs[_TOOL_GATEWAY_CALL_NAME])
        logger.info(
            "[AgentLoop] 工具按需加载：%d 个直连 + %d 个折叠（%s）",
            len(kept) - len(_TOOL_GATEWAY_NAMES),
            len(folded_names),
            ", ".join(sorted(folded_names)),
        )
        return kept, frozenset(folded_names)
    async def _execute_registered_tool(
        self,
        tc_name: str,
        tc_args: dict,
        workspace_root: str,
        *,
        model: str = "",
        key_alias: str = "",
        provider: str = "",
        source: str = "chat",
        gateway_tools: frozenset[str] | None = None,
    ) -> str:
        """执行注册在 ToolRegistry 中的普通工具，期间注入请求级上下文。

        注入三样东西，都在 ``finally`` 里恢复，避免泄漏到并发请求：

        - **工作区覆盖**：文件/写/shell 等工具通过 ``tools._workspace_root()`` 读取，
          使 /v1/agent 请求可以按请求指定工作区（如 CLI 指向当前目录）；
        - **审计上下文**：``model`` / ``provider`` / ``key_alias`` / ``source``，供工具内部的审计
          （如 ``akm_render`` 记 ``source=chat-tool``）填**真实的模型、供应商与实际用的 Key**，
          而不是把工具名或应用名写进 model / provider 列；
        - **工具网关上下文**：本次请求被折叠的工具名集合 + 执行用的注册表，供
          ``akm_call_tool`` 校验「只能调用被折叠的工具」并按同一份注册表执行。

        延迟导入 tools 避免循环依赖（tools 顶层导入本模块的 ToolDef）。
        """
        from akm.agent_runtime.tools import (
            reset_request_audit_context,
            reset_request_gateway_context,
            reset_request_workspace_root,
            set_request_audit_context,
            set_request_gateway_context,
            set_request_workspace_root,
        )

        ws_token = set_request_workspace_root(workspace_root)
        audit_token = set_request_audit_context(
            model=model, key_alias=key_alias, provider=provider, source=source
        )
        # 工具网关上下文：只在本次请求确实折叠了工具时写入。``None`` 表示没有折叠，
        # akm_call_tool 会拒绝执行内层工具，避免它变成绕过 tools 声明的后门。
        gateway_token = (
            set_request_gateway_context(tool_names=gateway_tools, registry=self._tool_registry)
            if gateway_tools
            else None
        )
        timeout = _tool_exec_timeout_sec()
        try:
            if timeout > 0:
                try:
                    return await asyncio.wait_for(
                        self._tool_registry.execute(tc_name, tc_args), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    # 工具里可能挂着 MCP 子进程或网络请求，不设上限时用户点「停止」
                    # 也停不下来；超时转成可读错误，交给自愈重试去纠正。
                    return json.dumps(
                        {"error": f"工具 {tc_name} 执行超时（{timeout} 秒），已放弃本次调用"},
                        ensure_ascii=False,
                    )
            return await self._tool_registry.execute(tc_name, tc_args)
        finally:
            if gateway_token is not None:
                reset_request_gateway_context(gateway_token)
            reset_request_audit_context(audit_token)
            reset_request_workspace_root(ws_token)

    @staticmethod
    def _tool_error_text(result_text: str) -> str:
        """判断工具结果是否为失败：结果是含非空 error 字段的 JSON 时返回错误文本，否则返回空串。

        工具内部统一用 {"error": "..."} 表示失败（路径越界、开关未启用、命令失败等），
        自愈重试据此识别失败，并把它作为修正提示反馈给模型。
        """
        try:
            data = json.loads(result_text)
        except (TypeError, json.JSONDecodeError):
            return ""
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])
        return ""

    async def run(
        self,
        messages: list[dict],
        *,
        model: str = "",
        tools: list[dict] | None = None,
        tool_options: dict | None = None,
        client_tools: list[dict] | None = None,
        instructions: str = "",
        max_turns: int = 0,
        api_path: str = "chat/completions",
        workspace_root: str = "",
        source: str = "chat",
    ) -> AgentResult:
        """运行 Agent Loop

        Args:
            messages: 对话历史（Chat 格式的 messages 数组）
            model: 指定模型，为空时使用第一个可用 Key 的模型自动选择
            tools: 额外的工具定义列表（OpenAI function calling 格式），
                   与 ToolRegistry 中已注册的工具合并
            instructions: 系统级指令，注入到 messages 首条 system 消息
            max_turns: 最大迭代轮次，传入 0 使用默认值 MAX_AGENT_TURNS
            api_path: LLM 调用协议格式（chat/completions / responses / messages）
            workspace_root: 本次请求的工作区沙箱根目录（覆盖全局配置），
                            空字符串时使用 config.json 的 agent_workspace_root

        Returns:
            AgentResult 包含 ok、final_message、完整 messages 历史等
        """
        from akm.proxy import forward_request

        # 每轮开头重读可调参数：改配置/界面上的阈值不用重启进程
        self._refresh_tunables()
        _max_turns = max_turns if max_turns > 0 else self._effective_max_turns()

        # 准备 messages，如有 instructions 则注入为 system 消息
        # 工具模式开启时补上渲染指引：不写这段模型不会主动调 akm_render
        instructions = (instructions or "") + _render_guide()
        # 逐条拷贝字典：外层 list() 只是浅拷贝，而 _inject_skills_index 与
        # _inject_tool_gateway_guide 都改 first["content"]，共享同一 dict 会把
        # 索引写回调用方的 messages——复用消息列表的调用方会逐轮累积、system 越滚越长。
        working_messages: list[dict] = [dict(m) for m in (messages or [])]
        if instructions and working_messages:
            if working_messages[0].get("role") == "system":
                working_messages[0]["content"] = (
                    str(working_messages[0].get("content", "")) + "\n\n" + instructions
                )
            else:
                working_messages.insert(0, {"role": "system", "content": instructions})

        # 工具注入策略：调用方显式传 tools 时只注入调用方声明的工具
        # （未声明的内置工具如 tavily_search / akm_search_kb 不注入，LLM 不会自主调用）；
        # 显式传空数组 [] 表示不注入任何工具；未传 tools（None）时注入除
        # _DEFAULT_EXCLUDED_TOOLS（联网搜索、图片生成/编辑）外的全部内置工具。
        # Chat 可传 tool_options（search/image）切换搜索和图片生成/编辑；读图与
        # 普通工具始终以服务端当前注册状态为准，前端无需维护工具 schema。
        # 上下文管理框架工具（akm_context_status / akm_compact_context）始终注入，
        # 除非显式传空数组 []；非空白名单时也追加，保证 AI 主动压缩能力可用。
        (
            deduped_tools,
            allowed_tool_names,
            client_tool_names,
            unregistered_tool_names,
            folded_tool_names,
        ) = self._plan_tools(tools, tool_options, client_tools)

        # 折叠生效时补一段「按需加载」指引：不写这段，模型看到工具清单里没有某个
        # 能力会直接回答「做不到」，而不是先去 akm_list_tools 查一次。
        if folded_tool_names:
            _inject_tool_gateway_guide(working_messages)
        _inject_skills_index(working_messages)

        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        compacted_count = 0
        # 自愈重试计数：记录本次请求已注入的修正提示次数，必须为局部变量
        # （AgentLoop 是共享单例，不能把状态放到实例属性上，避免跨请求串扰）
        retry_error_count = 0
        tool_call_count = 0

        for turn in range(1, _max_turns + 1):
            # 上下文自动压缩：估算 token 超限时把早期历史压缩为摘要，控制上下文增长
            compacted_messages, removed = await self._compact_context(
                working_messages, model, api_path
            )
            if removed:
                working_messages = compacted_messages
                compacted_count += 1
                logger.info(
                    "[AgentLoop] 上下文已自动压缩（turn=%d，移除 %d 条旧消息）",
                    turn,
                    removed,
                )

            body: dict[str, Any] = {
                "model": model,
                "messages": working_messages,
                "stream": False,
            }
            if deduped_tools:
                body["tools"] = deduped_tools

            # 通过 forward_request 发送请求，复用选 Key、协议转换、重试
            result = await forward_request(
                body,
                self._http_client,
                api_path=api_path,
                plugin_manager=self._plugin_manager,
            )

            if result.get("stream"):
                logger.warning("[AgentLoop] 内部调用意外返回了流式响应，跳过")
                return AgentResult(
                    ok=False,
                    messages=working_messages,
                    turns=turn,
                    error="内部调用返回了流式响应，Agent Loop 不支持内部流式",
                    usage=total_usage,
                    compacted=compacted_count,
                )

            status_code = int(result.get("status_code", 0) or 0)
            response_body = str(result.get("body", "") or "")

            if status_code < 200 or status_code >= 300:
                error_msg = str(result.get("error", f"上游返回 HTTP {status_code}") or "")
                logger.warning("[AgentLoop] LLM 调用失败 (turn=%d): %s", turn, error_msg)
                await self._try_audit(
                    result, model, body, response_body, status_code,
                    0, 0, 0, error=error_msg, source=source,
                )
                return AgentResult(
                    ok=False,
                    messages=working_messages,
                    turns=turn,
                    error=error_msg,
                    usage=total_usage,
                    compacted=compacted_count,
                )

            # 累加 token 用量
            prompt_tokens = 0
            completion_tokens = 0
            cached_tokens = 0
            cache_creation_tokens = 0
            try:
                resp_data = json.loads(response_body)
                usage = resp_data.get("usage", {})
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                    completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                    total_usage["prompt_tokens"] += prompt_tokens
                    total_usage["completion_tokens"] += completion_tokens
                    total_usage["total_tokens"] += int(usage.get("total_tokens", 0) or 0)
                    cached_tokens, cache_creation_tokens = _extract_cached_tokens(usage)
            except json.JSONDecodeError:
                pass

            # 写入审计日志，来源标记为 chat（/v1/agent）或 task（定时任务）
            await self._try_audit(
                result, model, body, response_body, status_code,
                prompt_tokens, completion_tokens, prompt_tokens + completion_tokens,
                source=source,
                cached_tokens=cached_tokens,
                cache_creation_tokens=cache_creation_tokens,
            )

            # 提取 tool_calls
            tool_calls = _extract_tool_calls_from_response(response_body)

            if not tool_calls:
                # 没有工具调用 → Agent 完成
                text_content = _extract_text_content(response_body)
                final_message = {
                    "role": "assistant",
                    "content": text_content or "",
                }
                reasoning_content = _extract_reasoning_content(response_body)
                if reasoning_content:
                    final_message["reasoning_content"] = reasoning_content
                working_messages.append(final_message)
                # 结构化布局（AG-UI）：仅当配置了布局模型；失败静默跳过（增强层）
                layout = await self._maybe_render_layout(text_content or "", api_path)
                logger.info(
                    "[AgentLoop] 完成，共 %d 轮，tokens=%d",
                    turn,
                    total_usage["total_tokens"],
                )
                return AgentResult(
                    ok=True,
                    final_message=final_message,
                    messages=working_messages,
                    turns=turn,
                    usage=total_usage,
                    compacted=compacted_count,
                    layout=layout,
                )

            # 有工具调用 → 构建 assistant 消息并执行工具
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [],
            }
            # thinking 模式（DeepSeek V4 / Kimi K2 等）要求：带 tool_calls 的 assistant
            # 消息必须在下一次请求里把本轮 reasoning_content 原样回传，否则上游直接
            # 返回 400「The `reasoning_content` in the thinking mode must be passed
            # back to the API」，工具轮之后的第二次调用必失败。本轮推理内容就在刚
            # 收到的响应里；为空时不写该字段，避免给非 thinking 上游塞未知字段。
            reasoning_content = _extract_reasoning_content(response_body)
            if reasoning_content:
                assistant_msg["reasoning_content"] = reasoning_content
            tool_results: list[dict] = []
            # 本轮工具失败信息（首个错误文本），用于自愈重试判断
            tool_error_text = ""
            # akm_ask_user 触发时记录需要向用户澄清的内容（question/options/multiple），
            # 非 None 表示中断编排
            ask_user_data: dict | None = None
            # 客户端工具被调用时记录本次等待的调用（tool_call_id/name/arguments），
            # 非 None 表示中断编排、把调用交回客户端执行
            client_tool_data: dict | None = None
            # 工具调用次数触顶：本轮立即收尾，不再继续请求上游
            over_limit = False
            for tc in tool_calls:
                tc_id = tc["id"]
                tc_name = tc["name"]
                args_error = ""
                try:
                    tc_args = (
                        json.loads(tc["arguments"])
                        if isinstance(tc["arguments"], str)
                        else tc["arguments"]
                    )
                except (json.JSONDecodeError, TypeError) as exc:
                    # 解析失败不能退化成 {} 去执行：那会让 write/edit 用空路径等
                    # 默认参数空跑，产出难以定位的副作用。直接回错误让模型重发。
                    tc_args = {}
                    args_error = f"工具参数不是合法 JSON：{exc}"

                assistant_msg["tool_calls"].append({
                    "id": tc_id,
                    "type": "function",
                    "function": {
                        "name": tc_name,
                        "arguments": json.dumps(tc_args, ensure_ascii=False),
                    },
                })

                if args_error:
                    tool_result = json.dumps({"error": args_error}, ensure_ascii=False)
                elif tool_call_count >= self._max_tool_calls:
                    # 超限时立即停止本轮，不再继续打上游直到 max_turns
                    tool_result = json.dumps(
                        {"error": f"工具调用次数超过本次请求上限 ({self._max_tool_calls})，已终止本轮"},
                        ensure_ascii=False,
                    )
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": tool_result,
                    })
                    tool_error_text = tool_error_text or self._tool_error_text(tool_result)
                    over_limit = True
                    break
                elif tc_name not in allowed_tool_names:
                    tool_call_count += 1
                    if folded_tool_names and tc_name in folded_tool_names:
                        # 工具确实存在，只是被按需加载折叠：直接告诉模型怎么调，
                        # 比「未获授权」更容易被纠正（少一次自愈重试）。
                        tool_result = json.dumps(
                            {
                                "error": (
                                    f"工具已折叠，未直接下发: {tc_name}；请改用 "
                                    f"{_TOOL_GATEWAY_CALL_NAME}，"
                                    f'传 name="{tc_name}" 与对应的 arguments'
                                )
                            },
                            ensure_ascii=False,
                        )
                    else:
                        tool_result = json.dumps(
                            {"error": f"工具未获本次请求授权: {tc_name}"},
                            ensure_ascii=False,
                        )
                elif tc_name in unregistered_tool_names:
                    # 声明了但既没注册也没打客户端标记：给出可操作的报错，而不是
                    # 让它掉进 ToolRegistry 的「未找到工具」这种无法定位原因的提示。
                    tool_call_count += 1
                    tool_result = json.dumps(
                        {
                            "error": (
                                f"工具未获本次请求授权: {tc_name}"
                                "（该工具既未在服务端注册，也未声明为客户端工具；"
                                "如需由客户端本地执行，请在工具声明上加 "
                                '"x-akm-client-tool": true）'
                            )
                        },
                        ensure_ascii=False,
                    )
                elif tc_name in client_tool_names:
                    # 客户端工具：服务端不执行，把调用交回客户端本地执行。与
                    # akm_ask_user 一样中断本轮编排，避免模型在同一轮里连续
                    # 依赖一个还没有结果的调用。
                    tool_call_count += 1
                    client_tool_data = {
                        "tool_call_id": tc_id,
                        "name": tc_name,
                        "arguments": tc_args,
                    }
                    tool_result = json.dumps({
                        "status": "awaiting_client",
                        "name": tc_name,
                    }, ensure_ascii=False)
                elif tc_name == _AGENT_ASK_USER_TOOL:
                    # akm_ask_user：AI 需要向用户澄清提问。中断本轮编排，把问题
                    # 及候选选项原样记入工具结果，返回给客户端等待用户回答后继续。
                    tool_call_count += 1
                    ask_question = str((tc_args or {}).get("question", "") or "").strip()
                    ask_options = (tc_args or {}).get("options") or []
                    ask_multiple = bool((tc_args or {}).get("multiple", False))
                    ask_user_data = {
                        "question": ask_question,
                        "options": [str(o) for o in ask_options] if ask_options else [],
                        "multiple": ask_multiple,
                    }
                    tool_result = json.dumps({
                        "status": "awaiting_user",
                        **ask_user_data,
                    }, ensure_ascii=False)
                else:
                    tool_call_count += 1
                    # 执行工具：上下文管理框架工具由 AgentLoop 内联处理，
                    # 其余委托 ToolRegistry 执行（期间注入请求级工作区覆盖）
                    tool_result, working_messages, compacted_count = (
                        await self._execute_context_tool(
                            tc_name,
                            tc_args,
                            working_messages,
                            model,
                            api_path,
                            compacted_count,
                        )
                    )
                    if tool_result is None:
                        tool_result = await self._execute_registered_tool(
                            tc_name,
                            tc_args,
                            workspace_root,
                            model=model,
                            key_alias=str(result.get("key_alias", "") or ""),
                            provider=str(result.get("provider", "") or ""),
                            source=source,
                            gateway_tools=folded_tool_names,
                        )
                tool_results.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": tool_result,
                })
                # 记录工具失败信息，供自愈重试注入修正提示（只保留第一个错误文本）
                if not tool_error_text:
                    tool_error_text = self._tool_error_text(tool_result)

                logger.info(
                    "[AgentLoop] turn=%d 执行工具 %s(%s) → %d chars",
                    turn,
                    tc_name,
                    json.dumps(tc_args, ensure_ascii=False)[:120],
                    len(tool_result),
                )

                # 已触发 akm_ask_user / 客户端工具：不再执行本轮的其余工具调用
                if ask_user_data is not None or client_tool_data is not None:
                    # assistant 消息里已带上本轮全部 tool_calls，但只为已执行的写了 tool
                    # 消息；缺配对时客户端续跑会被上游 400（tool_calls 必须紧跟 tool）。
                    executed = {r["tool_call_id"] for r in tool_results}
                    for tc_rest in tool_calls:
                        if tc_rest["id"] not in executed:
                            tool_results.append({
                                "role": "tool",
                                "tool_call_id": tc_rest["id"],
                                "content": json.dumps(
                                    {"error": "本轮编排已中断，该工具未执行"},
                                    ensure_ascii=False,
                                ),
                            })
                    break

            # assistant 消息中包含所有 tool_calls，tool 结果紧跟其后
            working_messages.append(assistant_msg)
            working_messages.extend(tool_results)

            # 工具调用触顶：直接把当前结果交回调用方，不再继续请求上游
            if over_limit:
                logger.info("[AgentLoop] 工具调用次数触顶（turn=%d），终止本轮", turn)
                return AgentResult(
                    ok=True,
                    final_message={"role": "assistant", "content": ""},
                    messages=working_messages,
                    turns=turn,
                    usage=total_usage,
                    compacted=compacted_count,
                )

            # 客户端工具：中断编排并返回，等待客户端本地执行后把 tool 结果追加入
            # messages 再重新请求以继续。返回的 messages 已含本轮 assistant
            # tool_calls 与已由服务端执行完的 tool 结果，客户端只需追加待执行
            # 工具的 tool 结果消息即可续跑（与 ask_user 的续跑约定一致）。
            if client_tool_data is not None:
                logger.info(
                    "[AgentLoop] 交回客户端执行工具（turn=%d）: %s",
                    turn,
                    client_tool_data["name"],
                )
                return AgentResult(
                    ok=True,
                    final_message={"role": "assistant", "content": ""},
                    messages=working_messages,
                    turns=turn,
                    usage=total_usage,
                    compacted=compacted_count,
                    client_tool_call=client_tool_data,
                )

            # AI 需要向用户澄清：中断编排并返回，等待客户端把用户回答追加入
            # messages 后重新请求以继续。final_message 即模型想问的问题。
            if ask_user_data is not None:
                logger.info(
                    "[AgentLoop] AI 向用户提问澄清（turn=%d）: %s", turn, ask_user_data["question"]
                )
                return AgentResult(
                    ok=True,
                    final_message={"role": "assistant", "content": ask_user_data["question"]},
                    messages=working_messages,
                    turns=turn,
                    usage=total_usage,
                    compacted=compacted_count,
                    ask_user=ask_user_data,
                )

            # 自愈重试：本轮存在工具失败且未超过修正上限时，注入一条 system 修正提示，
            # 强制模型基于错误信息修正工具参数后继续（比让模型自行决定更可靠）
            if tool_error_text and self._tool_retry_max > 0 and retry_error_count < self._tool_retry_max:
                retry_error_count += 1
                working_messages.append({
                    "role": "system",
                    "content": (
                        f"上一步工具调用失败：{tool_error_text}\n"
                        "请修正工具参数后重新调用；若确认无法完成，请直接向用户说明原因。"
                    ),
                })
                logger.info(
                    "[AgentLoop] 工具失败，注入自愈重试提示（第 %d/%d 次）",
                    retry_error_count,
                    self._tool_retry_max,
                )
                continue

        # 达到最大轮次
        logger.warning("[AgentLoop] 达到最大轮次限制 %d", _max_turns)
        return AgentResult(
            ok=False,
            messages=working_messages,
            turns=_max_turns,
            error=f"达到最大轮次限制 ({_max_turns})",
            usage=total_usage,
            compacted=compacted_count,
        )

    async def run_stream(
        self,
        messages: list[dict],
        *,
        model: str = "",
        tools: list[dict] | None = None,
        tool_options: dict | None = None,
        client_tools: list[dict] | None = None,
        instructions: str = "",
        max_turns: int = 0,
        api_path: str = "chat/completions",
        workspace_root: str = "",
        cancel_check: Callable[[], bool] | None = None,
        source: str = "chat",
    ) -> AsyncGenerator[str, None]:
        """运行 Agent Loop 并流式返回 SSE 事件

        事件类型：
        - ``reasoning_start`` / ``reasoning_end`` — 思考段的起止边界，data 仅含 turn。
                                段边界由服务端结算（同一时刻最多一个段开启），客户端
                                据此得到精确的段耗时，不必再「看下一个事件反推」。
        - ``reasoning_delta`` — LLM 思考（推理）过程片段，实时下发，先于同段正文
        - ``text_start`` / ``text_end`` — 正文段的起止边界，data 仅含 turn。
                                工具边界（tool_call / tool_result / turn_start）与每轮
                                流结束都会结算当前段，保证每个 ``*_start`` 都有 ``*_end``。
        - ``model_delta``     — 可见正文片段，实时下发（含工具轮过程性正文与最终主体内容）
        - ``turn_start``      — 新一轮开始（检测到工具调用时）
        - ``tool_call``       — 单个工具调用
        - ``tool_result``     — 单个工具执行结果
        - ``tool_retry``      — 工具调用失败触发的自愈重试（agent_tool_retry_max_retries>0 时），
                                data 含 turn / retry_count / max_retries / error；随后服务端注入
                                一条 system 修正提示并强制模型修正参数后重新调用
        - ``turn_pause``      — 自然停顿点：当前轮 LLM 输出（正文/思考）已完整下发，且其
                                working_messages 快照随事件提供。客户端若要在回复中途插入引导
                                （打断换方向或补充内容），应在此事件后从容中断并携带该快照续跑，
                                可避免半截内容（data 含 turn / messages / usage / compacted）
        - ``context_warning`` — 上下文占用接近上限（超过 agent_context_warning_ratio 比例），
                                data 含 estimated_tokens / max_tokens / remaining_tokens / ratio / compacted
        - ``ask_user``        — AI 需要向用户澄清提问（调用 akm_ask_user），data 含 question /
                                messages / turns / usage；随后本轮结束，等待客户端把用户回答
                                追加入 messages 后重新请求以继续
        - ``client_tool_call``— 模型调用了客户端工具（请求 tools 里带 ``x-akm-client-tool``
                                标记的声明），data 含 tool_call_id / name / arguments / messages /
                                turns / usage；随后本轮结束，等待客户端本地执行后把 tool 结果
                                追加入 messages 重新请求以继续
        - ``cancelled``       — 手动中断（客户端通过 AbortController 取消流式请求，或
                                cancel_check 回调返回 True），data 含 turns / usage；随后生成器退出
        - ``final``           — Agent 完成，含 final_message / usage / turns
        - ``error``           — 错误结束，含 error / turns / usage

        顺序约定：思考（reasoning_delta）与正文（model_delta）按模型输出顺序
        实时流式下发，并按 ``*_start`` / ``*_end`` 显式标注段边界；工具调用轮在
        正文之后出现 turn_start / tool_call / tool_result 事件；最终主体内容同样
        实时下发，最后以 final 收尾。

        每轮 LLM 调用以 ``stream: True`` 发送。上游协议帧只在服务端解析，
        客户端始终收到统一的 Agent SSE 事件。

        手动中断：当 ``cancel_check`` 提供且返回 True（如客户端断开、前端点击
        停止按钮触发的 AbortController）时，在关键 await 点（读取上游流前、
        工具执行前、每轮开始）检查并提前退出，下发 ``cancelled`` 事件。这样
        服务端会停止继续消费上游 LLM 流，避免「客户端已停止但仍烧 token」。

        Args:
            与 ``run()`` 相同。
            cancel_check: 可选回调，返回 True 表示本次请求应被中断。

        Yields:
            格式化为 ``data: {...}\\n\\n`` 的 Agent SSE 字符串
        """
        from akm.proxy import forward_request

        # 与非流式路径同口径：每轮开头重读可调参数
        self._refresh_tunables()
        _max_turns = max_turns if max_turns > 0 else self._effective_max_turns()

        # 工具模式开启时补上渲染指引：不写这段模型不会主动调 akm_render
        instructions = (instructions or "") + _render_guide()
        # 与非流式路径同口径：逐条拷贝，避免索引写回调用方的 messages
        working_messages: list[dict] = [dict(m) for m in (messages or [])]
        if instructions and working_messages:
            if working_messages[0].get("role") == "system":
                working_messages[0]["content"] = (
                    str(working_messages[0].get("content", "")) + "\n\n" + instructions
                )
            else:
                working_messages.insert(0, {"role": "system", "content": instructions})

        # 工具注入策略与非流式路径共用 _plan_tools：白名单声明、tool_options
        # 开关、客户端工具标记与「服务端同名工具优先」的判定只有一份实现。
        (
            deduped_tools,
            allowed_tool_names,
            client_tool_names,
            unregistered_tool_names,
            folded_tool_names,
        ) = self._plan_tools(tools, tool_options, client_tools)

        # 与非流式路径一致：折叠生效时补一段「按需加载」指引。
        if folded_tool_names:
            _inject_tool_gateway_guide(working_messages)
        _inject_skills_index(working_messages)

        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        compacted_count = 0
        # 自愈重试计数：记录本次请求已注入的修正提示次数，必须为局部变量
        # （AgentLoop 是共享单例，不能把状态放到实例属性上，避免跨请求串扰）
        retry_error_count = 0
        tool_call_count = 0

        for turn in range(1, _max_turns + 1):
            # ── 每轮开始检查取消 ──
            if cancel_check is not None and cancel_check():
                yield _sse_event("cancelled", {
                    "turns": turn,
                    "usage": total_usage,
                    "compacted": compacted_count,
                })
                return

            # 上下文自动压缩：估算 token 超限时把早期历史压缩为摘要，控制上下文增长
            compacted_messages, removed = await self._compact_context(
                working_messages, model, api_path
            )
            if removed:
                working_messages = compacted_messages
                compacted_count += 1
                logger.info(
                    "[AgentLoop] 上下文已自动压缩（turn=%d，移除 %d 条旧消息）",
                    turn,
                    removed,
                )

            # 上下文占用警告：估算 token 超过上限的 warning_ratio 时，下发
            # context_warning 事件，供客户端提前感知并提示 AI 主动压缩
            if (
                self._max_context_tokens > 0
                and self._context_warning_ratio > 0
            ):
                estimated = _estimate_messages_tokens(working_messages)
                if estimated >= self._max_context_tokens * self._context_warning_ratio:
                    yield _sse_event("context_warning", {
                        "estimated_tokens": estimated,
                        "max_tokens": self._max_context_tokens,
                        "remaining_tokens": max(0, self._max_context_tokens - estimated),
                        "ratio": round(estimated / self._max_context_tokens, 4),
                        "compacted": compacted_count,
                    })

            body: dict[str, Any] = {
                "model": model,
                "messages": working_messages,
                "stream": True,
            }
            if deduped_tools:
                body["tools"] = deduped_tools

            result = await forward_request(
                body,
                self._http_client,
                api_path=api_path,
                plugin_manager=self._plugin_manager,
            )

            # 本轮正文与思考均实时下发：正文作为 model_delta，思考作为
            # reasoning_delta。工具轮正文也实时流出（模型输出的自然顺序）。
            if result.get("stream"):
                # Agent 对外协议独立于原始上游协议，不能通过 adapter 转换后再解析。
                resp = result["response"]
                status_code = int(result.get("status_code", 0) or 0)
                acc = _SSEStreamAccumulator()

                try:
                    if status_code < 200 or status_code >= 300:
                        response_body = (await resp.aread()).decode("utf-8", errors="replace")
                        try:
                            error_data = json.loads(response_body)
                            error_msg = str(error_data.get("error", "") or "")
                        except json.JSONDecodeError:
                            error_msg = ""
                        error_msg = str(result.get("error", error_msg) or error_msg or f"上游返回 HTTP {status_code}")
                        await self._try_audit(
                            result, model, body, response_body, status_code,
                            0, 0, 0, error=error_msg, source=source,
                        )
                        yield _sse_event("error", {"error": error_msg, "turns": turn, "usage": total_usage, "compacted": compacted_count})
                        return

                    # proxy 首字节预读后，上游响应流已被消费过首块。直接对 resp
                    # 二次 aiter_bytes() 会因 httpx「已消费」抛 StreamConsumed，必须
                    # 复用 proxy 预读时创建的 aiter 生成器继续读流，并先补发预读缓存。
                    prefetched = result.get("first_chunk") if isinstance(result, dict) else None
                    upstream_aiter = result.get("aiter")

                    def _stream_event_frames(stream_events) -> list[str]:
                        """把累加器结算出的有序流事件转成已格式化的 SSE 帧。

                        段边界事件（``*_start`` / ``*_end``）不带 content，其余事件
                        带本帧的文本增量。边界由服务端结算，客户端不再反推。
                        """
                        frames: list[str] = []
                        for event_name, delta in stream_events:
                            payload: dict[str, Any] = {"turn": turn}
                            if delta is not None:
                                payload["content"] = delta
                            frames.append(_sse_event(event_name, payload))
                        return frames

                    if prefetched:
                        # proxy 预读的首块同样走累加器，边界与后续流一致。
                        for frame in _stream_event_frames(
                            acc.feed(prefetched.decode("utf-8", errors="replace"))
                        ):
                            yield frame

                    stream_source = upstream_aiter if upstream_aiter is not None else resp.aiter_bytes()
                    # ── 读取上游流前检查取消：客户端已停止时不再继续消费
                    # LLM 流，避免「客户端已停止但仍烧 token」 ──
                    if cancel_check is not None and cancel_check():
                        yield _sse_event("cancelled", {
                            "turns": turn,
                            "usage": total_usage,
                            "compacted": compacted_count,
                        })
                        return
                    async for chunk in stream_source:
                        for frame in _stream_event_frames(
                            acc.feed(chunk.decode("utf-8", errors="replace"))
                        ):
                            yield frame
                    # finish() 会结算仍在开启的段，保证每个 *_start 都有 *_end。
                    for frame in _stream_event_frames(acc.finish()):
                        yield frame
                finally:
                    await resp.aclose()

                response_body = acc.response_body
                prompt_tokens = acc.prompt_tokens
                completion_tokens = acc.completion_tokens
                total_tokens = acc.total_tokens
                cached_tokens = acc.cached_tokens
                cache_creation_tokens = acc.cache_creation_tokens
            else:
                # ── 非流式兜底（上游不支持流式或其他原因返回了普通 JSON 响应）──
                status_code = int(result.get("status_code", 0) or 0)
                response_body = str(result.get("body", "") or "")

                if status_code < 200 or status_code >= 300:
                    error_msg = str(result.get("error", f"上游返回 HTTP {status_code}") or "")
                    await self._try_audit(
                        result, model, body, response_body, status_code,
                        0, 0, 0, error=error_msg, source=source,
                    )
                    yield _sse_event("error", {"error": error_msg, "turns": turn, "usage": total_usage, "compacted": compacted_count})
                    return

                prompt_tokens = 0
                completion_tokens = 0
                total_tokens = 0
                cached_tokens = 0
                cache_creation_tokens = 0
                try:
                    resp_data = json.loads(response_body)
                    usage = resp_data.get("usage", {})
                    if isinstance(usage, dict):
                        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                        total_tokens = int(usage.get("total_tokens", prompt_tokens + completion_tokens) or 0)
                        cached_tokens, cache_creation_tokens = _extract_cached_tokens(usage)
                except json.JSONDecodeError:
                    pass

            # ── 累加 token 用量 ──
            total_usage["prompt_tokens"] += prompt_tokens
            total_usage["completion_tokens"] += completion_tokens
            total_usage["total_tokens"] += total_tokens

            # ── 审计日志 ──
            await self._try_audit(
                result, model, body, response_body, status_code,
                prompt_tokens, completion_tokens, total_tokens,
                source=source,
                cached_tokens=cached_tokens,
                cache_creation_tokens=cache_creation_tokens,
            )

            # ── 从累积/重建的响应中提取 tool_calls ──
            tool_calls = _extract_tool_calls_from_response(response_body)

            if not tool_calls:
                # 无工具调用：该轮正文已实时以 model_delta 下发，此处仅确认完成
                text_content = _extract_text_content(response_body)
                final_message = {
                    "role": "assistant",
                    "content": text_content or "",
                }
                reasoning_content = _extract_reasoning_content(response_body)
                if reasoning_content:
                    final_message["reasoning_content"] = reasoning_content
                working_messages.append(final_message)
                # 自然停顿点：本轮输出（final_message 已入列）完整，即将下发 final。
                # 客户端若在回复中途输入了引导消息，可在此打断当前流、携带完整
                # working_messages 快照续跑，避免半截残话或不必要的后续轮次。
                yield _sse_event("turn_pause", {
                    "turn": turn,
                    "messages": working_messages,
                    "usage": total_usage,
                    "compacted": compacted_count,
                })
                # final 先发：布局生成实测要 10~30s，不能让用户为了「看起来更漂亮」
                # 而晚这么久才看到「完成」。正文收尾（status / 时间线耗时）必须即时生效。
                yield _sse_event("final", {
                    "final_message": final_message,
                    "messages": working_messages,
                    "turns": turn,
                    "usage": total_usage,
                    "compacted": compacted_count,
                    # 流式路径的布局在 final 之后才生成，这里恒为 None；
                    # 非流式 run() 会等布局完成后再返回，因此那边带真实值。
                    "layout": None,
                })
                # 结构化布局（AG-UI）：final 之后再补发 custom 事件。客户端收到时
                # 只是给已渲染的这条消息补一个 layout 字段（卡片替换正文），
                # 正文 markdown 早已落地，失败/超时静默跳过，用户无感。
                layout = await self._maybe_render_layout(text_content or "", api_path)
                if layout is not None:
                    yield _sse_event("custom", {"name": "akm.layout", "value": layout})
                return

            # 有工具调用：工具轮正文已实时以 model_delta 下发（模型输出自然顺序），
            # 此处接着下发工具事件
            yield _sse_event("turn_start", {"turn": turn})

            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [],
            }
            # 与非流式路径同理：thinking 模式上游要求工具轮的 assistant 消息回传
            # reasoning_content，否则工具结果回传的第二次调用会被上游拒绝（400）。
            # 流式路径的推理内容由 _SSEStreamAccumulator 累积，response_body 已重建。
            reasoning_content = _extract_reasoning_content(response_body)
            if reasoning_content:
                assistant_msg["reasoning_content"] = reasoning_content
            tool_result_msgs: list[dict] = []
            # 本轮工具失败信息（首个错误文本），用于自愈重试判断
            tool_error_text = ""
            # akm_ask_user 触发时记录需要向用户澄清的内容（question/options/multiple），
            # 非 None 表示中断编排
            ask_user_data: dict | None = None
            # 客户端工具被调用时记录本次等待的调用（tool_call_id/name/arguments），
            # 非 None 表示中断编排、下发 client_tool_call 事件交回客户端执行
            client_tool_data: dict | None = None
            for tc in tool_calls:
                tc_id = tc["id"]
                tc_name = tc["name"]
                try:
                    tc_args = (
                        json.loads(tc["arguments"])
                        if isinstance(tc["arguments"], str)
                        else tc["arguments"]
                    )
                except (json.JSONDecodeError, TypeError):
                    tc_args = {}

                # 网关调用额外带 inner_name：前端据此显示真实工具名，旧前端忽略该字段。
                inner_tool_name = _gateway_inner_name(tc_name, tc_args)
                tool_call_event: dict[str, Any] = {"name": tc_name, "arguments": tc_args}
                # 带上 tool_call_id：客户端要把它连同结果回填成 tool 消息，
                # 否则中断后续跑时无法重建合法的 tool_calls 上下文（上游要求配对）。
                tool_call_event: dict[str, Any] = {"name": tc_name, "arguments": tc_args, "tool_call_id": tc_id}
                if inner_tool_name:
                    tool_call_event["inner_name"] = inner_tool_name
                yield _sse_event("tool_call", tool_call_event)

                assistant_msg["tool_calls"].append({
                    "id": tc_id,
                    "type": "function",
                    "function": {
                        "name": tc_name,
                        "arguments": json.dumps(tc_args, ensure_ascii=False),
                    },
                })

                if tool_call_count >= self._max_tool_calls:
                    tool_result = json.dumps(
                        {"error": f"工具调用次数超过本次请求上限 ({self._max_tool_calls})"},
                        ensure_ascii=False,
                    )
                elif tc_name not in allowed_tool_names:
                    tool_call_count += 1
                    if folded_tool_names and tc_name in folded_tool_names:
                        # 工具确实存在，只是被按需加载折叠：直接告诉模型怎么调，
                        # 比「未获授权」更容易被纠正（少一次自愈重试）。
                        tool_result = json.dumps(
                            {
                                "error": (
                                    f"工具已折叠，未直接下发: {tc_name}；请改用 "
                                    f"{_TOOL_GATEWAY_CALL_NAME}，"
                                    f'传 name="{tc_name}" 与对应的 arguments'
                                )
                            },
                            ensure_ascii=False,
                        )
                    else:
                        tool_result = json.dumps(
                            {"error": f"工具未获本次请求授权: {tc_name}"},
                            ensure_ascii=False,
                        )
                elif tc_name == _AGENT_ASK_USER_TOOL:
                    # akm_ask_user：AI 需要向用户澄清提问。中断本轮编排，把问题及
                    # 候选选项记入工具结果，下发 ask_user 事件并等待用户回答后继续。
                    tool_call_count += 1
                    ask_question = str((tc_args or {}).get("question", "") or "").strip()
                    ask_options = (tc_args or {}).get("options") or []
                    ask_multiple = bool((tc_args or {}).get("multiple", False))
                    ask_user_data = {
                        "question": ask_question,
                        "options": [str(o) for o in ask_options] if ask_options else [],
                        "multiple": ask_multiple,
                    }
                    tool_result = json.dumps({
                        "status": "awaiting_user",
                        **ask_user_data,
                    }, ensure_ascii=False)
                elif tc_name in unregistered_tool_names:
                    # 声明了但既没注册也没打客户端标记：给出可操作的报错，而不是
                    # 让它掉进 ToolRegistry 的「未找到工具」这种无法定位原因的提示。
                    tool_call_count += 1
                    tool_result = json.dumps(
                        {
                            "error": (
                                f"工具未获本次请求授权: {tc_name}"
                                "（该工具既未在服务端注册，也未声明为客户端工具；"
                                "如需由客户端本地执行，请在工具声明上加 "
                                '"x-akm-client-tool": true）'
                            )
                        },
                        ensure_ascii=False,
                    )
                elif tc_name in client_tool_names:
                    # 客户端工具：服务端不执行，下发 client_tool_call 事件把调用
                    # 交回客户端本地执行，本轮编排就此中断（与 ask_user 同构）。
                    tool_call_count += 1
                    client_tool_data = {
                        "tool_call_id": tc_id,
                        "name": tc_name,
                        "arguments": tc_args,
                    }
                    tool_result = json.dumps({
                        "status": "awaiting_client",
                        "name": tc_name,
                    }, ensure_ascii=False)
                else:
                    tool_call_count += 1
                    # ── 工具执行前检查取消：客户端已停止时不再执行工具 ──
                    if cancel_check is not None and cancel_check():
                        yield _sse_event("cancelled", {
                            "turns": turn,
                            "usage": total_usage,
                            "compacted": compacted_count,
                        })
                        return
                    # 执行工具：上下文管理框架工具由 AgentLoop 内联处理，
                    # 其余委托 ToolRegistry 执行（期间注入请求级工作区覆盖）
                    tool_result, working_messages, compacted_count = (
                        await self._execute_context_tool(
                            tc_name,
                            tc_args,
                            working_messages,
                            model,
                            api_path,
                            compacted_count,
                        )
                    )
                    if tool_result is None:
                        tool_result = await self._execute_registered_tool(
                            tc_name,
                            tc_args,
                            workspace_root,
                            model=model,
                            key_alias=str(result.get("key_alias", "") or ""),
                            provider=str(result.get("provider", "") or ""),
                            source=source,
                            gateway_tools=folded_tool_names,
                        )
                tool_result_event: dict[str, Any] = {"name": tc_name, "result": tool_result}
                if inner_tool_name:
                    tool_result_event["inner_name"] = inner_tool_name
                yield _sse_event("tool_result", tool_result_event)
                # 记录工具失败信息，供自愈重试注入修正提示（只保留第一个错误文本）
                if not tool_error_text:
                    tool_error_text = self._tool_error_text(tool_result)

                tool_result_msgs.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": tool_result,
                })

                # 已触发 akm_ask_user / 客户端工具：不再执行本轮的其余工具调用
                if ask_user_data is not None or client_tool_data is not None:
                    # 同非流式路径：补齐未执行 tool_calls 的 tool 消息，否则续跑被上游 400
                    executed = {m["tool_call_id"] for m in tool_result_msgs}
                    for tc_rest in tool_calls:
                        if tc_rest["id"] not in executed:
                            tool_result_msgs.append({
                                "role": "tool",
                                "tool_call_id": tc_rest["id"],
                                "content": json.dumps(
                                    {"error": "本轮编排已中断，该工具未执行"},
                                    ensure_ascii=False,
                                ),
                            })
                    break

            working_messages.append(assistant_msg)
            working_messages.extend(tool_result_msgs)

            # 客户端工具：下发 client_tool_call 事件并结束本轮，等待客户端把执行
            # 结果作为 tool 消息追加入 messages 后重新请求以继续（携带
            # working_messages 供续跑）。
            if client_tool_data is not None:
                logger.info(
                    "[AgentLoop] 交回客户端执行工具（turn=%d）: %s",
                    turn,
                    client_tool_data["name"],
                )
                yield _sse_event("client_tool_call", {
                    **client_tool_data,
                    "messages": working_messages,
                    "turns": turn,
                    "usage": total_usage,
                    "compacted": compacted_count,
                })
                return

            # AI 需要向用户澄清：下发 ask_user 事件并结束本轮，等待客户端把用户
            # 回答追加入 messages 后重新请求以继续（携带 working_messages 供续跑）。
            if ask_user_data is not None:
                logger.info(
                    "[AgentLoop] AI 向用户提问澄清（turn=%d）: %s", turn, ask_user_data["question"]
                )
                yield _sse_event("ask_user", {
                    **ask_user_data,
                    "messages": working_messages,
                    "turns": turn,
                    "usage": total_usage,
                    "compacted": compacted_count,
                })
                return

            # 自愈重试：本轮存在工具失败且未超过修正上限时，下发 tool_retry 事件
            # 并注入一条 system 修正提示，强制模型修正工具参数后继续
            if tool_error_text and self._tool_retry_max > 0 and retry_error_count < self._tool_retry_max:
                retry_error_count += 1
                yield _sse_event("tool_retry", {
                    "turn": turn,
                    "retry_count": retry_error_count,
                    "max_retries": self._tool_retry_max,
                    "error": tool_error_text,
                })
                working_messages.append({
                    "role": "system",
                    "content": (
                        f"上一步工具调用失败：{tool_error_text}\n"
                        "请修正工具参数后重新调用；若确认无法完成，请直接向用户说明原因。"
                    ),
                })
                logger.info(
                    "[AgentLoop] 工具失败，注入自愈重试提示（第 %d/%d 次）",
                    retry_error_count,
                    self._tool_retry_max,
                )
                continue

            # 自然停顿点：本轮工具调用已全部执行完、即将进入下一轮 LLM 调用前。
            # 客户端若在回复中途输入了引导消息，可在此时打断当前流、携带完整
            # working_messages 快照续跑（ask_user 等待回答与自愈重试走自身分支，
            # 不会到达这里，保证停顿点只出现在「本轮完整收尾」之后）。
            yield _sse_event("turn_pause", {
                "turn": turn,
                "messages": working_messages,
                "usage": total_usage,
                "compacted": compacted_count,
            })

        logger.warning("[AgentLoop] 达到最大轮次限制 %d", _max_turns)
        yield _sse_event("error", {
            "error": f"达到最大轮次限制 ({_max_turns})",
            "turns": _max_turns,
            "usage": total_usage,
        })


def _sse_event(event: str, data: dict) -> str:
    """构造一条 SSE 格式的字符串。

    统一给所有事件注入 ``ts``（毫秒时间戳，等于事件生成的时刻），供前端计算
    「每个思考/工具步骤真实耗时」与「整轮处理时长」：服务端打点不含浏览器端
    的网络抖动，比前端本地计时更接近真实执行时间。

    字段只增不改：旧客户端会忽略未知字段，事件名与既有字段语义完全不变。
    用 ``setdefault`` 而非直接赋值，调用方显式传入 ``ts`` 时不覆盖
    （测试构造固定时间戳需要这个能力）。
    """
    payload_data = dict(data)
    payload_data.setdefault("ts", int(time.time() * 1000))
    payload = json.dumps({"event": event, "data": payload_data}, ensure_ascii=False)
    return f"data: {payload}\n\n"


# ── 全局 Agent Loop 实例引用，由 server.py 在 lifespan 中创建和设置 ──

_agent_loop: Optional[AgentLoop] = None


def get_agent_loop() -> Optional[AgentLoop]:
    """获取全局 Agent Loop 实例"""
    return _agent_loop


def set_agent_loop(loop: Optional[AgentLoop]) -> None:
    """设置全局 Agent Loop 实例"""
    global _agent_loop
    _agent_loop = loop
