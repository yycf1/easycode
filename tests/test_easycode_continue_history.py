"""批次 1b：续跑重建必须带上每一轮的用户指令，且消息序列对兼容端合法。

监督者实测坐实的缺陷：_rebuild_messages 只认 assistant_message / tool_result /
steer_applied，continue 每轮记下的 user_message 事件在下一轮重建时被丢掉——
第 3 轮起模型看不到上一轮用户说过什么。这里用脚本化模型客户端逐轮断言
模型实际收到的消息（D1–D5），并直接调 _distill 断言记忆提炼拿到全部事件（D7）。
"""
import json
import time

import pytest
from fastapi.testclient import TestClient

import easycode.context as context
import easycode.memory as memory
from easycode.api import create_app
from easycode.service import SessionService
from easycode.session import SessionStore
from easycode.settings import Settings


class RoundClient:
    """逐轮脚本化：seen 记录该实例每次模型调用收到的完整消息序列。"""

    instances = []
    round_no = 1  # 当前轮次：1 首轮，2/3/4… 续跑轮（测试里手动拨）

    def __init__(self, *, model, base_url, api_key, on_delta=None, max_tokens=0, temperature=0):
        self.on_delta = on_delta
        self.tokens = {"prompt": 5, "completion": 2}
        self.cached_tokens = 0
        self.cost_estimate = 0.001
        self.calls = 0
        self.seen = []
        RoundClient.instances.append(self)

    def query(self, messages, tools=None, cancel=None):
        self.calls += 1
        self.seen.append([dict(m) for m in messages])
        rounds = sum(1 for m in messages if m.get("role") == "tool")
        if rounds >= 1:
            return {"role": "assistant", "content": f"第{RoundClient.round_no}轮完成。"}
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{RoundClient.round_no}-{self.calls}", "type": "function",
             "function": {"name": "read", "arguments": json.dumps({"path": "a.txt"})}}]}


class ExplodingClient:
    """首轮模型直接不可用：一轮跑完不产生任何 assistant 消息。

    tokens/calls 等属性是 _execute 收尾必读的（服务层要落账），缺了工作线程会崩。"""

    instances = []

    def __init__(self, **kwargs):
        self.tokens = {"prompt": 0, "completion": 0}
        self.cached_tokens = 0
        self.cost_estimate = None
        self.calls = 0
        ExplodingClient.instances.append(self)

    def query(self, messages, tools=None, cancel=None):
        raise RuntimeError("模拟模型不可用")


def wait_terminal(testclient, session_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = testclient.get(f"/api/sessions/{session_id}").json()
        if session["status"] not in {"queued", "running", "waiting_approval"}:
            return session
        time.sleep(0.1)
    raise AssertionError("会话未在时限内到达终态")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "easycode-data"))
    monkeypatch.setenv("EASYCODE_MEMORY", "0")  # 这些用例断言调用序列，提炼另行直调覆盖
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", RoundClient)
    RoundClient.instances = []
    RoundClient.round_no = 1
    app = create_app()
    with TestClient(app) as testclient:
        testclient.workspace = str(workspace)
        yield testclient


def start_session(testclient, task="首轮任务"):
    created = testclient.post("/api/sessions", json={"cwd": testclient.workspace, "task": task,
                                                     "backend": "local", "tools": ["read"]}).json()
    assert wait_terminal(testclient, created["id"])["status"] == "completed"
    return created["id"]


def continue_round(testclient, session_id, text, round_no):
    RoundClient.round_no = round_no
    response = testclient.post(f"/api/sessions/{session_id}/continue", json={"text": text})
    assert response.status_code == 200
    assert wait_terminal(testclient, session_id)["status"] == "completed"


def user_contents(messages):
    return [m["content"] for m in messages if m["role"] == "user"]


def test_three_rounds_keep_every_user_instruction(client):
    """D1：第 3 轮模型收到的 user 消息依次是首轮任务、第二轮指令、第三轮指令，
    且前两轮助手的最终回复都在上下文里；整条序列过协议自检。"""
    session_id = start_session(client, "首轮任务")
    continue_round(client, session_id, "第二轮指令", 2)
    continue_round(client, session_id, "第三轮指令", 3)

    # 第 2 轮就能看到第 1 轮的完整来回
    second = RoundClient.instances[-2].seen[-1]
    assert user_contents(second) == ["首轮任务", "第二轮指令"]
    assert "第1轮完成。" in json.dumps(second, ensure_ascii=False)
    context.assert_protocol_valid(second)

    third = RoundClient.instances[-1].seen[-1]
    assert user_contents(third) == ["首轮任务", "第二轮指令", "第三轮指令"]
    assert "第1轮完成。" in json.dumps(third, ensure_ascii=False)
    assert "第2轮完成。" in json.dumps(third, ensure_ascii=False)
    context.assert_protocol_valid(third)

    # 事件流里每一轮指令都留了痕
    store = SessionStore(Settings().data_dir / "sessions.sqlite3")
    recorded = [e["data"]["text"] for e in store.events_all(session_id) if e["kind"] == "user_message"]
    assert recorded == ["第二轮指令", "第三轮指令"]


