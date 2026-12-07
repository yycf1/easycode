"""分层上下文压缩。

三层动作，代价从低到高，逐层把"没人会回看的字节"扔掉，只留证据与当前计划：

- L1 单条工具输出：超长就保留头尾，中段只抽异常行 / diff 行 / 退出码这类关键行；
- L2 同一轮多结果：一轮里 ≥3 个工具时，每条压到 600 字以内，并附退出码汇总；
- L3 历史步折叠：最早的完整步整步替换成一条纯文本 assistant 摘要。

预算是唯一的触发条件：估算 token 没超预算就什么都不做（不发事件、不改上下文）；
超了才按 L1 → L2 → L3 逐层做，每做完一层重新估算，落进预算就停。最新一步
（列表里最后一个 step 单元，模型还没看过其结果）的工具消息任何一层都不压——
它是模型马上要基于做判断的内容，压了等于没跑这一步。

协议红线：折叠必须按"整步"进行——要么整步保留（assistant(tool_calls) + 它的全部
tool 结果），要么整步塌成一条不带 tool_calls 的 assistant 文本。只删 tool 消息或
只删 tool_calls 都会让下一次请求直接 400。因此压缩结果一律过
assert_protocol_valid；自检不过就整份退回原文（宁可不省，不能坏协议）。

「步」= 一次模型调用及其工具往返，不是「用户轮」：长任务里用户只说一句话，模型
跑三十步，要压的显然是后者。用户消息与系统提示属于 lead 单元，永不折叠。
"""
from __future__ import annotations

import json
import re

CHARS_PER_TOKEN = 2.5          # 中英混排的经验值（无真实用量时的估算比例），不做计费
MAX_TOOL_CHARS = 4000          # L1 阈值：单条工具输出上限
TURN_TOOL_MAX_CHARS = 600      # L2 阈值：同轮多结果时每条上限
TURN_TOOL_THRESHOLD = 3        # L2 触发：一轮里工具数 ≥ 3
HEAD_LINES = 40                # L1 保留头部行数
TAIL_LINES = 40                # L1 保留尾部行数
KEY_LINES_LIMIT = 24           # L1 中段最多抽多少条关键行
LINE_CLIP_CHARS = 240          # L1 单行截断上限
DEFAULT_BUDGET_TOKENS = 16000  # 压缩预算（估算 token）
FOLD_MARK = "（历史已折叠"      # 折叠摘要的稳定前缀，用于识别并合并旧摘要

# 中段值得保留的行：报错、断言、退出码、diff、测试结果
KEY_LINE = re.compile(
    r"(?i)(error|exception|traceback|failed|failure|assert\w*|warning|refused|denied"
    r"|exit [1-9]|not found|no such file|@@|^\+\+\+|^---|^[+-](?![+-])|passed)")


def _text(message) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        return "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return str(content)


def _message_chars(message) -> int:
    chars = len(_text(message))
    for call in message.get("tool_calls") or []:
        chars += len(json.dumps(call, ensure_ascii=False))
    return chars


def char_count(messages) -> int:
    """上下文总字符数（含 tool_calls 的参数文本）。"""
    return sum(_message_chars(message) for message in messages)


def estimate_tokens(messages) -> int:
    """字符数 / 2.5：中文场景够用的估算，只用来判断是否超预算。"""
    return int(char_count(messages) / CHARS_PER_TOKEN)


def _chars_per_token(observed) -> tuple[float, int | None]:
    """→ (估算比例, 真实 prompt token)。上一次调用的真实用量可用时按它折算（限 1.0–6.0）。"""
    if isinstance(observed, dict):
        tokens, chars = observed.get("prompt_tokens"), observed.get("chars")
        ok = all(isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
                 for value in (tokens, chars))
        if ok:
            return min(6.0, max(1.0, chars / tokens)), int(tokens)
    return CHARS_PER_TOKEN, None


# ---- L1 单条工具输出 -----------------------------------------------------------

