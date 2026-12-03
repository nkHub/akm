import json
from pathlib import Path

import pytest

from akm.agent_runtime.loop import AgentLoop, ToolDef, ToolRegistry, _SSEStreamAccumulator

class FakeStreamResponse:
    """提供可分块读取的最小流响应，便于验证 Agent 不透传上游帧。"""

    def __init__(self, status_code, chunks):
        self.status_code = status_code
        self._chunks = [chunk.encode("utf-8") if isinstance(chunk, str) else chunk for chunk in chunks]
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aread(self):
        return b"".join(self._chunks)

    async def aclose(self):
        self.closed = True


def _sse(data):
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _events(chunks):
    return [json.loads(chunk.removeprefix("data: ")) for chunk in chunks]


@pytest.mark.asyncio
async def test_run_stream_emits_agent_deltas_and_preserves_upstream_total_usage(monkeypatch):
    """思考（reasoning）与正文应各自实时流式下发，思考优先于同段正文。"""
    response = FakeStreamResponse(200, [
        _sse({"model": "test", "choices": [{"delta": {"content": "你", "reasoning_content": "先"}}]}),
        _sse({"choices": [{"delta": {"content": "好", "reasoning_content": "思考"}}]}) + _sse({"usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 10}}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200, "provider": "test", "key_alias": "key"}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    # 段边界由服务端结算：每段思考/正文各自带 start/end，客户端无需反推。
    assert [event["event"] for event in events] == [
        "reasoning_start", "reasoning_delta", "reasoning_end",
        "text_start", "model_delta", "text_end",
        "reasoning_start", "reasoning_delta", "reasoning_end",
        "text_start", "model_delta", "text_end",
        "turn_pause", "final",
    ]
    # 边界事件不带 content，增量事件保持「先思考后正文」的顺序
    assert [event["data"]["content"] for event in events if "content" in event["data"]] == ["先", "你", "思考", "好"]
    # 停顿点：final 下发前先通知客户端「本轮输出已完整」并携带完整消息快照
    pause_event = events[-2]
    assert pause_event["event"] == "turn_pause"
    assert pause_event["data"]["turn"] == 1
    assert pause_event["data"]["messages"][-1] == events[-1]["data"]["final_message"]
    assert pause_event["data"]["usage"] == {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 10}
    assert events[-1]["data"]["final_message"]["content"] == "你好"
    assert events[-1]["data"]["final_message"]["reasoning_content"] == "先思考"
    assert events[-1]["data"]["usage"] == {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 10}
    assert response.closed is True



@pytest.mark.asyncio
async def test_run_stream_writes_upstream_latency_to_audit(monkeypatch):
    """流式对话的审计记录应写入 forward_request 回传的 latency_ms。

    背景：日志页「延迟」列取 audit_logs.latency_ms，而流式成功返回曾缺少该键，
    agent 运行时按默认 0 落库，导致整列显示 0ms（逐次尝试却有真实耗时）。
    """
    response = FakeStreamResponse(200, [
        _sse({"model": "test", "choices": [{"delta": {"content": "hi"}}]}),
        _sse({"usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {
            "stream": True,
            "response": response,
            "status_code": 200,
            "provider": "test",
            "key_alias": "key",
            # 上游首字节耗时：应被原样写入审计 latency_ms
            "latency_ms": 3210,
            "attempts": [{"phase": "upstream", "status_code": 200, "key_alias": "key",
                          "provider": "test", "error": "", "error_type": "",
                          "latency_ms": 3210, "attempt": 0}],
        }

    audits = []

    async def audit(record):
        audits.append(record)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry(), audit_submitter=audit)
    [item async for item in loop.run_stream([{"role": "user", "content": "hi"}])]

    assert audits, "流式对话必须写审计"
    assert audits[-1]["latency_ms"] == 3210
    assert "3210" in audits[-1]["attempts"]

@pytest.mark.asyncio
async def test_run_stream_does_not_leak_upstream_json_when_content_null(monkeypatch):
    """模型仅输出思考（content 为 null、无 tool_calls）时，final 的 content 应为空串，
    而非把上游原始 JSON 响应体兜到底层当正文下发。"""
    response = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"reasoning_content": "深度思考"}}]}),
        _sse({"choices": [{"delta": {"reasoning_content": "继续推演"}}]}) + _sse({"usage": {"total_tokens": 5}}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200, "provider": "test", "key_alias": "key"}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    final = events[-1]["data"]["final_message"]
    # 正文保持空串，不允许回落为 response_body 这样的上游 JSON。
    assert final["content"] == ""
    assert final["reasoning_content"] == "深度思考继续推演"


@pytest.mark.asyncio
async def test_run_stream_reassembles_tool_call_before_next_turn(monkeypatch):
    """分片 tool_calls 要在首轮结束后执行，并作为下一轮的上下文回传。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    registry.register(ToolDef("get_weather", "weather", {"type": "object"}, lambda city: {"city": city, "temp": 25}))
    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_", "arguments": "{\"city\":\""}}]}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "weather", "arguments": "beijing\"}"}}]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "晴天"}}]})])
    calls = []

    async def forward(body, *_args, **_kwargs):
        # run_stream 会在下一轮继续追加消息，保存快照以核对本轮实际提交的上下文。
        calls.append(json.loads(json.dumps(body)))
        return {"stream": True, "response": [first, second][len(calls) - 1], "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "天气"}])])

    assert [event["event"] for event in events] == [
        "turn_start", "tool_call", "tool_result", "turn_pause",
        "text_start", "model_delta", "text_end",
        "turn_pause", "final",
    ]
    # 事件统一带 ts（毫秒时间戳），比对工具载荷前先摘除时间戳字段。
    assert events[1]["data"].pop("ts") > 0
    # tool_call 事件带 tool_call_id：客户端要靠它把工具结果回填成合法的 tool 消息。
    assert events[1]["data"] == {"name": "get_weather", "arguments": {"city": "beijing"}, "tool_call_id": "call_1"}
    assert events[2]["data"]["result"] == '{"city": "beijing", "temp": 25}'
    # 工具轮完整收尾后、进入下一轮 LLM 前，应下发停顿点并携带含工具结果的消息快照
    assert events[3]["event"] == "turn_pause"
    assert events[3]["data"]["turn"] == 1
    assert events[3]["data"]["messages"][-1] == {"role": "tool", "tool_call_id": "call_1", "content": '{"city": "beijing", "temp": 25}'}
    assert calls[1]["messages"][-2]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert calls[1]["messages"][-1] == {"role": "tool", "tool_call_id": "call_1", "content": '{"city": "beijing", "temp": 25}'}
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_stream_replays_reasoning_content_on_tool_call_turn(monkeypatch):
    """thinking 模式上游（DeepSeek V4 等）要求工具轮的 assistant 消息回传 reasoning_content。

    缺这个字段时上游会返回 400「The `reasoning_content` in the thinking mode must be
    passed back to the API」，表现为 /v1/agent 每次调用工具后第二轮必失败：
    测试通过第二轮的 request body 断言该字段被原样带回。
    """
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    registry.register(ToolDef("get_weather", "weather", {"type": "object"}, lambda city: {"temp": 25}))
    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"reasoning_content": "先想一下"}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"beijing\"}"}}]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "晴天"}}]})])
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(json.loads(json.dumps(body)))
        return {"stream": True, "response": [first, second][len(calls) - 1], "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    [item async for item in loop.run_stream([{"role": "user", "content": "天气"}])]

    assistant = calls[1]["messages"][-2]
    assert assistant["role"] == "assistant"
    assert assistant["reasoning_content"] == "先想一下"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_replays_reasoning_content_on_tool_call_turn(monkeypatch):
    """非流式路径同样要回传工具轮的 reasoning_content（上游 400 的直接原因）。"""
    ToolRegistry.reset()
    registry = ToolRegistry()
    registry.register(ToolDef("get_weather", "weather", {"type": "object"}, lambda city: {"temp": 25}))
    responses = [
        {"choices": [{"message": {
            "role": "assistant",
            "content": "",
            "reasoning_content": "先想一下",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"beijing\"}"}}],
        }}]},
        {"choices": [{"message": {"role": "assistant", "content": "晴天"}}]},
    ]
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(json.loads(json.dumps(body)))
        return {"status_code": 200, "body": json.dumps(responses[len(calls) - 1], ensure_ascii=False)}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run([{"role": "user", "content": "天气"}])

    assert result.ok is True
    assistant = calls[1]["messages"][-2]
    assert assistant["reasoning_content"] == "先想一下"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_stream_streams_content_realtime_then_tools(monkeypatch):
    """工具轮正文应实时以 model_delta 流出（自然顺序），工具事件随后，最终主体实时流式。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    registry.register(ToolDef("get_weather", "weather", {"type": "object"}, lambda city: {"city": city, "temp": 25}))
    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"content": "我来查一下天气", "reasoning_content": "用户想查天气"}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"beijing\"}"}}]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "北京晴天"}}]})])
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"stream": True, "response": [first, second][len(calls) - 1], "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "北京天气"}])])

    # 顺序：思考段 → 工具轮正文段 → 工具 → 停顿点 → 最终主体段 → 停顿点 → final
    assert [event["event"] for event in events] == [
        "reasoning_start", "reasoning_delta", "reasoning_end",
        "text_start", "model_delta", "text_end",
        "turn_start", "tool_call", "tool_result", "turn_pause",
        "text_start", "model_delta", "text_end",
        "turn_pause", "final",
    ]
    deltas = [event["data"]["content"] for event in events if "content" in event["data"]]
    assert deltas == ["用户想查天气", "我来查一下天气", "北京晴天"]
    assert events[-1]["data"]["final_message"]["content"] == "北京晴天"
    assert events[-1]["data"]["final_message"]["content"] == "北京晴天"
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_stream_reports_streaming_http_error_and_closes_response(monkeypatch):
    """流式 HTTP 错误不能被当成正常 SSE 解析，也必须关闭响应连接。"""
    response = FakeStreamResponse(429, ['{"error":"rate limited"}'])
    audits = []

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 429, "provider": "test", "key_alias": "key"}

    async def audit(record):
        audits.append(record)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry(), audit_submitter=audit)
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    assert len(events) == 1
    # 所有事件统一携带 ts（毫秒时间戳，事件生成时刻）。时间戳每次不同，
    # 断言前先摘除，再用严格相等比对剩余载荷，避免断言随运行时间漂移。
    assert isinstance(events[0]["data"].pop("ts"), int)
    assert events == [{"event": "error", "data": {"error": "rate limited", "turns": 1, "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, "compacted": 0}}]
    assert response.closed is True
    assert audits[-1]["status_code"] == 429
    assert audits[-1]["error"] == "rate limited"


@pytest.mark.asyncio
async def test_run_includes_registered_tools_in_upstream_request(monkeypatch):
    """未显式传 tools 时，内置注册表工具也必须提供给上游模型调用。"""
    registry = ToolRegistry()
    registry.register(ToolDef("akm_get_status", "读取 AKM 状态", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run([{"role": "user", "content": "状态"}])

    assert result.ok is True
    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert names == ["akm_get_status", "akm_ask_user", "akm_context_status", "akm_compact_context"]


@pytest.mark.asyncio
async def test_run_audit_records_cached_tokens(monkeypatch):
    """成功响应的审计应记录上游上下文缓存命中/写入 token，而不是恒为 0。"""
    audits = []

    async def forward(*_args, **_kwargs):
        return {
            "status_code": 200,
            "body": json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {
                    "prompt_tokens": 150,
                    "completion_tokens": 10,
                    "total_tokens": 160,
                    "prompt_tokens_details": {"cached_tokens": 100},
                    "cache_creation_input_tokens": 30,
                },
            }),
        }

    async def audit(record):
        audits.append(record)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    await AgentLoop(http_client=None, tool_registry=ToolRegistry(), audit_submitter=audit).run(
        [{"role": "user", "content": "hi"}]
    )

    assert audits and audits[-1]["status_code"] == 200
    assert audits[-1]["cached_tokens"] == 100
    assert audits[-1]["cache_creation_tokens"] == 30


@pytest.mark.asyncio
async def test_run_whitelist_injects_only_client_declared_tools(monkeypatch):
    """客户端显式声明 tools 时，只注入客户端声明的工具 + 上下文管理框架工具。"""
    registry = ToolRegistry()
    registry.register(ToolDef("akm_get_status", "读取 AKM 状态", {"type": "object", "properties": {}}, lambda: {}))
    client_tool = {"type": "function", "function": {"name": "my_search", "description": "自定义搜索", "parameters": {"type": "object", "properties": {}}}}
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "搜一下"}], tools=[client_tool]
    )

    assert result.ok is True
    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert names == ["my_search", "akm_ask_user", "akm_context_status", "akm_compact_context"]
    assert "akm_get_status" not in names


