"""EasyCode T1：pi 式循环、原生 tool_calls 客户端、steering 注入与 EASYCODE_* 配置。

循环契约（对齐 pi）：模型回复不含 tool_calls 即完成；工具结果以 role:tool 回喂；
坏调用（坏 JSON/未知工具）变成模型可自纠的工具反馈而不是崩溃；steering 在
turn 边界（下一次模型调用前）注入；取消/预算是显式可观测的停止原因。
"""
import json
import threading

import httpx
import pytest

import easycode.context as context
from easycode.core.loop import agent_loop
from easycode.providers.openai_compat import ChatCompletionsClient, ProviderError
from easycode.session import SessionStore
from easycode.settings import Settings
from easycode.tools import Registry, Tool, ToolContext


class ScriptedClient:
    """按剧本回放 assistant 消息；记录每次收到的上下文供断言。"""

    def __init__(self, turns):
        self.turns = list(turns)
        self.seen = []
        self.calls = 0
        self.tokens = {"prompt": 0, "completion": 0}
        self.cached_tokens = 0
        self.cost_estimate = None

    def query(self, messages, tools=None, cancel=None):
        self.seen.append([dict(message) for message in messages])
        turn = dict(self.turns[min(self.calls, len(self.turns) - 1)])
        self.calls += 1
        usage = turn.pop("_usage", None)
        if usage:
            self.tokens["prompt"] += usage.get("prompt_tokens", 0)
            self.tokens["completion"] += usage.get("completion_tokens", 0)
        return turn


def echo_registry():
    registry = Registry()
    registry.register(Tool(name="echo", description="回显文本",
                           parameters={"type": "object", "properties": {"text": {"type": "string"}},
                                       "required": ["text"]},
                           run=lambda args, ctx: (f"echo:{args.get('text', '')}",
                                                  {"len": len(args.get("text", ""))})))
    return registry


def workspace_ctx(tmp_path):
    return ToolContext(workspace=tmp_path, runner=None, cancel=threading.Event())


def test_loop_completes_when_model_stops_calling_tools(tmp_path):
    client = ScriptedClient([{"role": "assistant", "content": "任务完成了。"}])
    events = []
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "任务"}]
    result = agent_loop(messages=messages, client=client, tools=echo_registry(),
                        ctx=workspace_ctx(tmp_path), on_event=lambda kind, data: events.append((kind, data)))
    assert result == {"stop_reason": "completed"}
    assert messages[-1]["content"] == "任务完成了。"
    kinds = [kind for kind, _ in events]
    assert kinds == ["assistant_message", "usage", "done"]


def test_loop_executes_tools_and_feeds_results_back(tmp_path):
    client = ScriptedClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "hi"}'}}]},
        {"role": "assistant", "content": "搞定"},
    ])
    events = []
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "任务"}]
    result = agent_loop(messages=messages, client=client, tools=echo_registry(),
                        ctx=workspace_ctx(tmp_path), on_event=lambda kind, data: events.append((kind, data)))
    assert result["stop_reason"] == "completed"
    tool_message = messages[3]  # [system, user, assistant(tool_calls), tool, assistant(最终)]
    assert tool_message["role"] == "tool" and tool_message["tool_call_id"] == "call_1"
    assert tool_message["content"] == "echo:hi"
    tool_events = [data for kind, data in events if kind == "tool_result"]
    assert tool_events[0]["ok"] and tool_events[0]["output"] == "echo:hi"
    assert tool_events[0]["details"] == {"len": 2}
    # 第二次模型调用看到了工具结果
    assert client.seen[1][3]["content"] == "echo:hi"


def test_loop_stops_at_max_steps_after_a_tool_free_wrap_up(tmp_path):
    class AlwaysToolClient(ScriptedClient):
        def query(self, messages, tools=None, cancel=None):
            self.seen.append([dict(message) for message in messages])
            self.calls += 1
            self.last_tools = tools
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"call_{self.calls}", "type": "function",
                 "function": {"name": "echo", "arguments": '{"text": "x"}'}}]}

    client = AlwaysToolClient([])
    events = []
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)), max_steps=2)
    assert result["stop_reason"] == "max_steps"
    assert client.calls == 3  # 两次工具轮后只做一次不带工具的收尾调用
    assert client.last_tools is None
    assert any(kind == "wrap_up" for kind, _ in events)
    assert [kind for kind, _ in events][-1] == "done"


