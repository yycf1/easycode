"""EasyCode T6：工作台补强——tool_call 前置事件、details 增强、模型设置 API、目录选择端点。"""
import json

import pytest
from fastapi.testclient import TestClient

from easycode.api import create_app
from easycode.core.loop import agent_loop
from easycode.tools import Tool, ToolContext
from easycode.tools.builtins import build_registry

from test_easycode_core import ScriptedClient


def test_loop_emits_tool_call_before_execution(tmp_path):
    events = []
    client = ScriptedClient([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "x"}'}}]},
        {"role": "assistant", "content": "done"},
    ])
    registry = build_registry({"read"})
    registry.register(_echo_tool())
    agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
               client=client, tools=registry, ctx=ToolContext(workspace=tmp_path),
               on_event=lambda kind, data: events.append((kind, data)))
    kinds = [kind for kind, _ in events]
    assert kinds.index("tool_call") < kinds.index("tool_result")
    call_event = [data for kind, data in events if kind == "tool_call"][0]
    assert call_event == {"id": "c1", "name": "echo", "arguments": '{"text": "x"}'}


def _echo_tool():
    from easycode.tools import Tool
    return Tool(name="echo", description="回显",
                parameters={"type": "object", "properties": {"text": {"type": "string"}}},
                run=lambda args, ctx: (f"echo:{args.get('text', '')}", {}))


