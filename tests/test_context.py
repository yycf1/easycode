"""EasyCode P1：分层上下文压缩（L1 单条输出 / L2 同轮多结果 / L3 历史步折叠）。

红线两条：折叠只按整步进行（工具消息与 tool_calls 必须同生同死），以及每次压缩
结果都要过 assert_protocol_valid——坏协议发给模型就是 400，省下的 token 毫无意义。
"""
import json

import pytest

from easycode.context import (assert_protocol_valid, char_count, compact, compress_tool_output,
                              estimate_tokens, fold_history)
from easycode.core.loop import agent_loop
from easycode.tools import Registry, Tool, ToolContext


def make_step(index, output):
    return [
        {"role": "assistant", "content": f"第{index}步：先看看日志",
         "tool_calls": [{"id": f"c{index}", "type": "function",
                         "function": {"name": "bash", "arguments": json.dumps({"command": f"run {index}"})}}]},
        {"role": "tool", "tool_call_id": f"c{index}", "content": output},
    ]


def long_output(lines=200, size=40):
    body = [f"line {i:>4} " + "y" * size for i in range(lines)]
    body[lines // 2] = "E   AssertionError: expected 3, got 4"
    return "\n".join(body)


def test_l1_keeps_head_tail_and_key_lines(tmp_path):
    text = long_output()
    compressed, changed = compress_tool_output(text)
    assert changed and len(compressed) <= 4000
    assert compressed.splitlines()[0].startswith("line    0")          # 头部保留
    assert "line  199" in compressed                                   # 尾部保留
    assert "AssertionError" in compressed                              # 中段关键行被抽出来
    assert "中段省略" in compressed and "line  150" not in compressed   # 其余丢掉并标注

    short, changed = compress_tool_output("exit 0\nhello")
    assert changed is False and short == "exit 0\nhello"                 # 没超限就一动不动


def test_l2_squeezes_multi_tool_turn_with_exit_summary():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "任务"},
                {"role": "assistant", "content": "并行看三处",
                 "tool_calls": [{"id": f"c{i}", "type": "function",
                                 "function": {"name": "read", "arguments": "{}"}} for i in range(3)]}]
    messages += [{"role": "tool", "tool_call_id": f"c{i}",
                  "content": f"exit {i}\n" + "z" * 3000} for i in range(3)]
    compacted, stats = compact(messages, budget=10 ** 6, keep_recent_turns=3)
    tools = [message for message in compacted if message["role"] == "tool"]
    assert "L2" in stats["levels"]
    assert all(len(message["content"]) <= 460 for message in tools)
    assert tools[0]["content"].startswith("[本轮 3 个工具：")
    assert "exit 0" in tools[0]["content"] and "exit 2" in tools[0]["content"]  # 退出码汇总
    assert_protocol_valid(compacted)


def test_l3_folds_whole_steps_and_keeps_recent():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "长任务"}]
    for index in range(8):
        messages += make_step(index, f"exit 0\n结果 {index}")
    folded, stats = compact(messages, budget=10 ** 9, keep_recent_turns=3)
    assert stats["folded_steps"] == 5 and "L3" in stats["levels"]
    assert_protocol_valid(folded)
    # 系统提示与用户任务永不折叠
    assert folded[0] == {"role": "system", "content": "s"}
    assert folded[1] == {"role": "user", "content": "长任务"}
    # 折叠处变成一条不带 tool_calls 的 assistant 文本
    summary = folded[2]
    assert summary["role"] == "assistant" and "tool_calls" not in summary
    assert summary["content"].startswith("（历史已折叠") and "步骤1" in summary["content"]
    # 最近 3 步原样保留（含工具结果原文）
    kept_tools = [message["content"] for message in folded if message["role"] == "tool"]
    assert kept_tools == [f"exit 0\n结果 {index}" for index in (5, 6, 7)]