def test_steering_is_injected_at_turn_boundary(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3")
    store.create("s1", {"title": "t"})
    registry = echo_registry()

    def run_and_queue(args, ctx):
        store.queue("s1", "先看看参数校验")  # 用户在工具执行期间插话
        return "echo:a", {}

    registry._tools["echo"].run = run_and_queue
    client = ScriptedClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "a"}'}}]},
        {"role": "assistant", "content": "按插话完成了"},
    ])
    events = []
    agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "任务"}],
               client=client, tools=registry, ctx=workspace_ctx(tmp_path),
               on_event=lambda kind, data: events.append((kind, data)),
               steer_source=lambda: store.take_queued("s1"))
    # 第二轮模型调用前：工具结果之后、紧贴着注入用户插话
    assert client.seen[1][-1] == {"role": "user", "content": "先看看参数校验"}
    assert [data for kind, data in events if kind == "steer_applied"] == [{"text": "先看看参数校验"}]
    assert store.take_queued("s1") is None  # 队列被原子弹出，不会重复注入


def test_invalid_arguments_and_unknown_tools_become_self_correcting_feedback(tmp_path):
    registry = echo_registry()
    registry.register(Tool(name="boom", description="总是失败",
                           parameters={"type": "object", "properties": {}},
                           run=lambda args, ctx: (_ for _ in ()).throw(ValueError("boom 位置炸了"))))
    ctx = workspace_ctx(tmp_path)
    bad_json = registry.dispatch({"id": "c1", "function": {"name": "echo", "arguments": "{bad"}}, ctx)
    assert not bad_json["ok"] and "JSON" in bad_json["output"]
    unknown = registry.dispatch({"id": "c2", "function": {"name": "nope", "arguments": "{}"}}, ctx)
    assert not unknown["ok"] and "未知工具" in unknown["output"]
    tool_error = registry.dispatch({"id": "c3", "function": {"name": "boom", "arguments": "{}"}}, ctx)
    assert not tool_error["ok"] and "boom" in tool_error["output"]  # 工具异常变反馈不崩溃


def test_cancel_stops_between_tool_executions(tmp_path):
    registry = echo_registry()
    cancel = threading.Event()
    def run(args, ctx):
        cancel.set()  # 第一个工具执行期间用户按下停止
        return "echo:x", {}
    registry._tools["echo"].run = run
    events = []
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=ScriptedClient([
                            {"role": "assistant", "content": "", "tool_calls": [
                                {"id": "c1", "type": "function",
                                 "function": {"name": "echo", "arguments": '{"text": "x"}'}},
                                {"id": "c2", "type": "function",
                                 "function": {"name": "echo", "arguments": '{"text": "y"}'}}]}]),
                        tools=registry, ctx=ToolContext(workspace=tmp_path, cancel=cancel), cancel=cancel,
                        on_event=lambda kind, data: events.append((kind, data)))
    assert result["stop_reason"] == "cancelled"
    tool_results = [data for kind, data in events if kind == "tool_result"]
    assert len(tool_results) == 1  # 第二个工具不再执行


def test_cost_budget_stops_before_next_model_call(tmp_path):
    class BudgetClient(ScriptedClient):
        def query(self, messages, tools=None, cancel=None):
            message = super().query(messages, tools, cancel)
            self.cost_estimate = 5.0  # 第一次调用后开销超过预算
            return message

    client = BudgetClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "x"}'}}]},
    ])
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        max_cost=1.0)
    assert result["stop_reason"] == "max_cost"
    assert client.calls == 2  # 预算检查在下次模型调用之前；超支后只做一次收尾总结


