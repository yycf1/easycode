"""会话改动记录接线（P4）：service 快照编排 + API 改动面板数据链路的端到端契约。

模型客户端整体替换为 ScriptedClient（脚本化 write 工具调用，不调真实模型），
执行后端用 local；数据目录指向 tmp，与真实 .easycode 完全隔离。重点口径：

- 会话改了文件 → changes 接口能看到该文件与补丁内容（清单、单文件前后文本）；
- git 失败（模拟找不到 git）→ 会话照常 completed，无记录、无异常抛到调用方；
- 不改文件 → 空清单；
- 还原端点（上一轮已写）→ 单路径 / 全部 / 各类拒绝；
- 删除会话连快照目录一起清掉。
"""
import json
import shutil
import time

import pytest
from fastapi.testclient import TestClient

from easycode.api import create_app


class ScriptedClient:
    """脚本化模型：按本实例第几次调用在 script 里取下一步，用完给最终回答。

    按实例调用序号而不是消息里的 tool 条数取步骤：续跑轮重建的历史里带着上一轮
    的 tool 消息，按消息计数会错位；而每轮 _execute 都新建客户端实例，序号归零。
    """

    script = ()
    instances = []

    def __init__(self, *, model, base_url, api_key, on_delta=None, max_tokens=0, temperature=0):
        self.on_delta = on_delta
        self.max_tokens = max_tokens
        self.tokens = {"prompt": 5, "completion": 2}
        self.cached_tokens = 0
        self.cost_estimate = 0.001
        self.calls = 0
        ScriptedClient.instances.append(self)

    def query(self, messages, tools=None, cancel=None):
        self.calls += 1
        index = self.calls - 1  # 指向本次要取的步骤
        if index < len(self.script):
            name, args = self.script[index]
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{index}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}]}
        return {"role": "assistant", "content": "任务完成。"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "easycode-data"))
    monkeypatch.setenv("EASYCODE_MEMORY", "0")  # 提炼会额外发模型调用，本文件用不到
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(b"hello\n")  # 按字节写，避开 Windows 文本模式换行翻译
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", ScriptedClient)
    ScriptedClient.script = ()
    ScriptedClient.instances = []
    app = create_app()
    with TestClient(app) as testclient:
        testclient.workspace = str(workspace)
        testclient.workspace_path = workspace      # Path 版本，方便直接读工作区文件
        testclient.data_dir = tmp_path / "easycode-data"
        yield testclient


