"""写保护改为确认卡：命中只读名单不再一律直接拒写——有确认通道就先问用户。

- 工具级：直接构造 ToolContext，approve 用记录调用次数的假函数，逐条覆盖
  同意 / 拒绝 / 本轮免问 / 未命中不问 / 无通道照旧拒写；
- 服务级：照 test_policy.py「危险命令确认」的写法——脚本化模型客户端 +
  会话工作线程阻塞在 service._ask，测试线程轮到 approval_request 后调
  service.approve，覆盖 W1/W2/W3（超时）/W4（同路径只问一次）/W7（取消按拒绝）。
"""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from easycode.cli import terminal_approver
from easycode.settings import Settings
from easycode.tools import ToolContext
from easycode.tools.builtins import build_registry


def make_ctx(tmp_path, **kwargs):
    return ToolContext(workspace=tmp_path, cancel=threading.Event(), **kwargs)


def dispatch(registry, name, args, ctx):
    return registry.dispatch({"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}, ctx)


class Approver:
    """假确认通道：记录每次 (kind, detail)；answers 逐次消费，耗尽后按拒绝。"""

    def __init__(self, *answers):
        self.calls = []
        self.answers = list(answers)

    def __call__(self, kind, detail):
        self.calls.append((kind, detail))
        return self.answers.pop(0) if self.answers else False


# ---- 工具级 -----------------------------------------------------------------------

def test_write_to_protected_path_asks_then_writes_on_approval(tmp_path):
    """同意 → 写入；approved 记路径、denied 不记；确认请求带 kind=write 与路径。"""
    registry = build_registry()
    approve = Approver(True)
    ctx = make_ctx(tmp_path, approve=approve)
    result = dispatch(registry, "write", {"path": "tests/test_x.py", "content": "x = 1\n"}, ctx)
    assert result["ok"] is True
    assert (tmp_path / "tests" / "test_x.py").read_text(encoding="utf-8") == "x = 1\n"
    assert ctx.approved == ["tests/test_x.py"] and ctx.denied == []
    assert len(approve.calls) == 1
    kind, detail = approve.calls[0]
    assert kind == "write" and "tests/test_x.py" in detail and "默认只读" in detail


def test_write_refusal_keeps_file_intact_and_reports(tmp_path):
    """拒绝 → 文件一个字节不动；回喂含路径、「没有获得同意」与别原样重试；denied 记路径。"""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("old\n", encoding="utf-8")
    registry = build_registry()
    approve = Approver(False)
    ctx = make_ctx(tmp_path, approve=approve)
    result = dispatch(registry, "write", {"path": "tests/test_x.py", "content": "hacked\n"}, ctx)
    assert result["ok"] is False
    assert "tests/test_x.py" in result["output"] and "没有获得同意" in result["output"]
    assert "不要原样重试" in result["output"]
    assert (tmp_path / "tests" / "test_x.py").read_text(encoding="utf-8") == "old\n"
    assert ctx.denied == ["tests/test_x.py"] and ctx.approved == []


def test_same_path_asked_once_other_paths_asked_again(tmp_path):
    """同一路径第二次 write/edit 不再问（approve 总数 1 次）；不同路径各自询问。"""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("a = 1\n", encoding="utf-8")
    registry = build_registry()
    approve = Approver(True, True)
    ctx = make_ctx(tmp_path, approve=approve)
    assert dispatch(registry, "write", {"path": "tests/test_x.py", "content": "a = 2\n"}, ctx)["ok"] is True
    assert dispatch(registry, "edit", {"path": "tests/test_x.py", "old": "a = 2", "new": "a = 3"}, ctx)["ok"] is True
    assert len(approve.calls) == 1                       # 本轮已同意过这条路径：不再打扰
    assert dispatch(registry, "write", {"path": "pyproject.toml", "content": "[project]\n"}, ctx)["ok"] is True
    assert len(approve.calls) == 2                       # 不同路径：各自询问
    assert ctx.approved == ["tests/test_x.py", "pyproject.toml"]


def test_unprotected_path_never_asks(tmp_path):
    """未命中名单的路径（src/app.py）全程不调 approve。"""
    registry = build_registry()
    approve = Approver(True)
    ctx = make_ctx(tmp_path, approve=approve)
    result = dispatch(registry, "write", {"path": "src/app.py", "content": "print(1)\n"}, ctx)
    assert result["ok"] is True
    assert approve.calls == []


def test_no_approval_channel_still_refuses_directly(tmp_path):
    """ctx.approve is None（如命令行无交互）→ 保持原样直接拒写，文件未动。"""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("old\n", encoding="utf-8")
    registry = build_registry()
    ctx = make_ctx(tmp_path)
    result = dispatch(registry, "write", {"path": "tests/test_x.py", "content": "hacked\n"}, ctx)
    assert result["ok"] is False and "只读" in result["output"]
    assert (tmp_path / "tests" / "test_x.py").read_text(encoding="utf-8") == "old\n"
    assert ctx.denied == ["tests/test_x.py"] and ctx.approved == []


def test_terminal_approver_without_tty_refuses_and_wording_covers_writes(monkeypatch, capsys):
    """P4：无交互终端时 terminal_approver 按拒绝；写文件也走这条通道，文案不再只提「危险命令」。"""
    class _NoTty:
        def isatty(self):
            return False

    monkeypatch.setattr(sys, "stdin", _NoTty())
    assert terminal_approver("write", "tests/test_x.py：默认只读规则（测试/依赖声明/CI/密钥）") is False
    err = capsys.readouterr().err
    assert "需要确认的操作已拒绝" in err and "tests/test_x.py" in err
    assert "危险命令" not in err


def test_default_rule_detail_uses_rule_name_not_custom_wrapper(tmp_path):
    """默认名单命中时 policy 返回规则名：确认详情必须是「默认只读规则（…）」，
    不能再被 _rule_label 当成自定义模式包一层（回归：合并后规则名不在 DEFAULT_PROTECTED）。"""
    approve = Approver(True)
    ctx = make_ctx(tmp_path, approve=approve)
    result = dispatch(build_registry(), "write", {"path": "tests/test_x.py", "content": "x = 1\n"}, ctx)
    assert result["ok"] is True
    kind, detail = approve.calls[0]
    assert kind == "write" and "tests/test_x.py" in detail
    assert "默认只读规则（测试/依赖声明/CI/密钥）" in detail
    assert "自定义只读规则" not in detail


def test_custom_protected_list_detail_shows_hit_pattern(tmp_path):
    """自定义只读名单时，确认详情里给的是命中的模式而不是默认统称。"""
    approve = Approver(True)
    ctx = make_ctx(tmp_path, approve=approve, protected=("docs/**",))
    result = dispatch(build_registry(), "write", {"path": "docs/guide.md", "content": "# g\n"}, ctx)
    assert result["ok"] is True
    kind, detail = approve.calls[0]
    assert kind == "write" and "docs/guide.md" in detail and "docs/**" in detail


# ---- 服务级：脚本化模型 + 测试线程应答 ---------------------------------------------

class WriteClient:
    """脚本化模型：第一轮就对 tests/test_x.py 发起 write，之后收尾。"""
    instances = []

    def __init__(self, *, model, base_url, api_key, on_delta=None, **kwargs):
        self.on_delta = on_delta
        self.tokens = {"prompt": 3, "completion": 1}
        self.cached_tokens = 0
        self.cost_estimate = 0.0
        self.calls = 0
        WriteClient.instances.append(self)

    def query(self, messages, tools=None, cancel=None):
        self.calls += 1
        if any(message.get("role") == "tool" for message in messages):
            return {"role": "assistant", "content": "收到。"}
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": "write-1", "type": "function",
             "function": {"name": "write", "arguments": json.dumps(
                 {"path": "tests/test_x.py", "content": "x = 1\n"})}}]}

    def close(self):
        pass