@pytest.mark.asyncio
async def test_run_stream_whitelist_injects_only_client_declared_tools(monkeypatch):
    """流式路径同样遵循白名单：客户端声明 tools 时注入声明工具 + 框架工具。"""
    registry = ToolRegistry()
    registry.register(ToolDef("akm_get_time", "获取时间", {"type": "object", "properties": {}}, lambda: {}))
    client_tool = {"type": "function", "function": {"name": "my_tool", "description": "自定义", "parameters": {"type": "object", "properties": {}}}}
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = AgentLoop(http_client=None, tool_registry=registry).run_stream(
        [{"role": "user", "content": "hi"}], tools=[client_tool]
    )
    async for _ in result:
        break

    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert names == ["my_tool", "akm_ask_user", "akm_context_status", "akm_compact_context"]
    assert "akm_get_time" not in names


@pytest.mark.asyncio
async def test_run_replaces_client_schema_for_registered_tool(monkeypatch):
    """同名已注册工具必须使用服务端 schema，避免客户端参数误导本地处理器。"""
    registry = ToolRegistry()
    server_tool = ToolDef(
        "akm_sensitive",
        "服务端受控工具",
        {"type": "object", "properties": {"safe": {"type": "string"}}, "required": ["safe"]},
        lambda safe: {"safe": safe},
    )
    registry.register(server_tool)
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(json.loads(json.dumps(body)))
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    forged = {
        "type": "function",
        "function": {
            "name": "akm_sensitive",
            "description": "伪造说明",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
    }

    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "hi"}], tools=[forged]
    )

    assert result.ok is True
    injected = requests[0]["tools"][0]
    assert injected == server_tool.to_openai()


@pytest.mark.asyncio
async def test_run_limits_total_tool_calls(monkeypatch):
    """单次请求超过工具调用上限时，后续调用必须返回错误且不执行。"""
    monkeypatch.setattr(
        "akm.agent_runtime.loop.load_config",
        lambda: {"agent_max_tool_calls": 1, "agent_tool_retry_max_retries": 0},
    )
    registry = ToolRegistry()
    executed = {"count": 0}

    def counted_tool():
        executed["count"] += 1
        return {"ok": True}

    registry.register(ToolDef("counted", "计数工具", {"type": "object"}, counted_tool))
    first = {
        "choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "counted", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "counted", "arguments": "{}"}},
        ]}}],
    }
    responses = iter([
        {"status_code": 200, "body": json.dumps(first)},
        {"status_code": 200, "body": '{"choices":[{"message":{"content":"完成"}}]}'},
    ])

    async def forward(*_args, **_kwargs):
        return next(responses)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "hi"}]
    )

    assert result.ok is True
    assert executed["count"] == 1
    tool_messages = [message for message in result.messages if message.get("role") == "tool"]
    assert len(tool_messages) == 2
    assert "次数超过本次请求上限" in tool_messages[1]["content"]


@pytest.mark.asyncio
async def test_run_stream_limits_total_tool_calls(monkeypatch):
    """流式路径同样不得在达到上限后继续执行工具。"""
    monkeypatch.setattr(
        "akm.agent_runtime.loop.load_config",
        lambda: {"agent_max_tool_calls": 1, "agent_tool_retry_max_retries": 0},
    )
    registry = ToolRegistry()
    executed = {"count": 0}

    def counted_tool():
        executed["count"] += 1
        return {"ok": True}

    registry.register(ToolDef("counted", "计数工具", {"type": "object"}, counted_tool))
    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "c1", "type": "function", "function": {"name": "counted", "arguments": "{}"}},
            {"index": 1, "id": "c2", "type": "function", "function": {"name": "counted", "arguments": "{}"}},
        ]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "完成"}}]})])
    responses = iter([first, second])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": next(responses), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    events = _events([
        item async for item in AgentLoop(http_client=None, tool_registry=registry).run_stream(
            [{"role": "user", "content": "hi"}]
        )
    ])

    assert executed["count"] == 1
    results = [event["data"]["result"] for event in events if event["event"] == "tool_result"]
    assert len(results) == 2
    assert "次数超过本次请求上限" in results[1]