def test_provider_error_is_an_honest_terminal(tmp_path):
    class BrokenClient(ScriptedClient):
        def query(self, messages, tools=None, cancel=None):
            raise ProviderError("模型接口返回 HTTP 401；未保存响应正文。")
    events = []
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=BrokenClient([]), tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)))
    assert result["stop_reason"] == "provider_error" and "401" in result["error"]
    assert [kind for kind, _ in events] == ["error"]


# ---- 批次 1：空回复重试 / 到上限收尾 / 400 紧急折叠 / 截断提示（A9–A12） ----

def make_step(index, output):
    return [
        {"role": "assistant", "content": f"第{index}步", "tool_calls": [
            {"id": f"c{index}", "type": "function",
             "function": {"name": "echo", "arguments": json.dumps({"text": f"step-{index}"})}}]},
        {"role": "tool", "tool_call_id": f"c{index}", "content": output},
    ]


def test_a9_empty_reply_retries_once_then_continues(tmp_path):
    client = ScriptedClient([{"role": "assistant", "content": "   "},
                             {"role": "assistant", "content": "这次有内容了"}])
    events = []
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)))
    assert result == {"stop_reason": "completed"}      # 重试后有内容则正常继续
    assert client.calls == 2
    empties = [data for kind, data in events if kind == "assistant_empty"]
    assert empties[0] == {"attempt": 1}
    assert events[-1] == ("done", {"stop_reason": "completed"})


def test_a9_empty_reply_twice_is_an_honest_terminal(tmp_path):
    client = ScriptedClient([{"role": "assistant", "content": ""}])  # 每次都回空
    events = []
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)))
    assert result == {"stop_reason": "empty_response"}
    assert client.calls == 2                            # 只重试一次
    empties = [data for kind, data in events if kind == "assistant_empty"]
    assert empties[0] == {"attempt": 1}
    assert events[-1] == ("done", {"stop_reason": "empty_response"})


def test_a9_cancelled_set_silences_the_empty_retry(tmp_path):
    cancel = threading.Event()

    class CancelOnEmpty(ScriptedClient):
        def query(self, messages, tools=None, cancel=None):
            message = super().query(messages, tools, cancel)
            cancel.set()
            return message

    client = CancelOnEmpty([{"role": "assistant", "content": ""}])
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        cancel=cancel)
    assert result["stop_reason"] == "cancelled"
    assert client.calls == 1                            # 取消已置位：不重试


def _tool_turn(call_id="c1", text="x"):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": "echo", "arguments": '{"text": "%s"}' % text}}]}


def test_a10_max_steps_wraps_up_with_a_tool_free_call(tmp_path):
    class ToolsRecorder(ScriptedClient):
        def __init__(self, turns):
            super().__init__(turns)
            self.tools_seen = []

        def query(self, messages, tools=None, cancel=None):
            self.tools_seen.append(tools is not None)
            return super().query(messages, tools, cancel)

    wrap_message = {"role": "assistant", "content": "已完成读取；未完成修改；建议先跑测试。",
                    "tool_calls": [{"id": "cx", "type": "function",
                                    "function": {"name": "echo", "arguments": '{"text": "late"}'}}]}
    client = ToolsRecorder([_tool_turn("c1"), _tool_turn("c2"), wrap_message])
    events = []
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
    result = agent_loop(messages=messages, client=client, tools=echo_registry(),
                        ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)), max_steps=2)
    assert result["stop_reason"] == "max_steps"
    assert client.calls == 3
    assert client.tools_seen == [True, True, False]     # 收尾调用不带工具
    wraps = [data for kind, data in events if kind == "wrap_up"]
    assert wraps and wraps[0]["reason"] == "max_steps" and "不要再调用工具" in wraps[0]["text"]
    kinds = [kind for kind, _ in events]
    assert kinds.count("tool_call") == 2                # 收尾返回的 tool_calls 没有执行
    assert events[-1] == ("done", {"stop_reason": "max_steps"})
    assert messages[-2] == {"role": "user", "content": wraps[0]["text"]}
    assert "已完成读取" in messages[-1]["content"]       # 总结留在消息序列里
    finals = [data.get("content") for kind, data in events
              if kind == "assistant_message" and data.get("content")]
    assert finals[-1].startswith("已完成读取")


