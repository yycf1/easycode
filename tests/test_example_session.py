"""示例会话：包内文件合法且已匿名化，导入端点建会话行 + 原序事件，example 标记在。

示例文件是随包分发的真实录制（已把本机路径换成中性占位），导入后走普通会话的
一切出口：侧栏列表、删除、导出；改动记录没有快照，清单接口给 available=false。
"""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import easycode.api as api_module
from easycode.api import create_app

EXAMPLE_PATH = Path(api_module.WEB_DIR) / "examples" / "demo-session.jsonl"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "easycode-data"))
    monkeypatch.setenv("EASYCODE_MEMORY", "0")
    app = create_app()
    with TestClient(app) as testclient:
        yield testclient


def example_lines():
    raw = EXAMPLE_PATH.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
    return raw, lines


def test_packaged_file_exists_and_is_valid_protocol():
    """包文件在、格式合法：首行会话元数据，事件行齐 kind/created/data，末行终态。"""
    assert EXAMPLE_PATH.exists(), "示例会话文件必须随包分发"
    _, lines = example_lines()
    assert len(lines) >= 10, "几十条事件的会话才像样"
    assert lines[0]["kind"] == "session"
    meta = lines[0]["data"]
    assert meta["status"] == "completed" and meta["round"] == 1
    assert sorted(meta["tools"]) == ["bash", "edit", "read", "write"]
    for entry in lines[1:]:
        assert set(entry) == {"kind", "created", "data"}, "事件行固定三键（导出格式）"
        assert isinstance(entry["created"], float) and entry["created"] > 0
    assert lines[-1]["kind"] == "done" and lines[-1]["data"]["stop_reason"] == "completed"
    kinds = {entry["kind"] for entry in lines[1:]}
    assert {"assistant_message", "tool_call", "tool_result", "usage"} <= kinds
    # 时间戳严格递增：回放的用时/节奏靠它
    created = [entry["created"] for entry in lines[1:]]
    assert created == sorted(created)
    print(f"case1 包文件 {EXAMPLE_PATH.name}：1 行会话元数据 + {len(lines) - 1} 行事件 —— 通过")


def test_packaged_file_anonymized():
    """匿名化：没有盘符路径、用户名、链接、内网地址；模型名与费用数据保留（亮点）。"""
    raw, lines = example_lines()
    assert not re.search(r"[A-Za-z]:\\\\", raw), "JSON 转义的盘符路径不许出现"
    assert not re.search(r"[A-Za-z]:[\\/]", raw.replace("\\\\", "\\")), "盘符路径不许出现"
    assert "86166" not in raw and "Users" not in raw
    assert "://" not in raw, "任何 URL（供应商地址/内网服务）都不许出现"
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", raw), "IP 地址不许出现"
    assert lines[0]["data"]["workspace"] == "demo", "工作区已换成中性占位名"
    assert lines[0]["data"]["model"] and lines[0]["data"]["cost"] is not None
    print("case2 匿名化：盘符路径/用户名/链接/IP 全零命中，模型名与费用保留 —— 通过")


def test_import_creates_completed_session_with_all_events(client):
    """导入：201 + 终态 completed + example 标记 + 事件数与包文件一致、顺序一致。"""
    _, lines = example_lines()
    response = client.post("/api/sessions/example")
    assert response.status_code == 201
    session = response.json()
    assert session["status"] == "completed"
    assert session["example"] is True
    assert session["title"].startswith("示例 · ")
    assert session["task"] == lines[0]["data"]["task"]
    assert session["workspace"] == api_module.EXAMPLE_WORKSPACE
    assert session["model"] == lines[0]["data"]["model"]
    assert session["cost"] == lines[0]["data"]["cost"]
    assert session["changes"]["reason"] == "example"

    events = client.get(f"/api/sessions/{session['id']}/events").json()
    assert len(events) == len(lines) - 1
    assert [event["kind"] for event in events] == [entry["kind"] for entry in lines[1:]]
    # 原时间戳保留（结果卡的用时按事件时刻差算），id 是新分配的严格递增
    assert [event["created"] for event in events] == [entry["created"] for entry in lines[1:]]
    ids = [event["id"] for event in events]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    print(f"case3 导入：completed + example 标记，{len(events)} 条事件原序原时刻 —— 通过")


def test_import_lists_in_sidebar_no_dedup_and_deletes_normally(client):
    """侧栏可见；不防重导入（两份不同 id）；删除照常；改动清单正常降级。"""
    _, lines = example_lines()
    first = client.post("/api/sessions/example").json()
    second = client.post("/api/sessions/example").json()
    assert first["id"] != second["id"]

    listed = client.get("/api/sessions").json()
    matches = [item for item in listed if item["id"] in (first["id"], second["id"])]
    assert len(matches) == 2
    assert all(item["example"] and item["title"].startswith("示例 · ") for item in matches)

    # 改动记录：没有快照，清单接口给 available=false（前端按不可用降级显示）
    summary = client.get(f"/api/sessions/{first['id']}/changes").json()
    assert summary["available"] is False and summary["reason"] == "example"

    # 导出照常：首行会话元数据 + 恰好全部事件
    exported = client.get(f"/api/sessions/{second['id']}/export")
    assert exported.status_code == 200
    out_lines = [json.loads(line) for line in exported.text.strip().splitlines()]
    assert out_lines[0]["kind"] == "session" and out_lines[0]["data"]["example"] is True
    assert len(out_lines) == len(lines)

    # 删除照常
    assert client.delete(f"/api/sessions/{first['id']}").json() == {"deleted": True}
    assert client.get(f"/api/sessions/{first['id']}").status_code == 404
    remaining = client.get("/api/sessions").json()
    assert [item["id"] for item in remaining] == [second["id"]]
    print("case4 侧栏可见 / 双份并存 / 改动清单降级 / 导出与删除照常 —— 通过")