def wait_terminal(testclient, session_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = testclient.get(f"/api/sessions/{session_id}").json()
        if session["status"] not in {"queued", "running"}:
            return session
        time.sleep(0.1)
    raise AssertionError("会话未在时限内到达终态")


def start_session(testclient, script, task="把文件改一下"):
    ScriptedClient.script = tuple(script)
    created = testclient.post("/api/sessions", json={"cwd": testclient.workspace, "task": task,
                                                     "backend": "local", "tools": ["write"]})
    assert created.status_code == 201
    session = created.json()
    final = wait_terminal(testclient, session["id"])
    assert final["status"] == "completed"
    return session


# ---- 正常链路：清单 / 单文件内容与补丁 ------------------------------------------------

def test_modified_and_added_files_show_in_changes_with_patch(client):
    session = start_session(client, [
        ("write", {"path": "a.txt", "content": "改后第一行\n"}),
        ("write", {"path": "notes/new.txt", "content": " fresh\n"}),
    ])
    sid = session["id"]

    summary = client.get(f"/api/sessions/{sid}/changes")
    assert summary.status_code == 200
    body = summary.json()
    assert body["available"] is True and body["reason"] is None
    assert body["before"] and body["after"] and body["before"] != body["after"]
    assert body["count"] == 2 and body["total"] == 2 and body["truncated"] is False
    assert body["files"] == [{"path": "a.txt", "status": "modified"},
                             {"path": "notes/new.txt", "status": "added"}]
    # 持久化：事件流里有 changes_summary，且 count 一致
    events = client.get(f"/api/sessions/{sid}/events").json()
    summaries = [event for event in events if event["kind"] == "changes_summary"]
    assert len(summaries) == 1 and summaries[0]["data"]["count"] == 2
    assert summaries[0]["data"]["round"] == 1

    # 单文件：修改过的文件给前后文本与补丁
    detail = client.get(f"/api/sessions/{sid}/changes/file", params={"path": "a.txt"})
    assert detail.status_code == 200
    data = detail.json()
    assert data["status"] == "modified" and data["binary"] is False
    assert data["before_text"] == "hello\n" and data["after_text"] == "改后第一行\n"
    assert data["patch_truncated"] is False
    assert "--- a/a.txt" in data["patch"] and "+改后第一行" in data["patch"] and "-hello" in data["patch"]

    # 单文件：会话新建的文件改前一侧为 None
    added = client.get(f"/api/sessions/{sid}/changes/file", params={"path": "notes/new.txt"})
    assert added.status_code == 200
    added_data = added.json()
    assert added_data["status"] == "added" and added_data["before_text"] is None
    assert added_data["after_text"] == " fresh\n" and "+ fresh" in added_data["patch"]

    # 不在清单里的路径 404
    assert client.get(f"/api/sessions/{sid}/changes/file",
                      params={"path": "nope.txt"}).status_code == 404
    # 未知会话 404
    assert client.get("/api/sessions/deadbeef/changes").status_code == 404


def test_session_without_writes_yields_empty_changes(client):
    session = start_session(client, [], task="只看看，别改")
    sid = session["id"]
    body = client.get(f"/api/sessions/{sid}/changes").json()
    assert body["available"] is True
    assert body["count"] == 0 and body["total"] == 0 and body["files"] == []
    events = client.get(f"/api/sessions/{sid}/events").json()
    assert [event for event in events if event["kind"] == "changes_summary"][0]["data"]["count"] == 0


def test_continue_round_extends_same_session_record(client):
    """续跑沿用最初的「开始前」快照：清单覆盖整个会话（两轮的改动合在一起）。"""
    session = start_session(client, [("write", {"path": "a.txt", "content": "round1\n"})])
    sid = session["id"]
    ScriptedClient.script = (("write", {"path": "b.txt", "content": "round2\n"}),)
    continued = client.post(f"/api/sessions/{sid}/continue", json={"text": "再写一个 b.txt"})
    assert continued.status_code == 200
    assert wait_terminal(client, sid)["round"] == 2
    body = client.get(f"/api/sessions/{sid}/changes").json()
    assert body["available"] is True and body["count"] == 2
    assert body["files"] == [{"path": "a.txt", "status": "modified"},
                             {"path": "b.txt", "status": "added"}]
    summaries = [event for event in client.get(f"/api/sessions/{sid}/events").json()
                 if event["kind"] == "changes_summary"]
    assert [event["data"]["round"] for event in summaries] == [1, 2]


# ---- 降级：git 失败不影响会话 --------------------------------------------------------

def test_git_missing_session_still_completes_without_records(client, monkeypatch):
    """找不到 git（快照失败）时：会话照常 completed，无异常抛出，改动记录整体不可用。"""
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda name, **kwargs: None if name == "git" else real_which(name, **kwargs))
    session = start_session(client, [("write", {"path": "a.txt", "content": "还是改了\n"})])
    sid = session["id"]
    record = client.get(f"/api/sessions/{sid}").json()["changes"]
    assert record["before"] is None and record["after"] is None
    assert record["count"] is None and record["reason"] == "git_not_found"
    # 清单接口：可用 False、带原因，不抛 500
    body = client.get(f"/api/sessions/{sid}/changes")
    assert body.status_code == 200
    data = body.json()
    assert data["available"] is False and data["reason"] == "git_not_found"
    assert data["count"] is None and data["files"] == []
    # 文件内容接口 409（改动记录不可用），还原也 409
    assert client.get(f"/api/sessions/{sid}/changes/file",
                      params={"path": "a.txt"}).status_code == 409
    restore = client.post(f"/api/sessions/{sid}/changes/restore", json={"all": True})
    assert restore.status_code == 409 and "git_not_found" in restore.json()["detail"]
    # 工作区的改动本身真实发生了（只是没有记录）
    assert (client.workspace_path / "a.txt").read_bytes() == "还是改了\n".encode("utf-8")


# ---- 还原 -------------------------------------------------------------------------

def test_restore_single_path_deletes_added_file_keeps_other_changes(client):
    session = start_session(client, [
        ("write", {"path": "a.txt", "content": "被改\n"}),
        ("write", {"path": "notes/new.txt", "content": " fresh\n"}),
    ])
    sid = session["id"]
    restored = client.post(f"/api/sessions/{sid}/changes/restore", json={"paths": ["notes/new.txt"]})
    assert restored.status_code == 200
    assert restored.json()["count"] == 1
    assert not (client.workspace_path / "notes" / "new.txt").exists()
    assert (client.workspace_path / "a.txt").read_bytes() == "被改\n".encode("utf-8")
    # 会话数据同步：after 重拍、清单只剩 a.txt；事件流有 changes_restored
    body = client.get(f"/api/sessions/{sid}/changes").json()
    assert body["count"] == 1 and body["files"] == [{"path": "a.txt", "status": "modified"}]
    events = client.get(f"/api/sessions/{sid}/events").json()
    restored_events = [event for event in events if event["kind"] == "changes_restored"]
    assert restored_events and restored_events[0]["data"]["paths"] == ["notes/new.txt"]


