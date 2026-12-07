"""EasyCode agent loop（pi-agent-core 对应层）。

pi 的语义：处理用户消息 → 执行 tool calls → 结果回喂 → 重复，直到模型回复不含
tool call。没有隐藏状态、不在背后注入用户看不见的内容；steering 在 turn 边界
注入（下一次模型调用前）；取消是一等公民；事件全量外发供 UI/CLI 消费。
预算（steps/cost/seconds）是可选的保险丝，默认宽松——与 pi 的差异仅在于
付费模型下保留一道显式的、可观测的开支闸门。

循环的三道自愈防线，全部显式可观测（各自发事件）：

- 空回复：原样重试一次，再空就以 empty_response 如实终态；
- 到上限（max_steps / max_cost / max_seconds）：追加一条「不要再调用工具」的
  指令，不带工具再调一次模型给收尾总结，然后按原 stop_reason 结束；
- 接口 400：紧急折叠一次历史步并重试一次（emergency_fold 由编排层注入）。
"""
from __future__ import annotations

import time


def agent_loop(*, messages, client, tools, ctx, on_event=lambda kind, data: None,
               cancel=None, steer_source=None, max_steps=200, max_cost=None, max_seconds=None,
               compactor=None, emergency_fold=None):
    """就地追加 messages；返回 {"stop_reason": ..., "error"?: ...}。

    stop_reason: completed（模型不再调用工具）/ empty_response（连续两次空回复）/
    cancelled / max_steps / max_cost / max_seconds / provider_error。

    compactor(message_list) -> (新列表, 统计)：每次模型调用前跑一次分层压缩（P1）；
    传 None 就完全不压缩——不配置就没有隐藏动作，与 pi 的显式原则一致。
    emergency_fold(message_list) -> (新列表, 折叠步数)：接口返回 HTTP 400 时做一次
    紧急折叠并重试该次调用；整次运行至多触发一次。
    """
    started = time.monotonic()
    steps = 0
    emergency_state = {"used": False}

    def cancelled():
        return cancel is not None and cancel.is_set()

    def over_budget():
        if max_cost is not None and client.cost_estimate is not None and client.cost_estimate >= max_cost:
            return "max_cost"
        if max_seconds is not None and time.monotonic() - started >= max_seconds:
            return "max_seconds"
        return None

    def compact_before_call():
        # 分层压缩就在这一次调用之前做：折叠只按整步进行，坏协议会退回原文。
        if compactor is None:
            return
        compacted, stats = compactor(messages)
        messages[:] = compacted
        on_event("context_stats", {"round": steps + 1, "chars": stats.get("chars_after", 0),
                                   "tokens_est": stats.get("tokens_after", 0),
                                   "chars_per_token": stats.get("chars_per_token"),
                                   "real_prompt_tokens": stats.get("real_prompt_tokens"),
                                   "seq": steps + 1})
        if stats.get("levels"):
            on_event("context_compact", stats)

    def query_once():
        """一次模型调用；HTTP 400 时紧急折叠一次并重试这一次调用。"""
        compact_before_call()
        try:
            return client.query(messages, tools=tools.schemas(), cancel=cancel)
        except Exception as error:
            if getattr(error, "status_code", None) == 400 and emergency_fold is not None \
                    and not emergency_state["used"]:
                emergency_state["used"] = True
                try:
                    folded, count = emergency_fold(messages)
                except Exception:
                    folded, count = None, 0
                if count > 0 and folded is not None:
                    on_event("context_compact", {"levels": ["emergency"], "folded_steps": count,
                                                 "reason": "http_400"})
                    messages[:] = folded
                    return client.query(messages, tools=tools.schemas(), cancel=cancel)
            raise

    def is_empty(message):
        return not (message.get("tool_calls") or []) and not str(message.get("content") or "").strip()

    def store(message):
        """assistant 消息入列；truncated 标记只给循环看，不回喂给模型。"""
        messages.append({key: value for key, value in message.items() if key != "truncated"})

    def finish_with_wrap_up(reason):
        """到上限给一次收尾总结：不带工具再调一次模型；出错就忽略，照常结束。"""
        instruction = (f"已达到运行上限（{reason}），请不要再调用工具，"
                       "用几句话说明已经完成的部分、没完成的部分、下一步建议。")
        on_event("wrap_up", {"reason": reason, "text": instruction})
        messages.append({"role": "user", "content": instruction})
        try:
            compact_before_call()
            message = client.query(messages, tools=None, cancel=cancel)
        except Exception:
            return  # 收尾调用失败不影响终态：stop_reason 仍按触发的上限
        store(message)
        on_event("assistant_message", _public_message(message))
        on_event("usage", _usage(client))

    while True:
        if cancelled():
            on_event("done", {"stop_reason": "cancelled"})
            return {"stop_reason": "cancelled"}
        budget = over_budget()
        if budget:
            if not cancelled():
                finish_with_wrap_up(budget)
            on_event("done", {"stop_reason": budget})
            return {"stop_reason": budget}
        # turn 边界：把运行中排队的用户插话注入下一轮上下文（pi 语义）。
        if steer_source is not None:
            pending = steer_source()
            if pending:
                on_event("steer_applied", {"text": pending})
                messages.append({"role": "user", "content": pending})
        try:
            message = query_once()
        except Exception as error:  # ProviderError 或任何传输异常：如实终态，不伪造完成
            on_event("error", {"message": str(error)})
            return {"stop_reason": "provider_error", "error": str(error)}
        # 空回复：原样重试一次；再空就以 empty_response 如实终态（取消置位按取消处理）
        if is_empty(message):
            if cancelled():
                on_event("done", {"stop_reason": "cancelled"})
                return {"stop_reason": "cancelled"}
            on_event("assistant_empty", {"attempt": 1})
            on_event("usage", _usage(client))
            try:
                message = client.query(messages, tools=tools.schemas(), cancel=cancel)
            except Exception as error:
                on_event("error", {"message": str(error)})
                return {"stop_reason": "provider_error", "error": str(error)}
            if is_empty(message):
                if cancelled():
                    on_event("done", {"stop_reason": "cancelled"})
                    return {"stop_reason": "cancelled"}
                on_event("assistant_empty", {"attempt": 2})
                on_event("done", {"stop_reason": "empty_response"})
                return {"stop_reason": "empty_response"}
        truncated = bool(message.get("truncated"))
        store(message)
        on_event("assistant_message", _public_message(message))
        on_event("usage", _usage(client))
        calls = message.get("tool_calls") or []
        if not calls:
            on_event("done", {"stop_reason": "completed"})
            return {"stop_reason": "completed"}
        for call in calls:
            if cancelled():
                on_event("done", {"stop_reason": "cancelled"})
                return {"stop_reason": "cancelled"}
            fn = call.get("function") or {}
            on_event("tool_call", {"id": call.get("id") or "", "name": fn.get("name"),
                                   "arguments": fn.get("arguments", "")})
            tool_started = time.monotonic()
            result = tools.dispatch(call, ctx)
            if truncated and (result.get("details") or {}).get("error") == "invalid_arguments":
                # 输出被截断导致的坏 JSON：给模型一句能落地的自救指令
                result["output"] = ("输出达到长度上限，参数被截断了。请把内容拆小："
                                    "分多次 edit，或先 write 一个骨架再逐段 edit。")
                result.setdefault("details", {})["truncated"] = True
            result["seconds"] = round(time.monotonic() - tool_started, 3)
            on_event("tool_result", result)
            messages.append({"role": "tool", "tool_call_id": call.get("id") or "",
                             "content": result["output"]})
        steps += 1
        if max_steps is not None and steps >= max_steps:
            if not cancelled():
                finish_with_wrap_up("max_steps")
            on_event("done", {"stop_reason": "max_steps"})
            return {"stop_reason": "max_steps"}


def _public_message(message):
    return {"role": "assistant", "content": message.get("content") or "",
            "tool_calls": [{"id": call.get("id"), "name": (call.get("function") or {}).get("name"),
                            "arguments": (call.get("function") or {}).get("arguments", "")}
                           for call in message.get("tool_calls") or []],
            "aborted": bool(message.get("aborted"))}


def _usage(client):
    return {"prompt": client.tokens["prompt"], "completion": client.tokens["completion"],
            "cached": client.cached_tokens, "cost": client.cost_estimate, "calls": client.calls}