def compress_tool_output(text, *, max_chars=MAX_TOOL_CHARS) -> tuple[str, bool]:
    """超长输出保留头尾 + 中段关键行；返回 (压缩后文本, 是否改动过)。"""
    if len(text) <= max_chars:
        return text, False
    lines = text.splitlines()
    if len(lines) <= HEAD_LINES + TAIL_LINES + 8:  # 行数不多但单行极长：按字符砍中段
        side = max(0, (max_chars - 40) // 2)
        out = text[:side] + "\n…（中段字符已省略）…\n" + text[-side:]
        return out[:max_chars], True
    # 行预算按 max_chars 折算（一行最多按 240 字算），头尾优先、关键行其次
    allowed = min(max(16, max_chars // LINE_CLIP_CHARS), HEAD_LINES + TAIL_LINES)
    keys_allowed = min(max(2, allowed // 8), KEY_LINES_LIMIT)
    head_n = max(4, allowed // 2)
    tail_n = max(4, allowed - head_n - keys_allowed)
    per_line = max(LINE_CLIP_CHARS, max_chars // allowed)
    head, tail = lines[:head_n], lines[-tail_n:]
    middle = lines[head_n:-tail_n]
    keys = [line for line in middle if KEY_LINE.search(line)][:keys_allowed]
    omitted = len(middle) - len(keys)
    body = head + [f"…（中段省略 {omitted} 行；以下为其中的异常 / diff / 退出码行）"] + keys + ["…"] + tail
    out = "\n".join(line if len(line) <= per_line else line[:per_line] + "…" for line in body)
    if len(out) > max_chars:  # 保底：超了就掐中段，尾部永远留 5 行
        tail_text = "\n".join(out.splitlines()[-5:])
        out = out[: max(0, max_chars - len(tail_text) - 16)] + "\n…（已截断）\n" + tail_text
    return out, True


def _shrink(text, cap):
    """粗暴但可预测的等长压缩：头 paragraph + 尾，用于 L2 的同轮多结果。"""
    if len(text) <= cap:
        return text
    side = max(0, (cap - 24) // 2)
    return text[:side] + f" …（省略 {len(text) - 2 * side} 字符）… " + text[-side:]


# ---- 结构：把消息序列切成有序单元 -------------------------------------------------

def _units(messages):
    """→ [{kind: lead|step, messages: [...]}]，顺序与原文一致。

    lead = system / user（含 steering 插话）与旧的折叠摘要，永不折叠；
    step = 一次模型调用及其 tool 往返，折叠的最小单位。
    """
    units = []
    for message in messages:
        role = message.get("role")
        if role == "tool" and units and units[-1]["kind"] == "step":
            units[-1]["messages"].append(message)
        elif role == "assistant":
            kind = "lead" if _is_fold_summary(message) else "step"
            units.append({"kind": kind, "messages": [message]})
        elif role == "tool":
            units.append({"kind": "step", "messages": [message]})
        else:
            units.append({"kind": "lead", "messages": [message]})
    return units


def _flatten(units):
    return [message for unit in units for message in unit["messages"]]


def _call_label(call) -> str:
    """一个 tool_call 的可读标签：带上参数（路径 / 命令 / 搜索词），别只剩工具名。"""
    fn = call.get("function") or {}
    name = fn.get("name") or "?"
    raw = fn.get("arguments")
    try:
        args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except ValueError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    if name in {"read", "write", "edit", "ls"}:
        path = str(args.get("path") or "")
        if name == "read":
            try:
                start = max(1, int(args.get("offset") or 1))
                limit = max(1, int(args.get("limit") or 2000))
            except (TypeError, ValueError):
                start, limit = 1, 2000
            return f"read {path} ({start}-{start + limit - 1})"
        return f"{name} {path}"
    if name == "bash":
        command = str(args.get("command") or "").strip().splitlines()
        return "bash " + (_shrink(command[0], 80) if command else "（空）")
    if name == "grep":
        return f"grep {args.get('pattern', '')}"
    return _shrink(f"{name} {json.dumps(args, ensure_ascii=False)}", 60)


def _step_summary(unit, number) -> str:
    """一步塌成一行：模型说了什么（截断）+ 调了哪些工具（带参数）+ 每个工具的头一行结果。"""
    assistant = unit["messages"][0]
    text = _text(assistant).strip().replace("\n", " ")
    calls = assistant.get("tool_calls") or []
    labels = [_call_label(call) for call in calls]
    results = []
    for message in unit["messages"][1:]:
        head = _text(message).strip().splitlines()
        results.append(_shrink(head[0], 80) if head else "（空）")
    pieces = [f"步骤{number}"]
    if text:
        pieces.append(_shrink(text, 120))
    if labels:
        pieces.append("、".join(labels))
    if results:
        pieces.append("结果：" + " / ".join(results))
    return "- " + "｜".join(pieces)


# ---- L3 历史步折叠 ---------------------------------------------------------------

def fold_history(messages, keep_recent_turns=3, *, steps_to_fold=None):
    """把最早的 N 个 step 单元换成一条 assistant 文本摘要；返回 (新消息, 折叠步数)。"""
    units = _units(messages)
    step_indexes = [index for index, unit in enumerate(units) if unit["kind"] == "step"]
    foldable = max(0, len(step_indexes) - max(0, keep_recent_turns))
    count = foldable if steps_to_fold is None else min(foldable, max(0, steps_to_fold))
    if count <= 0:
        return list(messages), 0
    folded_indexes = set(step_indexes[:count])
    folded = [units[index] for index in sorted(folded_indexes)]
    # 上一次折叠的摘要并进这一次，避免摘要套摘要、也避免摘要无限累积
    carried = [line for message in messages if _is_fold_summary(message)
               for line in _text(message).splitlines()[1:] if line.strip()][-40:]
    kept, inserted = [], False
    for index, unit in enumerate(units):
        if index in folded_indexes:
            if not inserted:
                kept.append({"kind": "lead", "messages": [_fold_message(folded, carried)]})
                inserted = True
            continue
        if unit["kind"] == "lead" and _is_fold_summary(unit["messages"][0]):
            continue
        kept.append(unit)
    return _flatten(kept), count


def _is_fold_summary(message) -> bool:
    return message.get("role") == "assistant" and _text(message).startswith(FOLD_MARK)


def _fold_message(folded_units, carried=()):
    # 步骤编号跨多次折叠递增：从上一份摘要里已有的最大编号往后数
    last = 0
    for line in carried:
        found = re.findall(r"步骤(\d+)", line)
        if found:
            last = max(last, max(int(value) for value in found))
    lines = list(carried) + [_step_summary(unit, last + offset)
                             for offset, unit in enumerate(folded_units, 1)]
    return {"role": "assistant", "content":
            "%s：早前 %d 步的工具往返只保留结论，原文已从上下文中移除；"
            "如需细节请重新 read 文件或重跑命令。）\n%s" % (FOLD_MARK, len(folded_units), "\n".join(lines))}


# ---- 协议自检 -------------------------------------------------------------------

def assert_protocol_valid(messages) -> bool:
    """校验 tool_calls 与 tool 结果的配对；不合法抛 ValueError（含出错位置）。"""
    pending: list[str] = []
    for index, message in enumerate(messages):
        role = message.get("role")
        calls = message.get("tool_calls") or []
        if calls and role != "assistant":
            raise ValueError(f"第 {index} 条：tool_calls 只能出现在 assistant 消息上")
        if role == "assistant":
            if pending:
                raise ValueError(f"第 {index} 条：assistant 消息前仍有 {len(pending)} 个 tool_calls 没有对应结果")
            ids = []
            for call in calls:
                call_id = call.get("id")
                if not call_id:
                    raise ValueError(f"第 {index} 条：tool_calls 缺少 id")
                ids.append(call_id)
            if len(set(ids)) != len(ids):
                raise ValueError(f"第 {index} 条：同一条消息内 tool_calls id 重复")
            pending.extend(ids)
        elif role == "tool":
            if not pending:
                raise ValueError(f"第 {index} 条：tool 结果前面没有对应的 tool_calls")
            expected = pending.pop(0)
            if message.get("tool_call_id") != expected:
                raise ValueError(f"第 {index} 条：tool_call_id 对不上（期望 {expected}）")
        elif pending:
            raise ValueError(f"第 {index} 条：{role} 消息插在未完成的 tool_calls 中间")
    if pending:
        raise ValueError(f"结尾有 {len(pending)} 个 tool_calls 没有结果")
    return True


# ---- 入口 -----------------------------------------------------------------------

def _latest_step_tool_ids(work) -> set:
    """最新一步（最后一个 step 单元）里工具消息的 id 集合：任何一层都不许压它们。"""
    units = _units(work)
    for unit in reversed(units):
        if unit["kind"] == "step":
            return {id(message) for message in unit["messages"][1:]}
    return set()


def compact(messages, *, budget=None, keep_recent_turns=3, max_tool_chars=MAX_TOOL_CHARS,
            observed=None) -> tuple[list, dict]:
    """预算不超就原样返回；超了按 L1 → L2 → L3 逐层压，落进预算就停。

    observed：上一次模型调用的真实用量 {"prompt_tokens": p, "chars": c}，两个值都为正
    时按 c/p（限制在 1.0–6.0）折算预算，否则沿用 2.5。返回 (新消息列表, 统计)，
    原文不被修改。"""
    budget = DEFAULT_BUDGET_TOKENS if budget is None else max(1, int(budget))
    ratio, real_prompt_tokens = _chars_per_token(observed)
    chars_before = char_count(messages)
    tokens_before = int(chars_before / ratio)
    stats = {"levels": [], "chars_before": chars_before, "tokens_before": tokens_before,
             "chars_after": chars_before, "freed_chars": 0, "tools_compressed": 0,
             "folded_steps": 0, "budget": budget, "protocol_ok": True,
             "chars_per_token": ratio, "real_prompt_tokens": real_prompt_tokens}
    work = [dict(message) for message in messages]
    if tokens_before <= budget:
        return _untouched(messages, stats, chars_before, tokens_before)  # 预算内什么都不做

    latest_tool_ids = _latest_step_tool_ids(work)

    # L1：旧步的单条工具输出分层（最新一步任何情况下不压）
    touched = 0
    for message in work:
        if message.get("role") != "tool" or id(message) in latest_tool_ids:
            continue
        text, changed = compress_tool_output(_text(message), max_chars=max_tool_chars)
        if changed:
            message["content"] = text
            touched += 1
    if touched:
        stats["levels"].append("L1")
        stats["tools_compressed"] += touched

    # L2：仍然超预算时，旧步的同轮多结果合并压缩（≥3 个工具、且确实有超长输出才动）
    if int(char_count(work) / ratio) > budget:
        for unit in _units(work):
            if unit["kind"] != "step" or len(unit["messages"]) - 1 < TURN_TOOL_THRESHOLD:
                continue
            results = unit["messages"][1:]
            if all(id(message) in latest_tool_ids for message in results):
                continue  # 最新一步的工具结果不压
            if not any(len(_text(message)) > TURN_TOOL_MAX_CHARS for message in results):
                continue  # 每条都很短：为了"汇总"反而把它们撑长，不如不动
            notices = []
            for message in results:
                text = _text(message)
                if len(text) > TURN_TOOL_MAX_CHARS:
                    message["content"] = _shrink(text, TURN_TOOL_MAX_CHARS)
                    stats["tools_compressed"] += 1
                head = _text(message).strip().splitlines()
                notices.append(_shrink(head[0], 24) if head else "（空）")
            if "L2" not in stats["levels"]:
                stats["levels"].append("L2")
            results[0]["content"] = f"[本轮 {len(notices)} 个工具：{'; '.join(notices)}]\n" + _text(results[0])

    # L3：仍然超预算时整步折叠——从最早的步开始逐个折，落进预算就停；
    # 最多折到只剩 keep_recent_turns 步，只剩这么多还超就 3→2→1 逐级再折
    if int(char_count(work) / ratio) > budget:
        keep = max(1, int(keep_recent_turns))
        step_total = sum(1 for unit in _units(work) if unit["kind"] == "step")
        foldable = max(0, step_total - keep)
        base = work  # fold_history 不修改传入列表
        best = None
        for count in range(1, foldable + 1):  # 能少折就少折
            candidate, folded = fold_history(base, keep_recent_turns=keep, steps_to_fold=count)
            best = (candidate, folded)
            if int(char_count(candidate) / ratio) <= budget:
                break
        if best is None or int(char_count(best[0]) / ratio) > budget:
            for less in range(keep - 1, 0, -1):
                candidate, folded = fold_history(base, keep_recent_turns=less)
                if not folded:
                    break
                best = (candidate, folded)
                if int(char_count(candidate) / ratio) <= budget:
                    break
        if best:
            work, stats["folded_steps"] = best[0], best[1]
            stats["levels"].append("L3")

    stats["chars_after"] = char_count(work)
    stats["tokens_after"] = int(stats["chars_after"] / ratio)
    stats["freed_chars"] = chars_before - stats["chars_after"]
    try:
        assert_protocol_valid(work)
    except ValueError as error:  # 自检失败：整份退回原文，绝不把坏协议发给模型
        stats.update({"protocol_ok": False, "protocol_error": str(error)})
        return _untouched(messages, stats, chars_before, tokens_before)
    if stats["chars_after"] >= chars_before:
        # 压了但没省（工具输出本来就短）：原样返回，不发假事件、不改上下文
        return _untouched(messages, stats, chars_before, tokens_before)
    return work, stats


def _untouched(messages, stats, chars_before, tokens_before):
    stats.update({"levels": [], "folded_steps": 0, "tools_compressed": 0,
                  "chars_after": chars_before, "tokens_after": tokens_before, "freed_chars": 0})
    return [dict(message) for message in messages], stats