def test_first_round_first_call_stays_system_plus_task(client):
    """D2：首轮第一次模型调用仍然只有 system + 首轮任务两条，行为不变。"""
    start_session(client, "首轮任务")
    first_call = RoundClient.instances[0].seen[0]
    assert [m["role"] for m in first_call] == ["system", "user"]
    assert first_call[1]["content"] == "首轮任务"


def test_first_task_appears_once_across_four_rounds(client):
    """D3：续跑到第 4 轮，首轮任务在重建结果里仍只出现一次。"""
    session_id = start_session(client, "首轮任务")
    continue_round(client, session_id, "第二轮指令", 2)
    continue_round(client, session_id, "第三轮指令", 3)
    continue_round(client, session_id, "第四轮指令", 4)

    fourth = RoundClient.instances[-1].seen[-1]
    users = user_contents(fourth)
    assert users == ["首轮任务", "第二轮指令", "第三轮指令", "第四轮指令"]
    assert sum(1 for c in users if "首轮任务" in c) == 1
    context.assert_protocol_valid(fourth)


def test_consecutive_user_events_merge_into_one(client):
    """D4a：事件流里相邻的两条用户指令（中间没有助手回复）合并成一条。"""
    session_id = start_session(client, "首轮任务")
    store = SessionStore(Settings().data_dir / "sessions.sqlite3")
    store.event(session_id, "user_message", {"text": "指令甲"})
    store.event(session_id, "user_message", {"text": "指令乙"})
    continue_round(client, session_id, "指令丙", 2)

    seen = RoundClient.instances[-1].seen[-1]
    # 指令甲/乙在重建时相邻被合并；本轮指令又接在同一条 user 消息后面，一并合并
    assert user_contents(seen) == ["首轮任务", "指令甲\n\n指令乙\n\n指令丙"]
    context.assert_protocol_valid(seen)


def test_continue_after_round_without_assistant_reply_merges(client, monkeypatch):
    """D4b：某轮没产生任何助手回复就直接续跑——任务与新指令合并成一条 user 消息。"""
    import easycode.service as service_module
    monkeypatch.setattr(service_module, "ChatCompletionsClient", ExplodingClient)
    created = client.post("/api/sessions", json={"cwd": client.workspace, "task": "首轮任务",
                                                 "backend": "local", "tools": ["read"]}).json()
    session_id = created["id"]
    assert wait_terminal(client, session_id)["status"] == "error"
    monkeypatch.setattr(service_module, "ChatCompletionsClient", RoundClient)

    continue_round(client, session_id, "第二轮指令", 2)
    seen = RoundClient.instances[-1].seen[0]  # 该轮第一次调用（调工具之前）的上下文
    assert [m["role"] for m in seen] == ["system", "user"]
    assert seen[1]["content"] == "首轮任务\n\n第二轮指令"
    context.assert_protocol_valid(seen)


def test_rebuild_protocol_valid_with_unpaired_tool_calls(client):
    """D5：被中断会话的未配对 tool_calls 补占位结果后，重建序列整体过协议自检。"""
    session_id = start_session(client, "首轮任务")
    store = SessionStore(Settings().data_dir / "sessions.sqlite3")
    store.event(session_id, "assistant_message", {
        "content": "", "tool_calls": [
            {"id": "pair-1", "name": "read", "arguments": '{"path": "a.txt"}'},
            {"id": "orphan-2", "name": "read", "arguments": '{"path": "b.txt"}'}]})
    store.event(session_id, "tool_result", {"name": "read", "output": "hello\n", "details": {}})
    continue_round(client, session_id, "从中断处继续", 2)

    seen = RoundClient.instances[-1].seen[-1]
    context.assert_protocol_valid(seen)  # user 消息也不得插在未完成的 tool_calls 中间
    tool_ids = {m["tool_call_id"] for m in seen if m["role"] == "tool"}
    assert {"pair-1", "orphan-2"} <= tool_ids
    orphan = next(m for m in seen if m.get("tool_call_id") == "orphan-2")
    assert "中断" in orphan["content"]
    assert user_contents(seen) == ["首轮任务", "从中断处继续"]


def test_distill_receives_all_events_beyond_single_page(monkeypatch, tmp_path):
    """D7（提炼）：_distill 交给提炼器的事件是全会话事件，不受单页 500 条截断。"""
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    settings = Settings()
    service = SessionService(settings)
    try:
        store = service.store.store  # 底层 Store
        store.create("s-long", {"title": "长会话", "task": "提炼读全", "workspace": str(tmp_path)})
        # 600 条工具结果：既满足 worth_distilling，又把标记事件顶到第 500 条之外
        for index in range(600):
            store.event("s-long", "tool_result", {"name": "probe", "output": f"输出{index}"})
        store.event("s-long", "tool_result", {"name": "read", "output": "藏在第 601 条的标记"})

        captured = {}

        def fake_extract(client_, events, task, session_id=""):
            captured["events"] = events
            return []

        monkeypatch.setattr(memory, "extract", fake_extract)
        monkeypatch.setattr(memory, "worth_distilling", lambda events: True)
        service._distill("s-long")  # 直调，不经线程池

        assert "events" in captured
        events = captured["events"]
        assert len(events) == 601
        assert events[-1]["data"]["output"] == "藏在第 601 条的标记"
        assert sum(1 for e in events if e["kind"] == "tool_result") == 601
    finally:
        service.close()
