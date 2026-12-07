"""token 曲线导出（P5）：从会话事件流里把"每轮上下文多大 / 花了多少 token"导成 CSV。

为什么读事件流而不是重跑任务：真实数字必须来自真实运行。会话跑完就躺在
sessions.sqlite3 里，`context_stats` 记字符数、`usage` 记累计 token，两者做差就是
逐轮曲线——不花一分钱，也不用重新调模型。

用法：
    uv run python scripts/token_curve.py --session 3f2a1c9d7b6e4a01 --out curve.csv
    uv run python scripts/token_curve.py --list              # 看最近会话
    uv run python scripts/token_curve.py --session <id> --json   # 给别的脚本消费
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from easycode.session import SessionStore  # noqa: E402
from easycode.settings import Settings  # noqa: E402

COLUMNS = ["round", "context_chars", "context_tokens_est", "prompt_tokens_delta",
           "completion_tokens_delta", "cumulative_prompt", "cumulative_completion",
           "folded_steps", "tools_compressed", "levels"]


def _blank(index: int) -> dict:
    return {"round": index, "context_chars": 0, "context_tokens_est": 0,
            "prompt_tokens_delta": 0, "completion_tokens_delta": 0,
            "cumulative_prompt": 0, "cumulative_completion": 0,
            "folded_steps": 0, "tools_compressed": 0, "levels": ""}


def load_rows(store: SessionStore, session_id: str) -> list[dict]:
    """按轮次对齐两类事件：context_stats（上下文大小）与 usage（累计 token）。

    `context_compact` 紧跟在同一轮的 `context_stats` 之后（loop 里的发射顺序），
    所以按"最近一轮"归属，而不是猜轮号。
    """
    rows: dict[int, dict] = {}
    previous_prompt = previous_completion = 0
    usage_seen = 0
    current_round = 1
    for event in store.events_all(session_id):
        data = event["data"]
        if event["kind"] == "context_stats":
            current_round = int(data.get("round") or current_round)
            row = rows.setdefault(current_round, _blank(current_round))
            row["context_chars"] = data.get("chars", 0)
            row["context_tokens_est"] = data.get("tokens_est", 0)
        elif event["kind"] == "context_compact":
            row = rows.setdefault(current_round, _blank(current_round))
            row["folded_steps"] = data.get("folded_steps", 0)
            row["tools_compressed"] = data.get("tools_compressed", 0)
            row["levels"] = "+".join(data.get("levels") or [])
        elif event["kind"] == "usage":
            usage_seen += 1
            row = rows.setdefault(usage_seen, _blank(usage_seen))
            prompt, completion = int(data.get("prompt") or 0), int(data.get("completion") or 0)
            row["prompt_tokens_delta"] = prompt - previous_prompt
            row["completion_tokens_delta"] = completion - previous_completion
            row["cumulative_prompt"] = prompt
            row["cumulative_completion"] = completion
            previous_prompt, previous_completion = prompt, completion
    return [rows[index] for index in sorted(rows)]


def write_csv(rows: list[dict], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把一次会话的逐轮上下文/token 导出成 CSV")
    parser.add_argument("--session", help="会话 id")
    parser.add_argument("--out", default="token_curve.csv", help="输出 CSV 路径")
    parser.add_argument("--list", action="store_true", help="列出最近会话")
    parser.add_argument("--json", action="store_true", help="不写 CSV，直接打印 JSON")
    parser.add_argument("--data-dir", default=None, help="覆盖 EASYCODE_DATA_DIR")
    args = parser.parse_args(argv)

    if args.data_dir:
        os.environ["EASYCODE_DATA_DIR"] = args.data_dir
    data_dir = Settings().data_dir
    store = SessionStore(data_dir / "sessions.sqlite3")

    if args.list or not args.session:
        for session in store.list()[:20]:
            print(f"{session['id']}  {session['status']:<12}  {session.get('title', '')[:60]}")
        if not args.session:
            print("\n用法：--session <id> --out curve.csv", file=sys.stderr)
            return 0 if args.list else 2

    rows = load_rows(store, args.session)
    if not rows:
        print(f"会话 {args.session} 没有 context_stats / usage 事件（可能是旧版本或模型未调用）。", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    target = write_csv(rows, Path(args.out))
    first, last = rows[0], rows[-1]
    peak = max(row["context_chars"] for row in rows)
    print(f"已写入 {target}（{len(rows)} 轮）")
    print(f"首轮上下文 {first['context_chars']} 字符 → 末轮 {last['context_chars']} 字符，峰值 {peak}")
    folded = sum(row["folded_steps"] for row in rows)
    print(f"累计折叠 {folded} 步；累计 prompt {last['cumulative_prompt']} tok / completion {last['cumulative_completion']} tok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