def test_a11_http_400_triggers_emergency_fold_then_retry(tmp_path):
    class Http400ThenOk(ScriptedClient):
        def __init__(self, turns):
            super().__init__(turns)
            self.queries = 0

        def query(self, messages, tools=None, cancel=None):
            self.queries += 1
            self.seen.append([dict(m) for m in messages])
            if self.queries == 1:
                raise ProviderError("模型接口返回 HTTP 400；未保存响应正文。", status_code=400)
            return dict(self.turns[0])

    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "长任务"}]
    for index in range(4):
        messages += make_step(index, "x" * 200)
    client = Http400ThenOk([{"role": "assistant", "content": "收尾完成"}])
    events = []
    result = agent_loop(messages=messages, client=client, tools=echo_registry(),
                        ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)),
                        emergency_fold=lambda items: context.fold_history(items, keep_recent_turns=1))
    assert result == {"stop_reason": "completed"}       # 折叠后重试成功则正常继续
    assert client.queries == 2
    compacts = [data for kind, data in events if kind == "context_compact"]
    assert {"levels": ["emergency"], "folded_steps": 3, "reason": "http_400"} in compacts


def test_a11_http_400_with_no_fold_budget_fails_as_before(tmp_path):
    class Always400(ScriptedClient):
        def __init__(self):
            super().__init__([])
            self.queries = 0

        def query(self, messages, tools=None, cancel=None):
            self.queries += 1
            raise ProviderError("模型接口返回 HTTP 400；未保存响应正文。", status_code=400)

    client = Always400()
    events = []
    result = agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
                        client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
                        on_event=lambda kind, data: events.append((kind, data)),
                        emergency_fold=lambda items: context.fold_history(items, keep_recent_turns=1))
    assert result["stop_reason"] == "provider_error"    # 仍失败按原方式报错结束
    assert client.queries == 1                          # 没有可折的步（0 步）：不重试

    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
    for index in range(3):
        messages += make_step(index, "x" * 100)
    client2 = Always400()
    result2 = agent_loop(messages=messages, client=client2, tools=echo_registry(),
                         ctx=workspace_ctx(tmp_path),
                         on_event=lambda kind, data: events.append((kind, data)),
                         emergency_fold=lambda items: context.fold_history(items, keep_recent_turns=1))
    assert result2["stop_reason"] == "provider_error"
    assert client2.queries == 2                         # 折叠过一次（重试一次）后仍 400


def test_a11_non_400_provider_error_skips_emergency_fold(tmp_path):
    class Always401(ScriptedClient):
        def __init__(self):
            super().__init__([])
            self.queries = 0

        def query(self, messages, tools=None, cancel=None):
            self.queries += 1
            raise ProviderError("模型接口返回 HTTP 401；未保存响应正文。", status_code=401)

    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
    for index in range(3):
        messages += make_step(index, "x" * 100)
    client = Always401()
    result = agent_loop(messages=messages, client=client, tools=echo_registry(),
                        ctx=workspace_ctx(tmp_path), on_event=lambda kind, data: None,
                        emergency_fold=lambda items: context.fold_history(items, keep_recent_turns=1))
    assert result["stop_reason"] == "provider_error"
    assert client.queries == 1                          # 只有 400 才紧急折叠


def test_a12_truncated_bad_json_gets_split_hint(tmp_path):
    bad_call = {"role": "assistant", "content": "", "truncated": True, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "x"}}'}}]}
    client = ScriptedClient([bad_call, {"role": "assistant", "content": "改好了"}])
    events = []
    agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
               client=client, tools=echo_registry(), ctx=workspace_ctx(tmp_path),
               on_event=lambda kind, data: events.append((kind, data)))
    results = [data for kind, data in events if kind == "tool_result"]
    assert "把内容拆小" in results[0]["output"] and "分多次 edit" in results[0]["output"]
    assert results[0]["details"]["truncated"] is True
    assert "把内容拆小" in client.seen[1][-1]["content"]  # 回喂给模型的文本带同样提示


