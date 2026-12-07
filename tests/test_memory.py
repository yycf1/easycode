"""EasyCode P2：会话记忆沉淀——条目解析、去重覆盖与归档、召回排序、空召回不注入。

记忆是加法：提炼失败必须静默，召回为空必须一个字都不加进系统提示。
"""
import json
import time

import pytest
from fastapi.testclient import TestClient

from easycode.memory import Entry, MemoryStore, extract, parse_entries, summary_view, worth_distilling
from easycode.prompt import system_prompt


def make_store(tmp_path):
    return MemoryStore(tmp_path / "memory-root")


def sample_entry(title="统一后端选择", action="在 runners.make_runner 里集中判断，调用方只传名字", conclusion="只改一处"):
    return Entry(title=title, scene="新增执行后端", action=action, conclusion=conclusion, evidence="s1#12")


def test_entry_roundtrip_and_parse(tmp_path):
    store = make_store(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert store.append(workspace, [sample_entry()], session_id="s1")["added"] == 1
    path = store.project_path(workspace)
    text = path.read_text(encoding="utf-8")
    assert "## 统一后端选择" in text and "- 做法：" in text and "- 证据：s1#12" in text
    loaded = store.load(workspace)
    assert len(loaded) == 1 and loaded[0].action.startswith("在 runners.make_runner")
    assert loaded[0].key == sample_entry().key          # 解析回来的键必须一致（否则去重失效）


def test_same_key_overwrites_and_archives(tmp_path):
    store = make_store(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = sample_entry(conclusion="第一版结论")
    store.append(workspace, [first], session_id="s1")
    second = sample_entry(conclusion="第二版结论")
    result = store.append(workspace, [second], session_id="s2")
    assert result == {"added": 0, "replaced": 1, "archived": 1}
    entries = store.load(workspace)
    assert len(entries) == 1 and entries[0].conclusion == "第二版结论"
    archive = store.archive_path(store.project_path(workspace))
    assert "第一版结论" in archive.read_text(encoding="utf-8")   # 旧条目进归档，不是直接销毁


def test_two_layers_and_project_overrides_global(tmp_path):
    store = make_store(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store.append(workspace, [Entry(title="通用经验", action="全局层做法", scope="global")], session_id="g")
    store.append(workspace, [sample_entry()], session_id="p")
    assert store.global_path().is_file() and store.project_path(workspace).is_file()
    titles = {entry.title for entry in store.load(workspace)}
    assert {"通用经验", "统一后端选择"} <= titles

    project_copy = sample_entry(conclusion="项目层覆盖")
    project_copy.scope = "project"
    store.append(workspace, [project_copy], session_id="p2")
    merged = [entry for entry in store.load(workspace) if entry.key == project_copy.key]
    assert len(merged) == 1 and merged[0].conclusion == "项目层覆盖"


def test_recall_ranks_by_overlap_and_respects_caps(tmp_path):
    store = make_store(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store.append(workspace, [
        sample_entry("沙箱命令超时", "把单条命令 timeout 调小并只跑受影响的那一个用例"),
        Entry(title="前端主题切换", action="localStorage 存三态主题，data-theme 切换"),
        Entry(title="无关条目", action="完全无关的内容"),
    ], session_id="s1")
    hits = store.recall(workspace, "跑测试时命令超时了怎么办", k=2)
    assert hits and hits[0].title == "沙箱命令超时"
    assert len(hits) <= 2
    assert all(len(hit.prompt_line()) > 0 for hit in hits)
    assert store.recall_log and store.recall_log[0]["entries"] == len(hits)
    # 空召回：任务里没有一个字命中，就一条都不给
    assert store.recall(workspace, "xyzzz") == []


def test_prompt_block_is_absent_when_nothing_recalled(tmp_path):
    (tmp_path / "ws").mkdir()
    plain = system_prompt(tmp_path / "ws")
    assert "相关记忆" not in plain
    with_memory = system_prompt(tmp_path / "ws", None, [sample_entry()])
    assert "相关记忆" in with_memory and "统一后端选择" in with_memory
    assert "s1#12" in with_memory                       # 带来源，方便回溯


def test_extract_parses_json_and_survives_garbage(tmp_path):
    class FakeClient:
        def __init__(self, content):
            self.content = content
            self.seen = []

        def query(self, messages, tools=None, cancel=None):
            self.seen.append(messages)
            return {"role": "assistant", "content": self.content}

    events = [{"kind": "assistant_message", "data": {"content": "改完跑 pytest 通过了"}},
              {"kind": "tool_result", "data": {"name": "bash", "ok": True, "details": {"exit_code": 0}}},
              {"kind": "tool_result", "data": {"name": "read", "ok": True, "details": {}}}]
    payload = "```json\n" + json.dumps([
        {"title": "先读再改", "scene": "改陌生仓库", "action": "先 read 入口文件再 edit", "conclusion": "少走弯路"},
        {"title": "缺做法字段这条要丢掉"},
    ], ensure_ascii=False) + "\n```"
    entries = extract(FakeClient(payload), events, "改代码", session_id="s9")
    assert [entry.title for entry in entries] == ["先读再改"]
    assert entries[0].evidence == "s9#~"
    # 模型乱说话 / 抛异常都不该炸，也不该产出脏条目
    assert parse_entries("我觉得没什么可总结的") == []
    assert parse_entries("[{bad json") == []

    class BoomClient:
        def query(self, messages, tools=None, cancel=None):
            raise RuntimeError("上游 502")

    assert extract(BoomClient(), events, "改代码") == []
    assert extract(FakeClient("[]"), [], "空事件") == []          # 没有摘要就不调用模型


def test_worth_distilling_needs_real_tool_rounds():
    assert worth_distilling([{"kind": "tool_result"}, {"kind": "tool_result"}]) is True
    assert worth_distilling([{"kind": "assistant_message"}, {"kind": "tool_result"}]) is False


def test_summary_view_is_a_digest_not_a_transcript():
    events = [{"kind": "assistant_message", "data": {"content": "长" * 2000}},
              {"kind": "tool_result", "data": {"name": "bash", "ok": False, "details": {"exit_code": 1}}},
              {"kind": "message_delta", "data": {"text": "流式增量不进摘要"}}]
    view = summary_view(events)
    assert len(view) < 800 and "exit=1" in view and "流式增量" not in view


# ---- 服务级：终态自动提炼 + 下次任务召回注入 --------------------------------------


class DistillClient:
    """脚本化模型：正常回合调 read，提炼回合返回 JSON 经验。"""

    instances = []
    memory_enabled = True

    def __init__(self, *, model, base_url, api_key, on_delta=None, **kwargs):
        self.on_delta = on_delta
        self.tokens = {"prompt": 3, "completion": 1}
        self.cached_tokens = 0
        self.cost_estimate = 0.0
        self.calls = 0
        DistillClient.instances.append(self)

    def query(self, messages, tools=None, cancel=None):
        self.calls += 1
        if tools is None:  # 提炼调用不带工具
            return {"role": "assistant", "content": json.dumps([{
                "title": "先读入口再改", "scene": "改陌生仓库", "action": "先 read main.py 确认调用链再 edit",
                "conclusion": "省一轮返工", "scope": "project"}], ensure_ascii=False)}
        rounds = sum(1 for message in messages if message.get("role") == "tool")
        if rounds >= 2:
            return {"role": "assistant", "content": "已经改好并验证。"}
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{self.calls}", "type": "function",
             "function": {"name": "read", "arguments": json.dumps({"path": "a.txt"})}}]}

    def close(self):
        pass


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("EASYCODE_MEMORY", raising=False)   # 保持默认开启
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", DistillClient)
    DistillClient.instances = []
    from easycode.api import create_app
    app = create_app()
    with TestClient(app) as testclient:
        testclient.workspace = str(workspace)
        yield testclient


def wait_terminal(testclient, session_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = testclient.get(f"/api/sessions/{session_id}").json()
        if session["status"] not in {"queued", "running", "waiting_approval"}:
            return session
        time.sleep(0.1)
    raise AssertionError("会话未在时限内到达终态")


def wait_event(testclient, session_id, kind, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        events = testclient.get(f"/api/sessions/{session_id}/events").json()
        hit = [event for event in events if event["kind"] == kind]
        if hit:
            return hit
        time.sleep(0.1)
    raise AssertionError(f"没有等到 {kind} 事件")


def test_finished_session_distills_memory_and_next_task_recalls_it(app_client):
    created = app_client.post("/api/sessions", json={
        "cwd": app_client.workspace, "task": "改 a.txt 的读取逻辑",
        "backend": "local", "tools": ["read"]}).json()
    assert wait_terminal(app_client, created["id"])["status"] == "completed"
    extracted = wait_event(app_client, created["id"], "memory_extracted")
    assert extracted[0]["data"]["added"] == 1
    memory_file = app_client.workspace + "/.easycode/memory.md"
    with open(memory_file, encoding="utf-8") as handle:
        assert "先读入口再改" in handle.read()

    # 第二个同类任务：系统提示里应该出现召回的记忆（memory_recalled 事件可观测）
    second = app_client.post("/api/sessions", json={
        "cwd": app_client.workspace, "task": "再改一次 a.txt 的读取逻辑",
        "backend": "local", "tools": ["read"]}).json()
    wait_terminal(app_client, second["id"])
    recalled = wait_event(app_client, second["id"], "memory_recalled")
    assert recalled[0]["data"]["entries"] >= 1
    assert "先读入口再改" in recalled[0]["data"]["titles"]