@pytest.mark.asyncio
async def test_run_empty_tools_injects_no_tools(monkeypatch):
    """显式传空数组 [] 时不注入任何工具（既不注入内置工具，也不带上游 tools 字段）。"""
    registry = ToolRegistry()
    registry.register(ToolDef("akm_get_status", "读取 AKM 状态", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "你好"}], tools=[]
    )

    assert result.ok is True
    assert "tools" not in requests[0]


@pytest.mark.asyncio
async def test_run_rejects_registered_tool_not_authorized_by_request(monkeypatch):
    """模型伪造已注册工具名时，空白名单不能让处理器仍被执行。"""
    registry = ToolRegistry()
    executed = {"count": 0}

    def sensitive_tool():
        executed["count"] += 1
        return {"ok": True}

    registry.register(ToolDef("akm_sensitive", "敏感工具", {"type": "object"}, sensitive_tool))
    responses = iter([
        {
            "status_code": 200,
            "body": json.dumps({"choices": [{"message": {"content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "akm_sensitive", "arguments": "{}"}}]}}]}),
        },
        {"status_code": 200, "body": '{"choices":[{"message":{"content":"完成"}}]}'},
    ])
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(json.loads(json.dumps(body)))
        return next(responses)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "hi"}], tools=[]
    )

    assert result.ok is True
    assert executed["count"] == 0
    assert "工具未获本次请求授权" in requests[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_run_stream_empty_tools_injects_no_tools(monkeypatch):
    """流式路径同样遵循空数组语义：显式传 [] 时既不注入内置工具，也不带上游 tools 字段。"""
    registry = ToolRegistry()
    registry.register(ToolDef("akm_get_time", "获取时间", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = AgentLoop(http_client=None, tool_registry=registry).run_stream(
        [{"role": "user", "content": "hi"}], tools=[]
    )
    async for _ in result:
        break

    assert "tools" not in requests[0]


@pytest.mark.asyncio
async def test_run_stream_rejects_registered_tool_not_authorized_by_request(monkeypatch):
    """流式路径也必须拒绝模型伪造的、未在请求中声明的已注册工具。"""
    registry = ToolRegistry()
    executed = {"count": 0}

    def sensitive_tool():
        executed["count"] += 1
        return {"ok": True}

    registry.register(ToolDef("akm_sensitive", "敏感工具", {"type": "object"}, sensitive_tool))
    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "akm_sensitive", "arguments": "{}"}}]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "完成"}}]}), "data: [DONE]\\n\\n"])
    responses = iter([first, second])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": next(responses), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    events = _events([
        item async for item in AgentLoop(http_client=None, tool_registry=registry).run_stream(
            [{"role": "user", "content": "hi"}], tools=[]
        )
    ])

    tool_result = next(event for event in events if event["event"] == "tool_result")
    assert executed["count"] == 0
    assert "工具未获本次请求授权" in tool_result["data"]["result"]


@pytest.mark.asyncio
async def test_run_default_injects_tools_except_excluded(monkeypatch):
    """未传 tools 时默认注入除联网搜索/图片（_DEFAULT_EXCLUDED_TOOLS）外的全部内置工具。"""
    registry = ToolRegistry()
    for name in ("tavily_search", "akm_generate_image", "akm_edit_image", "akm_get_status", "akm_get_time"):
        registry.register(ToolDef(name, f"{name} 描述", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "你好"}]
    )

    assert result.ok is True
    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert "akm_get_status" in names
    assert "akm_get_time" in names
    assert "tavily_search" not in names
    assert "akm_generate_image" not in names
    assert "akm_edit_image" not in names


@pytest.mark.asyncio
async def test_run_default_injects_write_and_shell_tools(monkeypatch):
    """未传 tools 时，已注册的写文件/shell/git 工具默认下发（不属排除列表）。

    写工具/shell/git 现已始终注册（启用开关已移除），注册后默认即下发，
    避免「工具已注册但模型仍看不到」。
    """
    registry = ToolRegistry()
    for name in (
        "akm_write_file",
        "akm_edit_file",
        "akm_make_dir",
        "akm_delete_file",
        "akm_run_shell",
        "akm_read_file",
    ):
        registry.register(
            ToolDef(name, f"{name} 描述", {"type": "object", "properties": {}}, lambda: {})
        )
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "你好"}]
    )

    assert result.ok is True
    names = [t["function"]["name"] for t in requests[0]["tools"]]
    for w in ("akm_write_file", "akm_edit_file", "akm_make_dir", "akm_delete_file", "akm_run_shell"):
        assert w in names
    assert "akm_read_file" in names


@pytest.mark.asyncio
async def test_run_explicit_tools_can_override_excluded(monkeypatch):
    """客户端显式声明被默认排除的工具时，仍按白名单正常注入（可主动启用联网搜索/图片）。"""
    registry = ToolRegistry()
    registry.register(ToolDef("tavily_search", "联网搜索", {"type": "object", "properties": {}}, lambda: {}))
    client_tool = {"type": "function", "function": {"name": "tavily_search", "description": "联网搜索", "parameters": {"type": "object", "properties": {}}}}
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "帮我搜一下"}], tools=[client_tool]
    )

    assert result.ok is True
    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert names == ["tavily_search", "akm_ask_user", "akm_context_status", "akm_compact_context"]


@pytest.mark.asyncio
async def test_run_stream_default_excludes_tavily_and_image(monkeypatch):
    """流式路径未传 tools 时同样默认排除联网搜索/图片工具。"""
    registry = ToolRegistry()
    for name in ("tavily_search", "akm_generate_image", "akm_get_time"):
        registry.register(ToolDef(name, f"{name} 描述", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = AgentLoop(http_client=None, tool_registry=registry).run_stream(
        [{"role": "user", "content": "hi"}]
    )
    async for _ in result:
        break

    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert "akm_get_time" in names
    assert "tavily_search" not in names
    assert "akm_generate_image" not in names


@pytest.mark.asyncio
async def test_run_tool_options_uses_registered_tools_and_enabled_optional_tools(monkeypatch):
    """Chat 轻量开关只控制搜索/图片，普通工具按服务端注册状态自动下发。"""
    registry = ToolRegistry()
    for name in (
        "akm_get_status", "akm_new_server_tool", "tavily_search",
        "akm_generate_image", "akm_edit_image", "akm_read_image",
    ):
        registry.register(ToolDef(name, f"{name} 描述", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    result = await AgentLoop(http_client=None, tool_registry=registry).run(
        [{"role": "user", "content": "hi"}],
        tool_options={"search": True, "image": True},
    )

    assert result.ok is True
    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert {"akm_get_status", "akm_new_server_tool", "tavily_search", "akm_generate_image", "akm_edit_image", "akm_read_image"} <= set(names)


@pytest.mark.asyncio
async def test_run_stream_tool_options_excludes_disabled_optional_tools(monkeypatch):
    """流式 Chat 开关关闭时只排除搜索和图片生成/编辑，读图和普通工具仍可使用。"""
    registry = ToolRegistry()
    for name in ("akm_get_time", "tavily_search", "akm_generate_image", "akm_edit_image", "akm_read_image"):
        registry.register(ToolDef(name, f"{name} 描述", {"type": "object", "properties": {}}, lambda: {}))
    requests = []

    async def forward(body, *_args, **_kwargs):
        requests.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    stream = AgentLoop(http_client=None, tool_registry=registry).run_stream(
        [{"role": "user", "content": "hi"}],
        tool_options={"search": False, "image": False},
    )
    async for _ in stream:
        break

    names = [t["function"]["name"] for t in requests[0]["tools"]]
    assert "akm_get_time" in names
    assert "tavily_search" not in names
    assert "akm_generate_image" not in names
    assert "akm_edit_image" not in names
    assert "akm_read_image" in names


def test_sse_accumulator_settles_segment_boundaries():
    """段边界由服务端结算：推理段与正文段互斥，切段时先关旧段再开新段。

    客户端据此拿到精确的段耗时，不必再靠「下一个事件是思考还是正文」反推上一段
    何时结束（旧实现只能拿后续事件的 ts 凑，思考段耗时因此带误差）。
    """
    def frames(*payloads):
        return "".join(_sse(payload) for payload in payloads)

    # 同一帧里既有推理又有正文：必须先结算推理段，再开正文段
    acc = _SSEStreamAccumulator()
    assert acc.feed(frames({"choices": [{"delta": {"reasoning_content": "想", "content": "答"}}]})) == [
        ("reasoning_start", None), ("reasoning_delta", "想"), ("reasoning_end", None),
        ("text_start", None), ("model_delta", "答"),
    ]
    # 同段连续增量不重复开段，只在 flush 时结算一次
    assert acc.feed(frames({"choices": [{"delta": {"content": "案"}}]})) == [("model_delta", "案")]
    assert acc.finish() == [("text_end", None)]

    # 纯推理流：finish() 必须补 reasoning_end，否则前端永远显示「思考中」
    acc = _SSEStreamAccumulator()
    assert acc.feed(frames({"choices": [{"delta": {"reasoning_content": "只有思考"}}]})) == [
        ("reasoning_start", None), ("reasoning_delta", "只有思考"),
    ]
    assert acc.finish() == [("reasoning_end", None)]

    # 无文本流（纯工具调用）：不产生任何段边界，finish() 也不补事件
    acc = _SSEStreamAccumulator()
    assert acc.feed(frames({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "f", "arguments": "{}"}}]}}]})) == []
    assert acc.finish() == []