def test_a12_without_truncation_bad_json_keeps_original_feedback(tmp_path):
    bad_json = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "echo", "arguments": '{"text" "x"}'}}]}
    client = ScriptedClient([bad_json, {"role": "assistant", "content": "ok"}])
    registry = echo_registry()
    events = []
    agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
               client=client, tools=registry, ctx=workspace_ctx(tmp_path),
               on_event=lambda kind, data: events.append((kind, data)))
    results = [data for kind, data in events if kind == "tool_result"]
    assert "JSON" in results[0]["output"] and "拆小" not in results[0]["output"]
    assert "truncated" not in results[0]["details"]


# ---- ChatCompletionsClient：协议与传输（MockTransport，不打真实接口） ----

def make_client(handler, **kwargs):
    transport = httpx.MockTransport(handler)
    return ChatCompletionsClient(model="qwen-test", base_url="https://api.invalid/v1",
                                 api_key="test-key-never-public",
                                 client=httpx.Client(transport=transport), **kwargs)


def completion_body(content="", tool_calls=None, usage=None):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}], "usage": usage or {}}


def test_client_parses_native_tool_calls_and_accounts_usage():
    seen = {}
    def handler(request):
        seen["auth"] = request.headers["Authorization"]
        seen["tools"] = json.loads(request.content)["tools"]
        return httpx.Response(200, json=completion_body(
            content="先读文件", usage={"prompt_tokens": 100, "completion_tokens": 10,
                                       "prompt_tokens_details": {"cached_tokens": 40}}))
    client = make_client(handler)
    message = client.query([{"role": "user", "content": "读一下"}],
                           tools=[{"type": "function", "function": {"name": "read"}}])
    assert seen["auth"] == "Bearer test-key-never-public"
    assert seen["tools"][0]["function"]["name"] == "read"
    assert client.max_tokens == 8192                 # 输出上限默认 8192
    assert message["content"] == "先读文件"
    assert client.tokens == {"prompt": 100, "completion": 10}
    assert client.cached_tokens == 40
    # qwen 牌价：(100-40)*0.8/1e6 + 40*0.2/1e6 + 10*2.0/1e6 = 7.6e-05
    assert abs(client.cost_estimate - 7.6e-05) < 1e-9


def test_client_retries_retryable_status_then_succeeds():
    calls = {"n": 0}
    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="upstream")
        return httpx.Response(200, json=completion_body(content="ok"))
    client = make_client(handler)
    message = client.query([{"role": "user", "content": "hi"}])
    assert message["content"] == "ok" and calls["n"] == 2


def test_client_error_message_never_carries_provider_body():
    def handler(request):
        return httpx.Response(401, text="invalid key: test-key-never-public")
    client = make_client(handler)
    with pytest.raises(ProviderError) as error:
        client.query([{"role": "user", "content": "hi"}])
    assert "401" in str(error.value) and "test-key-never-public" not in str(error.value)
    assert error.value.status_code == 401            # HTTP 类失败带状态码


def test_provider_error_carries_status_code_and_transport_is_none():
    def bad_request(request):
        return httpx.Response(400, text="bad request")
    client = make_client(bad_request)
    with pytest.raises(ProviderError) as error:
        client.query([{"role": "user", "content": "hi"}])
    assert error.value.status_code == 400            # 循环的紧急折叠只认 400

    def broken(request):
        raise httpx.ConnectError("boom")
    transport_client = make_client(broken)
    with pytest.raises(ProviderError) as transport_error:
        transport_client.query([{"role": "user", "content": "hi"}])
    assert transport_error.value.status_code is None  # 传输类失败没有状态码