def test_protocol_validator_catches_the_two_ways_to_break_it():
    good = [{"role": "user", "content": "t"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    assert assert_protocol_valid(good) is True

    orphan_tool = [{"role": "user", "content": "t"}, {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    missing_result = [good[0], good[1]]
    split_by_user = [good[0], good[1], {"role": "user", "content": "插话"}]
    wrong_id = [good[0], good[1], {"role": "tool", "tool_call_id": "c9", "content": "ok"}]
    for broken in (orphan_tool, missing_result, split_by_user, wrong_id):
        with pytest.raises(ValueError):
            assert_protocol_valid(broken)


def test_compact_does_not_mutate_input_and_is_idempotent():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
    for index in range(6):
        messages += make_step(index, "x" * 9000)
    snapshot = json.dumps(messages, ensure_ascii=False)
    compacted, stats = compact(messages, budget=20000, keep_recent_turns=2)
    assert json.dumps(messages, ensure_ascii=False) == snapshot      # 原文零改动
    assert stats["chars_after"] < stats["chars_before"] and stats["freed_chars"] > 0
    again, second = compact(compacted, budget=20000, keep_recent_turns=2)
    assert_protocol_valid(again)
    assert second["folded_steps"] == 0 or char_count(again) <= char_count(compacted)


def test_thirty_step_task_stays_bounded():
    """README 里那组数字：30 步、每步 6k 工具输出，压缩前后字符数。"""
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "跑 30 步"}]
    for index in range(30):
        messages += make_step(index, long_output(lines=120, size=48))
    before = char_count(messages)
    worst = 0
    for _ in range(3):  # 每轮都压一次，模拟真实循环
        messages, stats = compact(messages, budget=16000, keep_recent_turns=3)
        worst = max(worst, char_count(messages))
        assert_protocol_valid(messages)
    assert before > 150000                      # 未压缩是十几万字符量级
    assert worst < 40000                        # 压完稳定在四万以内（预算 16000 token ≈ 4 万字符）
    assert estimate_tokens(messages) < 20000


def test_fold_history_leaves_unfolded_when_nothing_to_fold():
    messages = [{"role": "user", "content": "t"}] + make_step(0, "ok")
    folded, count = fold_history(messages, keep_recent_turns=3)
    assert count == 0 and folded == messages


class RecordingClient:
    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0
        self.seen = []
        self.tokens = {"prompt": 0, "completion": 0}
        self.cached_tokens = 0
        self.cost_estimate = None

    def query(self, messages, tools=None, cancel=None):
        self.seen.append(list(messages))
        turn = dict(self.turns[min(self.calls, len(self.turns) - 1)])
        self.calls += 1
        return turn


def echo_registry():
    registry = Registry()
    registry.register(Tool(name="echo", description="回显",
                           parameters={"type": "object", "properties": {"text": {"type": "string"}}},
                           run=lambda args, ctx: ("x" * 6000, {})))
    return registry


def test_loop_applies_compactor_and_reports_events(tmp_path):
    turns = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": f"c{i}", "type": "function", "function": {"name": "echo", "arguments": '{"text": "x"}'}}]}
        for i in range(6)]
    turns.append({"role": "assistant", "content": "完成"})
    client = RecordingClient(turns)
    events = []
    agent_loop(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "t"}],
               client=client, tools=echo_registry(),
               ctx=ToolContext(workspace=tmp_path), on_event=lambda kind, data: events.append((kind, data)),
               compactor=lambda messages: compact(messages, budget=8000, keep_recent_turns=1))
    kinds = [kind for kind, _ in events]
    assert "context_stats" in kinds and "context_compact" in kinds
    compacts = [data for kind, data in events if kind == "context_compact"]
    assert compacts and compacts[-1]["folded_steps"] > 0
    # 后续模型调用看到的是压缩后的上下文（折叠摘要出现在提示里）
    last_prompt = "\n".join(str(message.get("content") or "") for message in client.seen[-1])
    assert "（历史已折叠" in last_prompt
    assert_protocol_valid(client.seen[-1])