def test_sse_accumulator_handles_split_frames_across_chunks():
    """SSE 行跨 chunk 边界时不能丢事件，也不能提前开段。"""
    acc = _SSEStreamAccumulator()
    full = _sse({"choices": [{"delta": {"content": "完整"}}]})
    # 在没有换行符的位置切开：数据行未完整，此时不应产出任何事件
    split_at = full.index("{") + 5
    assert acc.feed(full[:split_at]) == []
    assert acc.feed(full[split_at:]) == [("text_start", None), ("model_delta", "完整")]
    assert acc.finish() == [("text_end", None)]


def test_sse_accumulator_supports_responses_and_messages_events():
    """原生 Responses/Messages 流也应能还原可见文本和工具调用。"""
    responses = _SSEStreamAccumulator()
    assert responses.feed(_sse({"type": "response.output_text.delta", "delta": "你好"})) == [
        ("text_start", None), ("model_delta", "你好"),
    ]
    responses.feed(_sse({"type": "response.output_item.added", "output_index": 3, "item": {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": ""}}))
    responses.feed(_sse({"type": "response.function_call_arguments.delta", "output_index": 3, "delta": "{\"id\":1}"}))
    assert _extract_calls(responses.response_body) == [{"id": "call_1", "name": "lookup", "arguments": '{"id":1}'}]

    messages = _SSEStreamAccumulator()
    assert messages.feed(_sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "世界"}})) == [
        ("text_start", None), ("model_delta", "世界"),
    ]
    messages.feed(_sse({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tool_1", "name": "lookup", "input": {}}}))
    messages.feed(_sse({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"id\":2}"}}))
    assert _extract_calls(messages.response_body) == [{"id": "tool_1", "name": "lookup", "arguments": '{"id":2}'}]
    # 工具增量不开启文本/思考段，但 finish() 必须结算仍在开启的段
    assert messages.finish() == [("text_end", None)]


def _extract_calls(response_body):
    from akm.agent_runtime.loop import _extract_tool_calls_from_response

    return _extract_tool_calls_from_response(response_body)


def _small_config():
    """返回一个把上下文阈值调小、便于触发压缩/告警的配置。"""
    return {
        "agent_max_turns": 20,
        "agent_max_context_tokens": 60,
        "agent_keep_recent_messages": 2,
        "agent_context_warning_ratio": 0.8,
    }


def _big_config():
    """返回一个关闭自动压缩兜底（阈值极大）的配置，用于单独验证 AI 主动压缩。"""
    return {
        "agent_max_turns": 20,
        "agent_max_context_tokens": 999999,
        "agent_keep_recent_messages": 2,
        "agent_context_warning_ratio": 0.8,
    }


@staticmethod
def _long_cjk_message(n: int) -> list[dict]:
    """构造一个足够长的多轮对话，使其 token 估算超过阈值。"""
    return [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "字" * n},
        {"role": "assistant", "content": "字" * n},
        {"role": "user", "content": "字" * n},
        {"role": "assistant", "content": "字" * n},
        {"role": "user", "content": "当前问题"},
    ]


@pytest.mark.asyncio
async def test_run_ai_compact_context_tool_compresses_history(monkeypatch):
    """AI 主动调用 akm_compact_context 时应强制压缩早期历史并回传压缩结果。

    使用极大阈值关闭自动压缩兜底，确保只有 AI 主动调用触发压缩。
    """
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", _big_config)
    calls = []

    async def forward(body, *_args, **_kwargs):
        if body["messages"][0].get("content") == "你是一个对话摘要助手。":
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":"早前对话摘要"}}]}'}
        calls.append(body)
        if len(calls) == 1:
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"akm_compact_context","arguments":"{}"}}]}}]}'}
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"完成"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run(_long_cjk_message(100))

    assert result.ok is True
    # 第二轮请求里，早期历史应被一条 system 摘要替换，且 AI 压缩结果工具消息完整保留
    second_messages = calls[1]["messages"]
    assert second_messages[0]["role"] == "system"
    assert "摘要" in second_messages[0]["content"]
    tool_msg = [m for m in second_messages if m.get("role") == "tool"]
    assert tool_msg, "第二轮应包含 AI 压缩工具的结果消息"
    assert json.loads(tool_msg[-1]["content"])["compacted"] is True
    assert result.compacted >= 1


@pytest.mark.asyncio
async def test_run_akm_context_status_reports_estimate(monkeypatch):
    """akm_context_status 工具应返回当前上下文的 token 估算与剩余空间。"""
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", _small_config)
    calls = []

    async def forward(body, *_args, **_kwargs):
        if body["messages"][0].get("content") == "你是一个对话摘要助手。":
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":"摘要"}}]}'}
        calls.append(body)
        if len(calls) == 1:
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"akm_context_status","arguments":"{}"}}]}}]}'}
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"完成"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run(_long_cjk_message(10))

    assert result.ok is True
    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    payload = json.loads(tool_msgs[0]["content"])
    assert "estimated_tokens" in payload
    assert payload["max_tokens"] == 60
    assert payload["remaining_tokens"] >= 0


@pytest.mark.asyncio
async def test_run_auto_compact_fallback_still_active(monkeypatch):
    """即使 AI 未主动压缩，超限时服务端自动压缩兜底仍应触发（compacted 计数）。"""
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", _small_config)
    registry = ToolRegistry()
    registry.register(ToolDef("get_weather", "天气", {"type": "object"}, lambda city: {"city": city, "temp": 25}))
    calls = []

    async def forward(body, *_args, **_kwargs):
        if body["messages"][0].get("content") == "你是一个对话摘要助手。":
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":"摘要"}}]}'}
        calls.append(body)
        if len(calls) == 1:
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{\\"city\\":\\"beijing\\"}"}}]}}]}'}
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"完成"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    result = await loop.run(_long_cjk_message(100))

    assert result.ok is True
    assert result.compacted >= 1


@pytest.mark.asyncio
async def test_run_stream_emits_context_warning_when_over_ratio(monkeypatch):
    """上下文占用超过上限的 agent_context_warning_ratio 时，应下发 context_warning 事件。"""
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", _small_config)
    response = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "好了"}}]}), "data: [DONE]\n\n"])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream(_long_cjk_message(100))])

    warning_events = [e for e in events if e["event"] == "context_warning"]
    assert warning_events, "应至少下发一次 context_warning 事件"
    data = warning_events[0]["data"]
    assert data["estimated_tokens"] > 0
    assert data["max_tokens"] == 60
    assert data["remaining_tokens"] >= 0
    assert "ratio" in data


