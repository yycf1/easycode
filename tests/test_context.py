"""EasyCode P1：分层上下文压缩（L1 单条输出 / L2 同轮多结果 / L3 历史步折叠）。

红线两条：折叠只按整步进行（工具消息与 tool_calls 必须同生同死），以及每次压缩
结果都要过 assert_protocol_valid——坏协议发给模型就是 400，省下的 token 毫无意义。
预算是唯一触发条件：预算内什么都不做；超预算才逐层压，且最新一步永不压。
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
    messages += make_step(9, "x" * 50)  # 再补一步，让并行读的轮次成为"旧步"（最新一步不压）
    compacted, stats = compact(messages, budget=2000, keep_recent_turns=3)
    tools = [message for message in compacted if message["role"] == "tool"]
    assert "L2" in stats["levels"]
    assert all(len(message["content"]) <= 700 for message in tools[:-1])
    assert tools[0]["content"].startswith("[本轮 3 个工具：")
    assert "exit 0" in tools[0]["content"] and "exit 2" in tools[0]["content"]  # 退出码汇总
    assert_protocol_valid(compacted)


def test_l3_folds_whole_steps_and_keeps_recent():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "长任务"}]
    for index in range(8):
        messages += make_step(index, f"exit 0\n结果 {index}\n" + "x" * 1000)
    folded, stats = compact(messages, budget=1500, keep_recent_turns=3)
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
    assert kept_tools == [f"exit 0\n结果 {index}\n" + "x" * 1000 for index in (5, 6, 7)]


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
               compactor=lambda messages: compact(messages, budget=2000, keep_recent_turns=1))
    kinds = [kind for kind, _ in events]
    assert "context_stats" in kinds and "context_compact" in kinds
    compacts = [data for kind, data in events if kind == "context_compact"]
    assert any(data["folded_steps"] > 0 for data in compacts)
    # context_stats 带折算比例与真实用量（这个脚本客户端没有真实用量 → None）
    stats_events = [data for kind, data in events if kind == "context_stats"]
    assert stats_events[0]["chars_per_token"] == 2.5
    assert stats_events[0]["real_prompt_tokens"] is None
    # 后续模型调用看到的是压缩后的上下文（折叠摘要出现在提示里）
    last_prompt = "\n".join(str(message.get("content") or "") for message in client.seen[-1])
    assert "（历史已折叠" in last_prompt
    assert_protocol_valid(client.seen[-1])


# ---- 批次 1：预算触发 / 最新一步不压 / 摘要带参数 / 真实用量折算（A1–A8） ----

def leads():
    """每次调用返回新的开头两条（system + user）；返回新列表，防测试间串扰。"""
    return [{"role": "system", "content": "s"}, {"role": "user", "content": "任务"}]


def read_step(index, path="src/app.py", offset=1, limit=200, output="ok"):
    return [
        {"role": "assistant", "content": f"第{index}步", "tool_calls": [
            {"id": f"c{index}", "type": "function",
             "function": {"name": "read", "arguments": json.dumps(
                 {"path": path, "offset": offset, "limit": limit})}}]},
        {"role": "tool", "tool_call_id": f"c{index}", "content": output},
    ]


def test_a1_within_budget_first_read_is_whole():
    """A1：预算内，150 行约 12.5KB 的 read 结果第一次就完整可见。"""
    text = long_output(lines=150, size=80)          # ≈ 13.3K 字符 ≈ 5.3K 估算 token
    assert 12000 <= len(text) <= 14000
    messages = leads() + read_step(0, output=text)
    compacted, stats = compact(messages, budget=16000)
    assert stats["levels"] == []
    assert stats["folded_steps"] == 0
    tool = next(message for message in compacted if message["role"] == "tool")
    assert tool["content"] == text                  # 一行没动、一字没截
    assert char_count(compacted) == char_count(messages)


def test_a2_seven_small_steps_within_budget_not_folded():
    """A2：预算内，7 步、每步 300 字符不折叠，步数不再是触发条件。"""
    messages = leads()
    for index in range(7):
        messages += make_step(index, "x" * 300)
    compacted, stats = compact(messages, budget=16000, keep_recent_turns=3)
    assert stats["levels"] == []
    assert stats["folded_steps"] == 0
    assert char_count(compacted) == char_count(messages)


def test_a3_parallel_reads_within_budget_kept_whole():
    """A3：预算内，一轮并行读 3 个文件（各约 1500 字符）原样保留。"""
    outputs = ["exit 0\n" + chr(ord("a") + index) * 1500 for index in range(3)]
    messages = leads() + [
        {"role": "assistant", "content": "并行读三个", "tool_calls": [
            {"id": f"c{i}", "type": "function",
             "function": {"name": "read", "arguments": json.dumps({"path": f"f{i}.txt"})}}
            for i in range(3)]}]
    messages += [{"role": "tool", "tool_call_id": f"c{i}", "content": outputs[i]}
                 for i in range(3)]
    compacted, stats = compact(messages, budget=16000)
    assert stats["levels"] == []
    tools = [message["content"] for message in compacted if message["role"] == "tool"]
    assert tools == outputs


def test_a4_thirty_steps_over_budget_stays_bounded():
    """A4：30 步 × 约 6KB、预算 16000：整体压一次仍有界，协议自检通过。"""
    messages = leads()
    for index in range(30):
        messages += make_step(index, long_output(lines=120, size=48))
    assert char_count(messages) > 150000
    compacted, stats = compact(messages, budget=16000)
    assert stats["levels"], "超预算必须实际压缩"
    assert char_count(compacted) < 40000
    assert estimate_tokens(compacted) < 20000
    assert_protocol_valid(compacted)


def test_a5_budget_8000_yields_clearly_less_than_32000():
    """A5：同一份 30 步输入，预算 8000 的结果明显小于预算 32000。"""
    messages = leads()
    for index in range(30):
        messages += make_step(index, long_output(lines=120, size=48))
    small, _ = compact(messages, budget=8000)
    large, _ = compact(messages, budget=32000)
    assert char_count(small) < char_count(large) / 1.5
    assert estimate_tokens(small) < estimate_tokens(large)


def test_a6_over_budget_latest_step_result_is_never_compressed():
    """A6：超预算时，最新一步的工具结果原样保留。"""
    latest = long_output(lines=120, size=48)
    messages = leads()
    for index in range(8):
        messages += make_step(index, latest if index == 7 else long_output(lines=100, size=48))
    compacted, stats = compact(messages, budget=16000)
    assert "L1" in stats["levels"]                  # 确实超预算压过了
    last_tool = next(message for message in reversed(compacted) if message["role"] == "tool")
    assert last_tool["content"] == latest           # 最新一步一字未动


def test_a7_fold_summary_carries_paths_and_incrementing_numbers():
    """A7：折叠摘要带路径与命令，步骤编号跨多次折叠递增。"""
    messages = leads()
    messages += read_step(0, output="文件内容")                    # read src/app.py (1-200)
    messages += make_step(1, "测试全过")                           # bash run 1
    grep_step = [
        {"role": "assistant", "content": "找一下", "tool_calls": [
            {"id": "cg", "type": "function",
             "function": {"name": "grep", "arguments": json.dumps({"pattern": "TODO"})}}]},
        {"role": "tool", "tool_call_id": "cg", "content": "没有命中"}]
    messages += grep_step
    messages += read_step(3, path="docs/说明.md", offset=201, limit=100, output="更多内容")
    messages += make_step(4, "收尾")
    folded, count = fold_history(messages, keep_recent_turns=1)
    assert count == 4
    summary = next(message["content"] for message in folded
                   if message["role"] == "assistant" and message["content"].startswith("（历史已折叠"))
    assert "read src/app.py (1-200)" in summary
    assert "bash run 1" in summary
    assert "grep TODO" in summary
    assert "read docs/说明.md (201-300)" in summary
    for number in (1, 2, 3, 4):
        assert f"步骤{number}" in summary
    # 第二次折叠：编号从上一份摘要的最后一个编号往后数
    more = read_step(5, path="next.py", output="新一步")
    folded2, count2 = fold_history(folded + [m for m in more], keep_recent_turns=1)
    assert count2 == 1
    summary2 = next(message["content"] for message in folded2
                    if message["role"] == "assistant" and message["content"].startswith("（历史已折叠"))
    assert "步骤5" in summary2 and "read docs/说明.md (201-300)" in summary2
    assert "步骤1" in summary2  # 旧摘要的行原样并入
    kept_tool = next(message["content"] for message in folded2 if message["role"] == "tool")
    assert kept_tool == "新一步"  # 最新一步仍然保留


def test_a8_observed_usage_drives_the_ratio():
    """A8：observed 的 c/p（限 1.0–6.0）作为折算比例；没传或无效时用 2.5。"""
    messages = leads() + make_step(0, "x" * 2500)   # ≈ 2590 字符
    _, stats = compact(messages, budget=1, observed={"prompt_tokens": 1000, "chars": 2000})
    assert stats["chars_per_token"] == 2.0
    assert stats["real_prompt_tokens"] == 1000
    _, stats = compact(messages, budget=1, observed={"prompt_tokens": 100, "chars": 1000})
    assert stats["chars_per_token"] == 6.0          # 上限
    _, stats = compact(messages, budget=1, observed={"prompt_tokens": 1000, "chars": 500})
    assert stats["chars_per_token"] == 1.0          # 下限
    for observed in (None, {}, {"prompt_tokens": 0, "chars": 100}, {"prompt_tokens": 100},
                     {"prompt_tokens": -5, "chars": 100}):
        _, stats = compact(messages, budget=1, observed=observed)
        assert stats["chars_per_token"] == 2.5 and stats["real_prompt_tokens"] is None
    # 比例真的参与预算判断：同一份输入，ratio 6.0 时预算内不动，2.5 时超预算、L1 真的压短
    big = leads() + make_step(1, "x" * 5000) + make_step(2, "y" * 500)
    untouched, stats_ok = compact(big, budget=1000, observed={"prompt_tokens": 100, "chars": 600})
    assert stats_ok["levels"] == [] and char_count(untouched) == char_count(big)
    squeezed, stats_cut = compact(big, budget=1000)
    assert "L1" in stats_cut["levels"] and char_count(squeezed) < char_count(big)
