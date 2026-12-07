"""批次 1b D6：1200 条事件的会话——events_all 读全、导出恰好全量、
events 单页/游标翻页语义不变、跨页的 tool_result 进得了续跑重建。"""
import json
import time

import pytest
from fastapi.testclient import TestClient

import easycode.context as context
from easycode.api import create_app
from easycode.session import SessionStore
from easycode.settings import Settings


class SingleShotClient:
    """一次调用即完成，事件条数留给注入；seen 记录每次调用收到的消息。"""

    instances = []

    def __init__(self, *, model, base_url, api_key, on_delta=None, max_tokens=0, temperature=0):
        self.on_delta = on_delta
        self.tokens = {"prompt": 5, "completion": 2}
        self.cached_tokens = 0
        self.cost_estimate = 0.001
        self.calls = 0
        self.seen = []
        SingleShotClient.instances.append(self)

    def query(self, messages, tools=None, cancel=None):
        self.calls += 1
        self.seen.append([dict(m) for m in messages])
        return {"role": "assistant", "content": "完成。"}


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
    monkeypatch.setenv("EASYCODE_MEMORY", "0")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", SingleShotClient)
    SingleShotClient.instances = []
    app = create_app()
    with TestClient(app) as testclient:
        testclient.workspace = str(workspace)
        yield testclient


def test_1200_events_readall_export_paging_and_rebuild(client):
    created = client.post("/api/sessions", json={"cwd": client.workspace, "task": "长会话",
                                                 "backend": "local", "tools": ["read"]}).json()
    session_id = created["id"]
    assert wait_terminal(client, session_id)["status"] == "completed"

    store = SessionStore(Settings().data_dir / "sessions.sqlite3")
    before = len(store.events_all(session_id))
    # 灌到恰好 1200 条：末尾留一对"迟到的"tool 调用/结果（都落在第 500 条之外）
    for index in range(1198 - before):
        store.event(session_id, "probe", {"index": index})
    store.event(session_id, "assistant_message", {
        "content": "", "tool_calls": [{"id": "late-1", "name": "read",
                                       "arguments": '{"path": "a.txt"}'}]})
    store.event(session_id, "tool_result",
                {"name": "read", "output": "迟到的工具结果", "details": {}})
    assert len(store.events_all(session_id)) == 1200

    # events_all：全部 1200 条、id 严格递增且无重复
    everything = store.events_all(session_id)
    ids = [e["id"] for e in everything]
    assert ids == sorted(ids) and len(set(ids)) == 1200

    # events 单页语义不变：默认 500 条；游标翻页取 501–1000、1001–1200
    page1 = client.get(f"/api/sessions/{session_id}/events").json()
    assert [e["id"] for e in page1] == list(range(1, 501))
    page2 = client.get(f"/api/sessions/{session_id}/events?after=500").json()
    assert [e["id"] for e in page2] == list(range(501, 1001))
    page3 = client.get(f"/api/sessions/{session_id}/events?after=1000").json()
    assert [e["id"] for e in page3] == list(range(1001, 1201))

    # 导出：首行会话元数据 + 恰好 1200 行事件（此前最多 500 行）
    response = client.get(f"/api/sessions/{session_id}/export")
    assert response.status_code == 200
    lines = [json.loads(line) for line in response.text.strip().splitlines()]
    assert len(lines) == 1201
    assert lines[0]["kind"] == "session" and lines[0]["data"]["task"] == "长会话"
    assert sum(1 for line in lines[1:] if line["kind"] == "probe") == 1198 - before
    assert lines[-1]["data"]["output"] == "迟到的工具结果"

    # 第 500 条之后的 tool_result 出现在续跑重建的上下文里，且序列过协议自检
    response = client.post(f"/api/sessions/{session_id}/continue", json={"text": "接着做"})
    assert response.status_code == 200
    assert wait_terminal(client, session_id)["status"] == "completed"
    seen = SingleShotClient.instances[-1].seen[0]
    assert any("迟到的工具结果" in m["content"] for m in seen if m["role"] == "tool")
    assert seen[-1] == {"role": "user", "content": "接着做"}
    context.assert_protocol_valid(seen)