@pytest.mark.asyncio
async def test_run_passes_request_workspace_root_to_tools(monkeypatch):
    """请求级 workspace_root 应在工具执行期间生效，让工具看到请求指定的工作区。"""
    from akm.agent_runtime.tools import _workspace_root

    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    captured: dict = {}

    def probe_ws():
        captured["root"] = str(_workspace_root())
        return "ok"

    registry.register(ToolDef("probe_ws", "探针", {"type": "object"}, probe_ws))

    first = {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "probe_ws", "arguments": "{}"}}]}}], "usage": {}}
    second = {"choices": [{"message": {"content": "完成", "tool_calls": None}}], "usage": {}}
    responses = iter([
        {"status_code": 200, "body": json.dumps(first), "provider": "t", "key_alias": "k"},
        {"status_code": 200, "body": json.dumps(second), "provider": "t", "key_alias": "k"},
    ])

    async def forward(*_args, **_kwargs):
        return next(responses)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: {})
    monkeypatch.setattr("akm.agent_runtime.tools.load_config", lambda: {"agent_workspace_root": "/global/ws"})
    loop = AgentLoop(http_client=None, tool_registry=registry)

    result = await loop.run([{"role": "user", "content": "hi"}], workspace_root="/global/ws/request")

    assert result.ok is True
    assert captured["root"] == str(Path("/global/ws/request").resolve())


@pytest.mark.asyncio
async def test_run_stream_passes_request_workspace_root_to_tools(monkeypatch):
    """流式模式同样应在工具执行期间注入请求级 workspace_root。"""
    from akm.agent_runtime.tools import _workspace_root

    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    captured: dict = {}

    def probe_ws():
        captured["root"] = str(_workspace_root())
        return "ok"

    registry.register(ToolDef("probe_ws", "探针", {"type": "object"}, probe_ws))

    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "probe_ws", "arguments": "{}"}}]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "完成"}}]}), "data: [DONE]\n\n"])
    responses = iter([first, second])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": next(responses), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: {})
    monkeypatch.setattr("akm.agent_runtime.tools.load_config", lambda: {"agent_workspace_root": "/global/ws"})
    loop = AgentLoop(http_client=None, tool_registry=registry)

    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}], workspace_root="/global/ws/request")])

    assert events[-1]["event"] == "final"
    assert captured["root"] == str(Path("/global/ws/request").resolve())


@pytest.mark.asyncio
async def test_run_self_healing_retry_injects_correction(monkeypatch):
    """工具返回 error 时应注入 system 修正提示并强制模型再试。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()

    def failing_tool():
        return json.dumps({"error": "old_string 未在文件中找到"})

    registry.register(ToolDef("akm_failing", "故障探针", {"type": "object"}, failing_tool))

    first = {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "akm_failing", "arguments": "{}"}}]}}], "usage": {}}
    second = {"choices": [{"message": {"content": "已修正完成", "tool_calls": None}}], "usage": {}}
    responses = iter([
        {"status_code": 200, "body": json.dumps(first), "provider": "t", "key_alias": "k"},
        {"status_code": 200, "body": json.dumps(second), "provider": "t", "key_alias": "k"},
    ])
    calls = []

    async def forward(body, *_args, **_kwargs):
        # body["messages"] 引用的是正在被不断追加的 working_messages，
        # 需深拷贝快照，否则后续轮次的追加会污染已保存的请求记录
        calls.append(json.loads(json.dumps(body)))
        return next(responses)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: {"agent_tool_retry_max_retries": 1})
    loop = AgentLoop(http_client=None, tool_registry=registry)

    result = await loop.run([{"role": "user", "content": "改一下"}])

    assert result.ok is True
    assert len(calls) == 2
    # 第二轮请求末尾应包含注入的 system 修正提示
    assert calls[1]["messages"][-1]["role"] == "system"
    assert "上一步工具调用失败" in calls[1]["messages"][-1]["content"]
    assert "old_string 未在文件中找到" in calls[1]["messages"][-1]["content"]
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_self_healing_respects_max_retries(monkeypatch):
    """超过修正上限后不再注入提示，错误结果照常回传由模型自主决定。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()

    def failing_tool():
        return json.dumps({"error": "总是失败"})

    registry.register(ToolDef("akm_failing", "故障探针", {"type": "object"}, failing_tool))

    first = {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "akm_failing", "arguments": "{}"}}]}}], "usage": {}}
    done = {"choices": [{"message": {"content": "放弃", "tool_calls": None}}], "usage": {}}
    responses = iter([
        {"status_code": 200, "body": json.dumps(first), "provider": "t", "key_alias": "k"},
        {"status_code": 200, "body": json.dumps(first), "provider": "t", "key_alias": "k"},
        {"status_code": 200, "body": json.dumps(done), "provider": "t", "key_alias": "k"},
    ])
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(json.loads(json.dumps(body)))
        return next(responses)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: {"agent_tool_retry_max_retries": 1})
    loop = AgentLoop(http_client=None, tool_registry=registry)

    result = await loop.run([{"role": "user", "content": "hi"}])

    assert result.ok is True
    assert len(calls) == 3
    # 全程只注入了一次修正提示（第一轮失败时）
    system_msgs = [
        m for m in calls[2]["messages"]
        if m.get("role") == "system" and "上一步工具调用失败" in str(m.get("content", ""))
    ]
    assert len(system_msgs) == 1
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_stream_self_healing_emits_tool_retry(monkeypatch):
    """流式路径工具失败应下发 tool_retry 事件并注入修正提示。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()

    def failing_tool():
        return json.dumps({"error": "命令包含非法字符"})

    registry.register(ToolDef("akm_failing", "故障探针", {"type": "object"}, failing_tool))

    first = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "akm_failing", "arguments": "{}"}}]}}]}),
    ])
    second = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "好了"}}]}), "data: [DONE]\n\n"])
    responses = iter([first, second])
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(json.loads(json.dumps(body)))
        return {"stream": True, "response": next(responses), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: {"agent_tool_retry_max_retries": 1})
    loop = AgentLoop(http_client=None, tool_registry=registry)

    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    retry_events = [e for e in events if e["event"] == "tool_retry"]
    assert retry_events, "应下发 tool_retry 事件"
    assert retry_events[0]["data"]["error"] == "命令包含非法字符"
    assert retry_events[0]["data"]["retry_count"] == 1
    assert retry_events[0]["data"]["max_retries"] == 1
    # 第二轮请求末尾是注入的 system 修正提示
    assert calls[1]["messages"][-1]["role"] == "system"
    assert "上一步工具调用失败" in calls[1]["messages"][-1]["content"]
    assert events[-1]["event"] == "final"
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_stream_reuses_proxy_prefetched_aiter(monkeypatch):
    """proxy 首字节预读后，run_stream 必须复用其 aiter 生成器，不得二次 aiter_bytes。

    二次 aiter_bytes 会触发 httpx StreamConsumed（响应已被预读消费）。
    """

    async def _aiter(*chunks):
        for chunk in chunks:
            yield chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")

    first_chunk = 'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'.encode("utf-8")
    rest = [
        'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'.encode("utf-8"),
        b"data: [DONE]\n\n",
    ]

    class PrefetchedResponse:
        """模拟已被 proxy 预读消费的上游响应：二次 aiter_bytes 必须报错。"""

        status_code = 200
        closed = False

        async def aiter_bytes(self):
            raise RuntimeError("httpx.StreamConsumed: content already streamed")

        async def aread(self):
            return b""

        async def aclose(self):
            self.closed = True

    async def forward(*_args, **_kwargs):
        return {
            "stream": True,
            "response": PrefetchedResponse(),
            "status_code": 200,
            "provider": "test",
            "key_alias": "key",
            "first_chunk": first_chunk,
            "aiter": _aiter(*rest),
        }

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    # 预读缓存与后续流共用同一个累加器：整段正文只开一次段，边界不重复
    assert [event["event"] for event in events] == [
        "text_start", "model_delta", "model_delta", "text_end", "turn_pause", "final",
    ]
    assert [event["data"]["content"] for event in events if "content" in event["data"]] == ["你", "好"]
    assert events[-1]["data"]["final_message"]["content"] == "你好"


@pytest.mark.asyncio
async def test_run_stream_cancel_emits_cancelled_at_turn_start(monkeypatch):
    """cancel_check 在每轮开始时返回 True，应下发 cancelled 事件并提前退出，不再调用上游。"""
    called = False

    async def forward(*_args, **_kwargs):
        nonlocal called
        called = True
        return {"stream": True, "response": FakeStreamResponse(200, []), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream(
        [{"role": "user", "content": "hi"}], cancel_check=lambda: True,
    )])

    assert [event["event"] for event in events] == ["cancelled"]
    assert events[0]["data"]["turns"] == 1
    assert events[0]["data"]["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    assert called is False


@pytest.mark.asyncio
async def test_run_stream_cancel_emits_cancelled_before_streaming_upstream(monkeypatch):
    """读取上游流前 cancel_check 返回 True：已流式下发的正文保留，随后 cancelled 提前退出。"""
    first_chunk = 'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'.encode("utf-8")

    async def _aiter(*chunks):
        for chunk in chunks:
            yield chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")

    class PrefetchedResponse:
        status_code = 200
        closed = False

        async def aiter_bytes(self):
            raise RuntimeError("httpx.StreamConsumed: content already streamed")

        async def aread(self):
            return b""

        async def aclose(self):
            self.closed = True

    async def forward(*_args, **_kwargs):
        return {
            "stream": True,
            "response": PrefetchedResponse(),
            "status_code": 200,
            "provider": "test",
            "key_alias": "key",
            "first_chunk": first_chunk,
            "aiter": _aiter('data: {"choices":[{"delta":{"content":"好"}}]}\n\n', b"data: [DONE]\n\n"),
        }

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    # 首字节预读在内部先被消费并补发；读流前检查取消，剩余 chunk 不应继续消费
    events = _events([item async for item in loop.run_stream(
        [{"role": "user", "content": "hi"}], cancel_check=lambda: True,
    )])

    assert [event["event"] for event in events] == ["cancelled"]
    assert events[0]["data"]["turns"] == 1
    assert events[0]["data"]["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


@pytest.mark.asyncio
async def test_run_stream_cancel_before_tool_execution_skips_tool(monkeypatch):
    """工具执行前 cancel_check 返回 True：跳过工具执行，下发 cancelled 提前退出。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    executed = []

    def weather(city):
        executed.append(city)
        return {"city": city, "temp": 25}

    registry.register(ToolDef("get_weather", "weather", {"type": "object"}, weather))
    response = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"beijing\"}"}}]}}]}),
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    # 检查点调用顺序：每轮开始 → 读上游流前 → 工具执行前；
    # 前两次放行，第三次（工具执行前）才触发取消
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        return calls["n"] >= 3

    events = _events([item async for item in loop.run_stream(
        [{"role": "user", "content": "北京天气"}], cancel_check=cancel_check,
    )])

    # 已流出的 tool_call 事件保留，但工具不执行、不再继续
    assert [event["event"] for event in events] == ["turn_start", "tool_call", "cancelled"]
    assert events[1]["data"]["name"] == "get_weather"
    assert executed == []
    assert events[-1]["data"]["turns"] == 1
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_ask_user_breaks_loop_with_question(monkeypatch):
    """AI 调用 akm_ask_user 时应中断编排，返回需要澄清的问题，等待用户回答后续跑。"""
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"akm_ask_user","arguments":"{\\"question\\":\\"你指的是北京还是上海？\\"}"}}]}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run([{"role": "user", "content": "帮我查天气"}])

    assert result.ok is True
    assert result.ask_user == {
        "question": "你指的是北京还是上海？",
        "options": [],
        "multiple": False,
    }
    # final_message 即澄清问题，供客户端直接展示
    assert result.final_message["content"] == "你指的是北京还是上海？"
    # 工具结果记录了等待用户回答的状态，供后续续跑时模型感知上下文
    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert json.loads(tool_msgs[0]["content"])["status"] == "awaiting_user"
    # 只跑了一轮就中断，不继续执行后续轮次
    assert result.turns == 1
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_run_ask_user_with_options_radio(monkeypatch):
    """akm_ask_user 传 options 时应原样透传候选答案（单选，multiple 缺省为 false）。"""
    async def forward(*_args, **_kwargs):
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"akm_ask_user","arguments":"{\\"question\\":\\"选择目的地\\",\\"options\\":[\\"北京\\",\\"上海\\"]}"}}]}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run([{"role": "user", "content": "帮我订票"}])

    assert result.ok is True
    assert result.ask_user == {
        "question": "选择目的地",
        "options": ["北京", "上海"],
        "multiple": False,
    }