def test_client_records_finish_reason_and_truncation():
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "写到一半"},
                                                      "finish_reason": "length"}],
                                        "usage": {"prompt_tokens": 30, "completion_tokens": 8192}})
    client = make_client(handler)
    message = client.query([{"role": "user", "content": "写"}])
    assert client.last_finish_reason == "length"
    assert message["truncated"] is True              # 只给循环看的标记
    assert client.last_prompt_tokens == 30
    # 正常结束：没有 truncated 标记
    def stop_handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"},
                                                      "finish_reason": "stop"}], "usage": {}})
    stop_client = make_client(stop_handler)
    message = stop_client.query([{"role": "user", "content": "写"}])
    assert stop_client.last_finish_reason == "stop"
    assert "truncated" not in message
    assert stop_client.last_prompt_tokens is None     # 没给 usage 就是 None


def test_client_records_request_chars_and_streaming_finish_reason():
    seen = {}
    body = "".join([
        'data: {"choices":[{"delta":{"content":"部分"}}]}\n\n',
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n',
        'data: {"usage":{"prompt_tokens":11,"completion_tokens":4},"choices":[]}\n\n',
        'data: [DONE]\n\n',
    ]).encode()

    def handler(request):
        seen["messages"] = json.loads(request.content)["messages"]
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    client = make_client(handler, on_delta=lambda text, seq: None)  # 走流式路径
    messages = [{"role": "system", "content": "系统提示"}, {"role": "user", "content": "任务"}]
    client.query(messages)
    assert client.last_finish_reason == "length"      # 流式也取最后一个非空 finish_reason
    assert client.last_prompt_tokens == 11
    expected_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    assert client.last_prompt_chars == expected_chars
    assert seen["messages"] == messages


def test_settings_max_tokens_reads_env_with_floor(monkeypatch):
    monkeypatch.delenv("EASYCODE_MAX_TOKENS", raising=False)
    assert Settings().max_tokens == 8192              # 默认值从 4096 提到 8192
    monkeypatch.setenv("EASYCODE_MAX_TOKENS", "not-a-number")
    assert Settings().max_tokens == 8192              # 非法回退
    monkeypatch.setenv("EASYCODE_MAX_TOKENS", "2048")
    assert Settings().max_tokens == 2048
    monkeypatch.setenv("EASYCODE_MAX_TOKENS", "512")
    assert Settings().max_tokens == 1024              # 下限 1024


def test_client_streaming_assembles_text_and_tool_call_fragments():
    body = "".join([
        'data: {"choices":[{"delta":{"content":"分析中"}}]}\n\n',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_9","type":"function",'
        '"function":{"name":"read","arguments":"{\\"pa"}}]}}]}\n\n',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        '"function":{"arguments":"th\\":\\"a.py\\"}"}}]}}]}\n\n',
        'data: {"usage":{"prompt_tokens":7,"completion_tokens":3},"choices":[]}\n\n',
        'data: [DONE]\n\n',
    ]).encode()

    def handler(request):
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    deltas = []
    client = make_client(handler, on_delta=lambda text, seq: deltas.append((text, seq)))
    message = client.query([{"role": "user", "content": "hi"}])
    assert message["content"] == "分析中"
    assert message["tool_calls"][0]["id"] == "call_9"
    assert message["tool_calls"][0]["function"] == {"name": "read", "arguments": '{"path":"a.py"}'}
    assert deltas and "".join(text for text, _ in deltas if text) == "分析中"
    assert client.tokens == {"prompt": 7, "completion": 3}


def test_settings_use_easycode_keys_only(monkeypatch):
    monkeypatch.delenv("EASYCODE_MODEL", raising=False)
    monkeypatch.delenv("EASYCODE_BASE_URL", raising=False)
    monkeypatch.delenv("EASYCODE_API_KEY", raising=False)
    settings = Settings()
    assert not settings.model_ready  # 未配置即不可用，不再回退旧变量名
    monkeypatch.setenv("EASYCODE_MODEL", "easy-model")
    monkeypatch.setenv("EASYCODE_BASE_URL", "https://easy.invalid/v1")
    monkeypatch.setenv("EASYCODE_API_KEY", "easy-key")
    fresh = Settings()
    assert fresh.model == "easy-model" and fresh.model_ready
