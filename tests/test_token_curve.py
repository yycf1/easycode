"""P5：token 曲线脚本——逐轮上下文大小与 token 增量必须能追溯回事件流。

脚本本身不调模型：`context_stats` 给上下文大小，`usage` 给累计 token，两者做差就是
曲线。这样"压缩前后差多少"是实测出来的，而不是估出来的。
"""
import csv
import importlib.util
from pathlib import Path

from easycode.session import SessionStore

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("token_curve", ROOT / "scripts" / "token_curve.py")
token_curve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(token_curve)


def seed(store, session_id="s1"):
    store.create(session_id, {"title": "曲线用例", "task": "跑 3 轮"})
    for index, chars in enumerate((180000, 60000, 42000), start=1):
        store.event(session_id, "context_stats",
                    {"round": index, "chars": chars, "tokens_est": int(chars / 2.5), "seq": index})
        if index == 2:  # 压缩事件在真实事件流里紧跟在同轮 context_stats 之后
            store.event(session_id, "context_compact", {
                "levels": ["L1", "L3"], "folded_steps": 7, "tools_compressed": 3,
                "chars_before": 180000, "chars_after": 60000, "freed_chars": 120000})
        store.event(session_id, "usage", {"prompt": 1000 * index, "completion": 100 * index,
                                          "cached": 0, "cost": None, "calls": index})


def test_rows_are_per_round_deltas(tmp_path):
    store = SessionStore(tmp_path / "sessions.sqlite3")
    seed(store)
    rows = token_curve.load_rows(store, "s1")
    assert [row["round"] for row in rows] == [1, 2, 3]
    assert [row["context_chars"] for row in rows] == [180000, 60000, 42000]
    assert [row["prompt_tokens_delta"] for row in rows] == [1000, 1000, 1000]   # 累计差分成增量
    assert [row["cumulative_completion"] for row in rows] == [100, 200, 300]
    assert rows[1]["folded_steps"] == 7 and rows[1]["levels"] == "L1+L3"


def test_cli_writes_csv_and_reports_curve(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    store = SessionStore(tmp_path / "data" / "sessions.sqlite3")
    seed(store)
    out = tmp_path / "curve.csv"
    assert token_curve.main(["--session", "s1", "--out", str(out)]) == 0
    with out.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3
    assert set(token_curve.COLUMNS) <= set(rows[0])
    assert rows[2]["context_chars"] == "42000"
    printed = capsys.readouterr().out
    assert "首轮上下文 180000" in printed and "累计折叠 7 步" in printed


def test_load_rows_reads_all_events_beyond_single_page(tmp_path):
    """D7：1200 条事件（600 轮）必须全部进曲线——此前只看前 500 条会丢一半轮次。"""
    store = SessionStore(tmp_path / "sessions.sqlite3")
    store.create("s1", {"title": "长流", "task": "600 轮"})
    for index in range(1, 601):
        store.event("s1", "context_stats", {"round": index, "chars": 1000 * index,
                                            "tokens_est": 400 * index, "seq": index})
        store.event("s1", "usage", {"prompt": 10 * index, "completion": index,
                                    "cached": 0, "cost": None, "calls": index})
    assert len(store.events_all("s1")) == 1200

    rows = token_curve.load_rows(store, "s1")
    assert [row["round"] for row in rows] == list(range(1, 601))
    assert rows[-1]["context_chars"] == 600000          # 第 600 轮的上下文大小
    assert rows[-1]["cumulative_prompt"] == 6000        # 累计值一路差分到末轮
    assert rows[0]["prompt_tokens_delta"] == rows[-1]["prompt_tokens_delta"] == 10


def test_list_mode_and_empty_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "data"))
    store = SessionStore(tmp_path / "data" / "sessions.sqlite3")
    store.create("s2", {"title": "没跑过模型"})
    assert token_curve.main(["--list"]) == 0
    assert "s2" in capsys.readouterr().out
    assert token_curve.main(["--session", "s2", "--out", str(tmp_path / "x.csv")]) == 1
    assert "没有 context_stats" in capsys.readouterr().err