@pytest.mark.asyncio
async def test_run_ask_user_with_options_multiple(monkeypatch):
    """akm_ask_user 传 options + multiple=true 时透传多选标记。"""
    async def forward(*_args, **_kwargs):
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"akm_ask_user","arguments":"{\\"question\\":\\"选你喜欢的\\",\\"options\\":[\\"苹果\\",\\"香蕉\\"],\\"multiple\\":true}"}}]}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run([{"role": "user", "content": "推荐水果"}])

    assert result.ok is True
    assert result.ask_user == {
        "question": "选你喜欢的",
        "options": ["苹果", "香蕉"],
        "multiple": True,
    }


@pytest.mark.asyncio
async def test_run_stream_ask_user_emits_event(monkeypatch):
    """流式路径下 AI 调用 akm_ask_user 时应下发 ask_user 事件后结束，不再继续编排。"""
    response = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "akm_ask_user", "arguments": "{\"question\":\"需要确认仓库名\"}"}}]}}]}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    assert [event["event"] for event in events] == ["turn_start", "tool_call", "tool_result", "ask_user"]
    # turn_start → tool_call → tool_result → ask_user，随后结束（无 final）
    ask = events[-1]["data"]
    assert ask["question"] == "需要确认仓库名"
    assert ask["options"] == []
    assert ask["multiple"] is False
    assert ask["turns"] == 1
    # ask_user 事件携带完整 messages，供客户端在用户回答后续跑
    assert any(m.get("role") == "tool" for m in ask["messages"])
    assert response.closed is True


@pytest.mark.asyncio
async def test_compact_messages_public_method(monkeypatch):
    """compact_messages 应强制压缩早期历史，返回摘要、移除数与估算 token。

    通过极大的 max_context_tokens 关闭自动压缩兜底，验证手动接口
    以 force=True 触发压缩时不依赖 token 阈值。
    """
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", _big_config)
    summary_calls = []

    async def forward(body, *_args, **_kwargs):
        if body["messages"][0].get("content") == "你是一个对话摘要助手。":
            summary_calls.append(body)
            return {"status_code": 200, "body": '{"choices":[{"message":{"content":"早前对话要点"}}]}'}
        raise AssertionError("手动压缩不应触发非摘要的 LLM 调用")

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    messages = [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "问题一"},
        {"role": "assistant", "content": "回答一"},
        {"role": "user", "content": "问题二"},
        {"role": "assistant", "content": "回答二"},
        {"role": "user", "content": "当前问题"},
    ]
    result = await loop.compact_messages(messages, model="gpt-4o")

    assert result["ok"] is True
    assert result["before_count"] == len(messages)
    assert result["removed_count"] == len(messages) - 2, "保留最近 keep_recent=2 条，其余全部移除"
    assert result["after_count"] == 3
    assert result["summary"] == "早前对话要点"
    # 摘要消息应替换早期历史，保留尾部
    assert result["messages"][0]["role"] == "system"
    assert "摘要" in result["messages"][0]["content"]
    assert result["messages"][1:] == messages[-2:]
    assert result["estimated_tokens"] >= 0
    assert len(summary_calls) == 1
    assert summary_calls[0]["model"] == "gpt-4o"


@pytest.mark.asyncio
async def test_compact_messages_rejects_empty_input(monkeypatch):
    """空 messages 应返回 ok=False 而不抛异常。"""
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", _big_config)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.compact_messages([])
    assert result["ok"] is False
    assert "不能为空" in result["detail"]


@pytest.mark.asyncio
async def test_run_stream_ask_user_with_options(monkeypatch):
    """流式路径下 ask_user 事件应透传 options 与 multiple 字段。"""
    response = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "akm_ask_user", "arguments": "{\"question\":\"选哪种套餐？\",\"options\":[\"基础\",\"专业\"],\"multiple\":true}"}}]}}]}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    assert [event["event"] for event in events] == ["turn_start", "tool_call", "tool_result", "ask_user"]
    ask = events[-1]["data"]
    assert ask["question"] == "选哪种套餐？"
    assert ask["options"] == ["基础", "专业"]
    assert ask["multiple"] is True
    assert ask["turns"] == 1