def test_edit_details_carry_old_new_for_diff(tmp_path):
    (tmp_path / "code.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    registry = build_registry()
    result = registry.dispatch({"id": "c1", "function": {"name": "edit", "arguments":
        json.dumps({"path": "code.py", "old": "return 1", "new": "return 2"})}},
        ToolContext(workspace=tmp_path))
    assert result["ok"]
    assert result["details"]["old"] == "return 1" and result["details"]["new"] == "return 2"


def test_write_details_carry_before_snapshot(tmp_path):
    (tmp_path / "f.txt").write_text("line1\nline2\n", encoding="utf-8")
    registry = build_registry()
    result = registry.dispatch({"id": "c1", "function": {"name": "write", "arguments":
        json.dumps({"path": "f.txt", "content": "new\ncontent\n"})}}, ToolContext(workspace=tmp_path))
    details = result["details"]
    assert details["created"] is False
    assert details["before_lines"] == 2 and details["before_head"] == "line1\nline2"
    fresh = registry.dispatch({"id": "c2", "function": {"name": "write", "arguments":
        json.dumps({"path": "g.txt", "content": "x"})}}, ToolContext(workspace=tmp_path))
    assert fresh["details"]["created"] and fresh["details"]["before_lines"] == 0


def test_bash_details_carry_output_limited(tmp_path, monkeypatch):
    class FakeRunner:
        name = "local"
        def run_command(self, workspace, command, timeout, *, cancel=None, image=None):
            return {"exit_code": 0, "seconds": 0.1, "timed_out": False, "cancelled": False,
                    "output_limited": True, "stdout": "out", "stderr": "", "command": command}
    registry = build_registry({"bash"})
    result = registry.dispatch({"id": "c1", "function": {"name": "bash", "arguments":
        json.dumps({"command": "echo hi"})}}, ToolContext(workspace=tmp_path, runner=FakeRunner()))
    assert result["ok"] and result["details"]["output_limited"] is True


# ---- 模型设置 API ----

@pytest.fixture
def model_client(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("EASYCODE_ENV_PATH", str(tmp_path / ".env"))
    # 隔离真实 .env 的影响：EASYCODE_* 置空；
    # monkeypatch 注册过的键在 PUT 的 apply_to_process 改写后也会被还原。
    for key in ("EASYCODE_MODEL", "EASYCODE_BASE_URL", "EASYCODE_API_KEY"):
        monkeypatch.setenv(key, "")
    app = create_app()
    with TestClient(app) as testclient:
        yield testclient


def test_model_settings_roundtrip_and_masking(model_client):
    assert model_client.get("/api/model").json()["configured"] is False
    saved = model_client.put("/api/model", json={
        "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1/",
        "api_key": "test-key-never-public"}).json()
    assert saved["configured"] is True and saved["provider"] == "deepseek"
    assert "test-key-never-public" not in json.dumps(saved)
    assert saved["api_key_masked"].startswith("***")
    # 留空 api_key 表示沿用已保存密钥
    updated = model_client.put("/api/model", json={
        "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1"}).json()
    assert updated["configured"] is True and updated["api_key_masked"]
    from easycode.model_config import read_env_config
    values = read_env_config(_env_path(model_client))
    assert values["EASYCODE_MODEL"] == "deepseek-chat"
    assert "test-key-never-public" in values["EASYCODE_API_KEY"]  # 留空未覆盖密钥
    providers = model_client.get("/api/providers").json()["items"]
    assert {p["id"] for p in providers} >= {"deepseek", "dashscope", "custom"}


def _env_path(testclient):
    from easycode.settings import Settings
    return Settings().env_path


def test_model_test_connection_reports_by_status_only(model_client, monkeypatch):
    recorded = {}
    def fake_test(base_url, api_key, model, *, client=None, timeout=12):
        recorded.update({"base_url": base_url, "api_key": api_key, "model": model})
        return {"ok": False, "message": "密钥无效或未授权（HTTP 401）。", "latency_ms": 5}
    monkeypatch.setattr("easycode.model_config.test_connection", fake_test)
    response = model_client.post("/api/model/test", json={
        "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1",
        "api_key": "test-key-never-public"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False and "401" in body["message"]
    assert recorded == {"base_url": "https://api.deepseek.com/v1",
                        "api_key": "test-key-never-public", "model": "deepseek-chat"}


def test_put_model_requires_a_key_when_none_saved(model_client):
    response = model_client.put("/api/model", json={
        "model": "m", "base_url": "https://api.invalid/v1", "api_key": ""})
    assert response.status_code == 400 and "API Key" in response.json()["detail"]


def test_pick_directory_reports_platform_limitation(model_client, monkeypatch):
    from easycode import directory_picker
    def fake_choose(initial):
        raise RuntimeError("当前平台暂不支持系统目录选择，可手动填写路径。")
    monkeypatch.setattr(directory_picker, "choose_directory", fake_choose)
    response = model_client.post("/api/pick-directory", json={"initial": ""})
    assert response.status_code in {400, 501}
    assert "目录选择" in response.json()["detail"]


def test_registry_blocks_consecutive_identical_calls(tmp_path):
    """「连续相同调用 5 次」规则保留；用每次输出不同的工具，避开「相同结果」护栏。"""
    registry = build_registry({"read"})
    counter = {"n": 0}

    def ticking(args, ctx):
        counter["n"] += 1
        return f"tick {counter['n']}", {"n": counter["n"]}

    registry.register(Tool(name="tick", description="每次结果不同",
                           parameters={"type": "object", "properties": {}}, run=ticking))
    ctx = ToolContext(workspace=tmp_path)
    call = {"id": "c", "function": {"name": "tick", "arguments": "{}"}}
    for _ in range(4):
        assert registry.dispatch(call, ctx)["ok"]
    blocked = registry.dispatch(call, ctx)
    assert not blocked["ok"] and "重复相同调用" in blocked["output"]
    # 中间插入不同动作后计数重置，原调用恢复可执行
    registry.dispatch({"id": "c2", "function": {"name": "tick", "arguments": '{"x": 1}'}}, ctx)
    assert registry.dispatch(call, ctx)["ok"]


def test_a14_third_identical_result_within_recent_calls_is_blocked(tmp_path):
    """最近 12 次内同一调用第 3 次拿到完全相同的结果才拦；中间文件改过就不拦。"""
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("other\n", encoding="utf-8")
    registry = build_registry({"read"})
    ctx = ToolContext(workspace=tmp_path)
    call = {"id": "c", "function": {"name": "read", "arguments": '{"path": "note.txt"}'}}
    assert registry.dispatch(call, ctx)["ok"]
    assert registry.dispatch(call, ctx)["ok"]            # 相同结果第 2 次：放行
    (tmp_path / "note.txt").write_text("changed\n", encoding="utf-8")
    third = registry.dispatch(call, ctx)
    assert third["ok"] and "changed" in third["output"]  # 文件被改过：结果不同，不拦
    assert registry.dispatch(call, ctx)["ok"]            # 相同结果第 2 次：放行
    # 插入一次别的调用，重置「连续相同」计数，让第 3 次相同结果轮到新规则来拦
    registry.dispatch({"id": "c9", "function": {"name": "read",
                                                "arguments": '{"path": "other.txt"}'}}, ctx)
    blocked = registry.dispatch(call, ctx)
    assert not blocked["ok"] and "完全相同的结果" in blocked["output"]
    assert blocked["details"]["error"] == "repeated_call"


def test_a14_window_slides_after_twelve_other_calls(tmp_path):
    """相同结果的历史被 12 次其它调用挤出窗口后，同一调用重新计数。"""
    (tmp_path / "note.txt").write_text("hello\n", encoding="utf-8")
    registry = build_registry({"read"})
    ctx = ToolContext(workspace=tmp_path)
    same = {"id": "c", "function": {"name": "read", "arguments": '{"path": "note.txt"}'}}
    assert registry.dispatch(same, ctx)["ok"]
    assert registry.dispatch(same, ctx)["ok"]
    for index in range(12):  # 12 次别的调用把前面两条挤出窗口
        (tmp_path / f"other{index}.txt").write_text(f"content {index}\n", encoding="utf-8")
        other = {"id": f"o{index}", "function": {"name": "read",
                                                 "arguments": json.dumps({"path": f"other{index}.txt"})}}
        assert registry.dispatch(other, ctx)["ok"]
    assert registry.dispatch(same, ctx)["ok"]            # 旧的同结果历史已滑出窗口


def test_system_prompt_includes_shell_hint_by_backend(tmp_path, monkeypatch):
    """本地提示跟随实际解析到的 shell；用 monkeypatch 固定解析结果，不依赖本机是否装了 Git。"""
    import os
    from easycode import runners
    from easycode.prompt import system_prompt, shell_hint
    docker = system_prompt(tmp_path, "docker")
    assert "/workspace" in docker and "加固容器" in docker
    assert shell_hint(None) == ""  # 未指定后端不给提示
    if os.name != "nt":
        assert "POSIX" in system_prompt(tmp_path, "local")
        return
    monkeypatch.setattr(runners, "local_shell", lambda: "C:/Git/bin/bash.exe")
    local_bash = system_prompt(tmp_path, "local")
    assert "Git Bash" in local_bash and "POSIX" in local_bash
    monkeypatch.setattr(runners, "local_shell", lambda: None)
    local = system_prompt(tmp_path, "local")
    assert "cmd" in local and "无需 cd" in local