class WriteTwiceClient(WriteClient):
    """脚本化模型：对同一条只读路径连续 write 两次（第二次内容不同），验证不再打扰用户。"""

    def query(self, messages, tools=None, cancel=None):
        self.calls += 1
        done = sum(1 for message in messages if message.get("role") == "tool")
        if done >= 2:
            return {"role": "assistant", "content": "收到。"}
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"write-{self.calls}", "type": "function",
             "function": {"name": "write", "arguments": json.dumps(
                 {"path": "tests/test_x.py",
                  "content": "first\n" if done == 0 else "final\n"})}}]}


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("EASYCODE_MEMORY", "0")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", WriteClient)
    from easycode.service import SessionService
    svc = SessionService(Settings())
    svc.workspace = str(workspace)
    yield svc
    svc.close()


def wait_event(svc, session_id, kind, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        hits = [event for event in svc.store.events(session_id) if event["kind"] == kind]
        if hits:
            return hits
        time.sleep(0.05)
    raise AssertionError(f"没有等到 {kind}")


def wait_terminal(svc, session_id, timeout=15):
    from easycode.service import ACTIVE_STATUS
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = svc.store.get(session_id)
        if session["status"] not in ACTIVE_STATUS:
            return session
        time.sleep(0.05)
    raise AssertionError("会话未在时限内到达终态")


def test_session_write_approval_then_writes(service):
    """W1：另一线程同意 → 文件写入；diff_summary.approved 含路径、denied 不含。"""
    created = service.start(cwd=service.workspace, task="写个测试", backend="local", tools=["write"])
    request = wait_event(service, created["id"], "approval_request")[0]["data"]
    assert request["kind"] == "write" and "tests/test_x.py" in request["detail"]
    assert service.store.get(created["id"])["status"] == "waiting_approval"
    service.approve(created["id"], request["request_id"], True)
    wait_terminal(service, created["id"])
    assert (Path(service.workspace) / "tests" / "test_x.py").read_text(encoding="utf-8") == "x = 1\n"
    result = wait_event(service, created["id"], "tool_result")[0]["data"]
    assert result["ok"] is True
    diff = wait_event(service, created["id"], "diff_summary")[0]["data"]
    assert "tests/test_x.py" in diff["approved"] and "tests/test_x.py" not in diff["denied"]


def test_session_approved_paths_not_marked_out_of_policy(service):
    """P2：用户同意写入的只读路径不进 diff_summary.out_of_policy（经同意不算越界）。"""
    created = service.start(cwd=service.workspace, task="写个测试", backend="local", tools=["write"])
    request = wait_event(service, created["id"], "approval_request")[0]["data"]
    service.approve(created["id"], request["request_id"], True)
    wait_terminal(service, created["id"])
    diff = wait_event(service, created["id"], "diff_summary")[0]["data"]
    assert diff["approved"] == ["tests/test_x.py"]
    assert "tests/test_x.py" not in diff["out_of_policy"]
    assert diff["out_of_policy"] == []


def test_session_write_denied_keeps_file_absent(service):
    """W2：拒绝 → 文件不存在；回喂含路径与「没有获得同意」；denied 记路径；按拒绝收尾到终态。"""
    created = service.start(cwd=service.workspace, task="写个测试", backend="local", tools=["write"])
    request = wait_event(service, created["id"], "approval_request")[0]["data"]
    service.approve(created["id"], request["request_id"], False)
    final = wait_terminal(service, created["id"])
    assert final["status"] in {"completed", "error", "cancelled", "interrupted"}
    assert not (Path(service.workspace) / "tests" / "test_x.py").exists()
    result = wait_event(service, created["id"], "tool_result")[0]["data"]
    assert result["ok"] is False
    assert "tests/test_x.py" in result["output"] and "没有获得同意" in result["output"]
    approval = wait_event(service, created["id"], "approval_result")[0]["data"]
    assert approval["approved"] is False and approval["reason"] == "denied"
    diff = wait_event(service, created["id"], "diff_summary")[0]["data"]
    assert "tests/test_x.py" in diff["denied"] and "tests/test_x.py" not in diff["approved"]


def test_session_write_approval_times_out_as_denial(tmp_path, monkeypatch):
    """W3：APPROVAL_TIMEOUT 调小、无人应答 → 等同拒绝（reason=timeout），文件未动。"""
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("EASYCODE_MEMORY", "0")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", WriteClient)
    monkeypatch.setattr("easycode.service.APPROVAL_TIMEOUT", 0.3)
    from easycode.service import SessionService
    svc = SessionService(Settings())   # 构造时读取调小后的超时
    try:
        created = svc.start(cwd=str(workspace), task="写个测试", backend="local", tools=["write"])
        wait_event(svc, created["id"], "approval_request")
        assert svc.store.get(created["id"])["status"] == "waiting_approval"
        wait_terminal(svc, created["id"])
        assert not (workspace / "tests" / "test_x.py").exists()
        approval = wait_event(svc, created["id"], "approval_result")[0]["data"]
        assert approval["approved"] is False and approval["reason"] == "timeout"
        diff = wait_event(svc, created["id"], "diff_summary")[0]["data"]
        assert "tests/test_x.py" in diff["denied"] and "tests/test_x.py" not in diff["approved"]
    finally:
        svc.close()


def test_session_second_write_same_path_not_asked_again(service, monkeypatch):
    """W4（服务级）：同一路径第二次写入不再弹确认——整场确认请求只有 1 条。"""
    monkeypatch.setattr("easycode.service.ChatCompletionsClient", WriteTwiceClient)
    created = service.start(cwd=service.workspace, task="写两次", backend="local", tools=["write"])
    request = wait_event(service, created["id"], "approval_request")[0]["data"]
    service.approve(created["id"], request["request_id"], True)
    wait_terminal(service, created["id"])
    events = service.store.events(created["id"])
    assert len([event for event in events if event["kind"] == "approval_request"]) == 1
    writes = [event for event in events
              if event["kind"] == "tool_result" and event["data"].get("ok")]
    assert len(writes) == 2
    assert (Path(service.workspace) / "tests" / "test_x.py").read_text(encoding="utf-8") == "final\n"
    diff = wait_event(service, created["id"], "diff_summary")[0]["data"]
    assert diff["approved"] == ["tests/test_x.py"]


def test_session_cancel_resolves_pending_write_approval_as_denied(service):
    """W7：用户点「取消会话」时，等待中的写确认按拒绝收尾，文件未动。"""
    created = service.start(cwd=service.workspace, task="写个测试", backend="local", tools=["write"])
    wait_event(service, created["id"], "approval_request")
    service.cancel(created["id"])
    wait_terminal(service, created["id"])
    approval = wait_event(service, created["id"], "approval_result")[0]["data"]
    assert approval["approved"] is False and approval["reason"] == "denied"
    assert not (Path(service.workspace) / "tests" / "test_x.py").exists()
    diff = wait_event(service, created["id"], "diff_summary")[0]["data"]
    assert "tests/test_x.py" in diff["denied"] and "tests/test_x.py" not in diff["approved"]