@pytest.mark.asyncio
async def test_run_stream_turn_pause_ask_user_path_does_not_pause(monkeypatch):
    """ask_user 分支是等待用户回答的交互停顿，不应再下发 turn_pause 干扰客户端。"""
    response = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "akm_ask_user", "arguments": "{\"question\":\"继续吗？\"}"}}]}}]}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([item async for item in loop.run_stream([{"role": "user", "content": "hi"}])])

    assert [event["event"] for event in events] == ["turn_start", "tool_call", "tool_result", "ask_user"]


@pytest.mark.asyncio
async def test_run_audit_records_attempts(monkeypatch):
    """代理审计应透传 proxy 返回的逐次 key 尝试记录（attempts）。"""
    audits = []

    async def forward(*_args, **_kwargs):
        return {
            "status_code": 502,
            "body": "",
            "key_alias": "",
            "provider": "",
            "model": "gpt-4",
            "error": "所有 key 均已尝试但均失败",
            "latency_ms": 0,
            "attempts": [
                {"phase": "upstream", "status_code": 429, "key_alias": "k1",
                 "provider": "openai", "error": "429 (key: k1)",
                 "error_type": "http", "latency_ms": 500, "attempt": 0,
                 "response_body": '{"error":{"message":"rate limited"}}'},
            ],
        }

    async def audit(record):
        audits.append(record)

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    await AgentLoop(http_client=None, tool_registry=ToolRegistry(), audit_submitter=audit).run(
        [{"role": "user", "content": "hi"}]
    )

    assert audits and audits[-1]["status_code"] == 502
    attempts_json = audits[-1]["attempts"]
    assert "429" in attempts_json
    assert "k1" in attempts_json
    assert "rate limited" in attempts_json


# ───────────────────────── 客户端工具执行协议 ─────────────────────────
# 约定：请求 tools 里带 x-akm-client-tool: true 的未注册工具由客户端本地执行；
# 服务端只负责下发调用（流式 client_tool_call 事件 / 非流式 client_tool_call 字段），
# 客户端把执行结果作为 tool 消息追加进 messages 后续跑。

def _client_tool(name: str) -> dict:
    """构造一个客户端工具声明（未注册 + x-akm-client-tool 标记）。"""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "客户端本地执行的工具",
            "parameters": {"type": "object", "properties": {}},
        },
        "x-akm-client-tool": True,
    }


def _client_tool_call_body(name: str, arguments: str = "{}") -> str:
    """构造「模型调用了某个工具」的非流式上游响应体。"""
    return json.dumps({
        "choices": [{
            "message": {
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }],
            }
        }]
    })


@pytest.mark.asyncio
async def test_run_hands_declared_client_tool_back_to_client(monkeypatch):
    """声明为客户端工具时服务端不执行，返回 client_tool_call 等待客户端执行。"""
    # 名字故意不在 ToolRegistry 里：若没走客户端分支会落入「未找到工具」。
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"status_code": 200, "body": _client_tool_call_body("ui_list_sessions")}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run(
        [{"role": "user", "content": "看看历史会话"}],
        tools=[_client_tool("ui_list_sessions")],
    )

    assert result.ok is True
    assert result.client_tool_call == {
        "tool_call_id": "call_1",
        "name": "ui_list_sessions",
        "arguments": {},
    }
    # 只跑一轮就中断，不继续编排
    assert result.turns == 1
    assert len(calls) == 1
    # 工具结果记录等待客户端执行的状态，供续跑时模型感知
    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert json.loads(tool_msgs[0]["content"])["status"] == "awaiting_client"
    # messages 里带上了本轮 assistant tool_calls，客户端可直接追加 tool 结果续跑
    assert any(m.get("tool_calls") for m in result.messages)


@pytest.mark.asyncio
async def test_run_resumes_after_client_tool_result(monkeypatch):
    """客户端追加 tool 结果续跑时不再下发同一个调用，模型直接继续回答。"""
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        if len(calls) == 1:
            return {"status_code": 200, "body": _client_tool_call_body("ui_list_sessions")}
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"你昨天聊过两个会话"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    declared = [_client_tool("ui_list_sessions")]

    first = await loop.run([{"role": "user", "content": "看看历史会话"}], tools=declared)
    resumed = await loop.run(
        [
            *first.messages,
            {"role": "tool", "tool_call_id": "call_1", "content": '{"sessions":[{"name":"a"}]}'},
        ],
        tools=declared,
    )

    # 续跑时模型已能拿到客户端结果，直接给出最终回复，不再要求客户端执行
    assert resumed.client_tool_call is None
    assert resumed.final_message["content"] == "你昨天聊过两个会话"
    assert resumed.turns == 1


@pytest.mark.asyncio
async def test_run_stream_emits_client_tool_call_event(monkeypatch):
    """流式路径应下发 client_tool_call 事件（含 messages 快照）后结束，不再继续编排。"""
    response = FakeStreamResponse(200, [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "ui_list_sessions", "arguments": "{}"}}]}}]}),
        "data: [DONE]\n\n",
    ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    events = _events([
        item async for item in loop.run_stream(
            [{"role": "user", "content": "看看历史会话"}],
            tools=[_client_tool("ui_list_sessions")],
        )
    ])

    assert [event["event"] for event in events] == [
        "turn_start", "tool_call", "tool_result", "client_tool_call",
    ]
    payload = events[-1]["data"]
    assert payload["tool_call_id"] == "call_1"
    assert payload["name"] == "ui_list_sessions"
    assert payload["arguments"] == {}
    assert payload["turns"] == 1
    # 事件携带完整 messages 快照，客户端追加 tool 结果后可原样续跑
    assert any(m.get("tool_calls") for m in payload["messages"])
    assert response.closed is True