def test_restore_all_returns_workspace_to_pre_session_state(client):
    session = start_session(client, [
        ("write", {"path": "a.txt", "content": "被改\n"}),
        ("write", {"path": "notes/new.txt", "content": " fresh\n"}),
    ])
    sid = session["id"]
    restored = client.post(f"/api/sessions/{sid}/changes/restore", json={"all": True})
    assert restored.status_code == 200
    body = restored.json()
    assert body["available"] is True and body["count"] == 0 and body["files"] == []
    assert (client.workspace_path / "a.txt").read_bytes() == b"hello\n"  # 逐字节回到会话前
    assert not (client.workspace_path / "notes").exists()


def test_restore_rejections(client):
    workspace_path = client.workspace_path
    session = start_session(client, [
        ("write", {"path": "a.txt", "content": "被改\n"}),
        ("write", {"path": "notes/new.txt", "content": " fresh\n"}),
    ])
    sid = session["id"]
    # 空请求体：既没给 paths 也没 all
    assert client.post(f"/api/sessions/{sid}/changes/restore", json={}).status_code == 400
    # 未知会话
    assert client.post("/api/sessions/deadbeef/changes/restore", json={"all": True}).status_code == 404
    # 逃出工作区的路径：模块拒绝（400），一个文件不动
    bad = client.post(f"/api/sessions/{sid}/changes/restore", json={"paths": ["../escape.txt"]})
    assert bad.status_code == 400 and "不合法" in bad.json()["detail"]
    assert (workspace_path / "notes" / "new.txt").exists()

    # 运行中的会话拒绝还原（409）：直接造一行 running 状态的会话
    from easycode.session import SessionStore
    store = SessionStore(client.data_dir / "sessions.sqlite3")
    store.create("manualrun", {"title": "t", "workspace": str(workspace_path), "round": 1})
    store.update("manualrun", status="running")
    running = client.post("/api/sessions/manualrun/changes/restore", json={"all": True})
    assert running.status_code == 409 and "还在运行" in running.json()["detail"]


# ---- 二进制文件与删除清理 ------------------------------------------------------------

def test_changes_file_endpoint_marks_binary(client):
    """二进制改动只给 binary 标记与补丁占位，不给文本。"""
    from easycode.changes import ChangeTracker
    from easycode.session import SessionStore
    workspace_path = client.workspace_path
    store = SessionStore(client.data_dir / "sessions.sqlite3")
    sid = "bincafe01"
    store.create(sid, {"title": "bin", "workspace": str(workspace_path), "round": 1})
    tracker = ChangeTracker(workspace_path, client.data_dir / "snapshots" / sid / "git")
    (workspace_path / "blob.dat").write_bytes(b"v1\x00\x01")
    before = tracker.snapshot("before")
    (workspace_path / "blob.dat").write_bytes(b"v2\x00\x02\x03")
    after = tracker.snapshot("after")
    assert before and after
    store.update(sid, status="completed",
                 changes={"before": before, "after": after, "count": 1, "reason": None})
    summary = client.get(f"/api/sessions/{sid}/changes").json()
    assert summary["available"] is True and summary["files"] == [
        {"path": "blob.dat", "status": "modified"}]
    detail = client.get(f"/api/sessions/{sid}/changes/file", params={"path": "blob.dat"})
    assert detail.status_code == 200
    data = detail.json()
    assert data["binary"] is True
    assert data["before_text"] is None and data["after_text"] is None
    assert "blob.dat" in data["patch"]  # git 的二进制占位行仍指向该文件


def test_delete_session_cleans_snapshot_dir(client):
    session = start_session(client, [("write", {"path": "a.txt", "content": "被改\n"})])
    sid = session["id"]
    snapshot_dir = client.data_dir / "snapshots" / sid
    assert snapshot_dir.exists()  # 快照仓库确实落在数据目录里
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    assert not snapshot_dir.exists()
    assert client.get(f"/api/sessions/{sid}/changes").status_code == 404