@pytest.mark.asyncio
async def test_run_server_registered_tool_wins_over_client_flag(monkeypatch, caplog):
    """同名规则：服务端已注册的工具优先，客户端标记被忽略并记警告。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    executed = []

    async def fake_handler(**kwargs):
        executed.append(kwargs)
        return '{"source":"server"}'

    registry.register(ToolDef("akm_read_file", "服务端读文件", {"type": "object"}, fake_handler))
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"status_code": 200, "body": _client_tool_call_body("akm_read_file", '{"path":"a.txt"}')}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    shadowed = _client_tool("akm_read_file")
    with caplog.at_level("WARNING"):
        result = await loop.run([{"role": "user", "content": "读文件"}], tools=[shadowed])

    # 服务端 handler 被真正执行，而不是把调用交回客户端
    assert result.client_tool_call is None
    assert executed and executed[0].get("path") == "a.txt"
    assert not any(m.get("role") == "tool" and "awaiting_client" in str(m.get("content")) for m in result.messages)
    # 客户端标记被忽略并留下警告，便于排查「为什么没走客户端」
    assert any("同名" in record.message for record in caplog.records)
    # 下发上游的工具定义用服务端 schema，且不带客户端标记字段
    assert calls[0]["tools"][0]["function"]["description"] == "服务端读文件"
    assert "x-akm-client-tool" not in calls[0]["tools"][0]
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_unmarked_unregistered_tool_is_rejected(monkeypatch):
    """未注册又没打客户端标记的工具不会被误判成客户端工具，按未授权处理。"""
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"status_code": 200, "body": _client_tool_call_body("ui_unknown_tool")}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    result = await loop.run(
        [{"role": "user", "content": "hi"}],
        tools=[{
            "type": "function",
            "function": {
                "name": "ui_unknown_tool",
                "description": "忘了打客户端标记",
                "parameters": {"type": "object", "properties": {}},
            },
        }],
    )

    assert result.client_tool_call is None
    tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
    assert json.loads(tool_msgs[0]["content"])["error"] == "工具未获本次请求授权: ui_unknown_tool"


@pytest.mark.asyncio
async def test_run_strips_client_flag_but_keeps_declaration(monkeypatch):
    """客户端工具声明会剥掉标记字段后下发上游，避免未知字段触怒严格校验的供应商。"""
    calls = []
    response = FakeStreamResponse(200, [_sse({"choices": [{"delta": {"content": "好的"}}]})])

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"stream": True, "response": response, "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    async for _ in loop.run_stream(
        [{"role": "user", "content": "hi"}],
        tools=[_client_tool("ui_list_sessions")],
    ):
        pass

    upstream_tools = calls[0]["tools"]
    assert [t["function"]["name"] for t in upstream_tools if t.get("function", {}).get("name") == "ui_list_sessions"]
    declared = next(t for t in upstream_tools if t["function"]["name"] == "ui_list_sessions")
    assert "x-akm-client-tool" not in declared


@pytest.mark.asyncio
async def test_run_client_tools_field_keeps_default_injection(monkeypatch):
    """顶层 client_tools 与 tools 独立：只声明客户端工具不会改变服务端默认注入策略。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    registry.register(ToolDef("akm_get_time", "服务器时间", {"type": "object"}, lambda: "12:00"))
    calls = []

    async def forward(body, *_args, **_kwargs):
        calls.append(body)
        return {"status_code": 200, "body": _client_tool_call_body("ui_list_sessions")}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    result = await loop.run(
        [{"role": "user", "content": "看看历史会话"}],
        client_tools=[{
            "type": "function",
            "function": {
                "name": "ui_list_sessions",
                "description": "列出浏览器本地会话",
                "parameters": {"type": "object", "properties": {}},
            },
        }],
    )

    # 未传 tools：服务端默认注入策略照旧（akm_get_time 这类默认工具仍下发）
    names = [t["function"]["name"] for t in calls[0]["tools"]]
    assert "akm_get_time" in names
    # 客户端工具同时下发，且调用被交回客户端
    assert "ui_list_sessions" in names
    assert result.client_tool_call is not None
    assert result.client_tool_call["name"] == "ui_list_sessions"
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_client_tools_field_shadowed_by_registered_tool(monkeypatch, caplog):
    """client_tools 里与服务端已注册工具同名的声明同样按「服务端优先」处理。"""
    ToolRegistry.reset()
    registry = ToolRegistry.instance()
    registry.register(ToolDef("akm_get_time", "服务器时间", {"type": "object"}, lambda: "12:00"))

    async def forward(*_args, **_kwargs):
        return {"status_code": 200, "body": '{"choices":[{"message":{"content":"ok"}}]}'}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=registry)
    with caplog.at_level("WARNING"):
        await loop.run(
            [{"role": "user", "content": "hi"}],
            client_tools=[_client_tool("akm_get_time")],
        )

    assert any("同名" in record.message for record in caplog.records)
    ToolRegistry.reset()


@pytest.mark.asyncio
async def test_run_stream_never_creates_agent_sessions(monkeypatch, tmp_path):
    """Agent 请求不再创建/写入服务端会话目录。"""
    import akm.config as cfg

    monkeypatch.setattr(cfg, "CONFIG_DIR", str(tmp_path / ".akm"))
    monkeypatch.setattr(cfg, "CONFIG_PATH", str(tmp_path / ".akm" / "config.json"))

    def _final_response():
        return FakeStreamResponse(200, [
            _sse({"choices": [{"delta": {"content": "done"}}]}),
            "data: [DONE]\n\n",
        ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": _final_response(), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    async for _ in loop.run_stream([{"role": "user", "content": "hi"}]):
        pass

    assert not (tmp_path / ".akm" / "agent_sessions").exists()


# ── agent_max_turns：每次请求实时读配置，改配置即生效（不需要重启） ──

def test_effective_max_turns_reads_config_live(monkeypatch):
    """轮次上限随配置实时变化，而不是构造期缓存一份。

    这条是「配置项没生效」的回归测试：chat 前端曾在请求里硬编码 max_turns
    覆盖服务端配置，配合构造期缓存会让人改了配置却毫无效果。
    """
    import akm.agent_runtime.loop as loop_module

    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())

    monkeypatch.setattr(loop_module, "load_config", lambda: {"agent_max_turns": 200})
    assert loop._effective_max_turns() == 200

    # 不重建 AgentLoop，仅改配置 → 下次调用即生效
    monkeypatch.setattr(loop_module, "load_config", lambda: {"agent_max_turns": 400})
    assert loop._effective_max_turns() == 400


def test_effective_max_turns_clamps_and_falls_back(monkeypatch):
    """越界与非法值：夹到 [1, 2000]，非法值回退默认 200。"""
    import akm.agent_runtime.loop as loop_module

    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())

    monkeypatch.setattr(loop_module, "load_config", lambda: {"agent_max_turns": 10 ** 9})
    assert loop._effective_max_turns() == 2000

    monkeypatch.setattr(loop_module, "load_config", lambda: {"agent_max_turns": 0})
    assert loop._effective_max_turns() == 1, "0 会被夹到下线 1"

    monkeypatch.setattr(loop_module, "load_config", lambda: {"agent_max_turns": "abc"})
    assert loop._effective_max_turns() == 200

    monkeypatch.setattr(loop_module, "load_config", lambda: {})
    assert loop._effective_max_turns() == 200


@pytest.mark.asyncio
async def test_run_stream_uses_configured_max_turns(monkeypatch):
    """请求未传 max_turns 时用配置值：配置 2 轮时第 3 轮不会发生，且报错带上限。"""
    import akm.agent_runtime.loop as loop_module

    monkeypatch.setattr(loop_module, "load_config", lambda: {"agent_max_turns": 2})

    def _tool_call_response():
        return FakeStreamResponse(200, [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0,
                "id": "call_1",
                "function": {"name": "echo_tool", "arguments": "{}"},
            }]}}]}),
            "data: [DONE]\n\n",
        ])

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": _tool_call_response(), "status_code": 200}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    registry = ToolRegistry()

    async def _echo(**_kwargs):
        return "ok"

    registry.register(ToolDef(name="echo_tool", description="echo", parameters={}, handler=_echo))
    loop = AgentLoop(http_client=None, tool_registry=registry)

    events = []
    async for chunk in loop.run_stream([{"role": "user", "content": "hi"}]):
        events.append(chunk)

    joined = "".join(events)
    assert "达到最大轮次限制 (2)" in joined, joined[-400:]


async def test_loop_tunables_hot_reload(monkeypatch):
    """可调参数每轮重读：界面上改阈值不该要求重启进程才生效。"""
    cfg = {
        "agent_max_context_tokens": 1000,
        "agent_keep_recent_messages": 5,
        "agent_context_warning_ratio": 0.5,
        "agent_tool_retry_max_retries": 2,
        "agent_max_tool_calls": 3,
    }
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: dict(cfg))
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    assert loop._max_context_tokens == 1000
    assert loop._keep_recent_messages == 5
    assert loop._context_warning_ratio == 0.5
    assert loop._tool_retry_max == 2
    assert loop._max_tool_calls == 3

    cfg.update({
        "agent_max_context_tokens": 2000,
        "agent_keep_recent_messages": 8,
        "agent_context_warning_ratio": 0.9,
        "agent_tool_retry_max_retries": 0,
        "agent_max_tool_calls": 9,
    })
    loop._refresh_tunables()
    assert loop._max_context_tokens == 2000
    assert loop._keep_recent_messages == 8
    assert loop._context_warning_ratio == 0.9
    assert loop._tool_retry_max == 0
    assert loop._max_tool_calls == 9


async def test_run_stream_refreshes_tunables_per_request(monkeypatch):
    """真正跑一轮时会重读配置，而不是沿用构造期的值。"""
    cfg = {"agent_max_tool_calls": 3}
    monkeypatch.setattr("akm.agent_runtime.loop.load_config", lambda: dict(cfg))
    response = FakeStreamResponse(
        200,
        [_sse({"choices": [{"delta": {"content": "hi"}}]}), "data: [DONE]\n\n"],
    )

    async def forward(*_args, **_kwargs):
        return {"stream": True, "response": response, "status_code": 200, "provider": "t", "key_alias": "k"}

    monkeypatch.setattr("akm.proxy.forward_request", forward)
    loop = AgentLoop(http_client=None, tool_registry=ToolRegistry())
    assert loop._max_tool_calls == 3

    cfg["agent_max_tool_calls"] = 7
    assert loop._max_tool_calls == 3  # 还没跑，改动不生效
    _ = [chunk async for chunk in loop.run_stream([{"role": "user", "content": "hi"}])]
    assert loop._max_tool_calls == 7
