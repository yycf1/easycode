"""会话编排：线程池驱动 agent_loop，事件落库，steering/取消即时生效。

与 pi 的会话模型对齐：工作区就是用户给出的真实目录（无快照副本），模型在
其中直接读写；bash 默认进一次性加固容器。会话行是无 schema JSON，事件流
即完整执行记录（SSE 断线续传依赖事件游标）。

四条能力的编排点都在这一个文件里，别的层只提供纯函数：

- P1 分层压缩：每次模型调用前跑 `context.compact`，压缩统计进事件流
  （UI 可显示角标，`scripts/token_curve.py` 直接读它出曲线）；
- P2 记忆沉淀：开跑前按任务召回并注入系统提示，终态后丢到独立线程池提炼入库；
- P3 权限确认：危险命令阻塞等 `/approve`，超时按拒绝处理，状态机多一个
  `waiting_approval`（阻塞的是工作线程，不是事件循环）；
- P4 会话改动记录：工作线程里在 agent_loop 前后拍工作区快照（changes 模块），
  会话行记 `changes` 字段，每轮结束发 `changes_summary` 事件；清单/文件内容/
  还原走 API（见 api.py）。快照任何失败都降级为"不可用"，绝不影响会话本身。
"""
from __future__ import annotations

import os
import shutil
import stat
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import easycode.context as context
import easycode.memory as memory
import easycode.policy as policy
from easycode.changes import ChangeTracker
from easycode.core.loop import agent_loop
from easycode.prompt import system_prompt
from easycode.providers.openai_compat import ChatCompletionsClient
from easycode.session import SessionStore
from easycode.tools import ToolContext
from easycode.tools.builtins import build_registry
from easycode.runners import make_runner

ACTIVE_STATUS = {"queued", "running", "waiting_approval"}
TERMINAL_STATUS = {"completed", "error", "cancelled", "max_steps", "max_cost", "max_seconds",
                   "interrupted", "empty_response"}
APPROVAL_TIMEOUT = 60   # 秒；超时按拒绝处理，好过让工作线程无限期占着
CHANGES_FILES_LIMIT = 500  # 清单接口 files 的条数上限；超出置 truncated 并给真实 total


class _Pending:
    """一次等待中的确认。工作线程等 Event，HTTP 线程 set 它，其余什么都不做。"""

    def __init__(self):
        self.event = threading.Event()
        self.approved = False


def _close_quietly(client):
    closer = getattr(client, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            pass


def _observed(client):
    """上次模型调用的真实用量（prompt_tokens 与请求字符数），供压缩预算折算。

    脚本化的测试客户端没有这两个属性（或值为 None）时返回 None，压缩退回 2.5 估算。
    """
    tokens = getattr(client, "last_prompt_tokens", None)
    chars = getattr(client, "last_prompt_chars", None)
    if tokens is None or chars is None:
        return None
    return {"prompt_tokens": tokens, "chars": chars}


class SessionService:
    def __init__(self, settings):
        self.settings = settings
        self.store = SessionStore(settings.data_dir / "sessions.sqlite3")
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="easycode")
        # 提炼单独一个池：它慢、可失败、绝不该排队挡住真正的会话
        self.memory_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="easycode-memory")
        self.memory = memory.MemoryStore(settings.data_dir / "memory")
        self.cancels: dict[str, threading.Event] = {}
        self.approvals: dict[str, _Pending] = {}
        self.approval_sessions: dict[str, str] = {}
        self.approval_timeout = APPROVAL_TIMEOUT
        self.context_budget = settings.context_budget
        self.store.store.recover_interrupted()  # 服务重启后，运行中会话如实标记为中断

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.memory_pool.shutdown(wait=False, cancel_futures=True)

    def start(self, *, cwd, task, backend="docker", tools=None,
              max_steps=200, max_cost=None, max_seconds=1800, command_timeout=60):
        workspace = Path(cwd).resolve()
        if not workspace.is_dir():
            raise ValueError(f"工作目录不存在：{workspace}")
        try:
            registry = build_registry(set(tools) if tools else None)
        except ValueError as error:
            raise ValueError(str(error))
        try:
            runner = make_runner(backend, allow_local=backend == "local")
        except Exception as error:
            raise ValueError(f"执行后端不可用：{error}")
        if not self.settings.model_ready:
            raise ValueError("未配置模型：请在 .env 设置 EASYCODE_MODEL / EASYCODE_BASE_URL / EASYCODE_API_KEY。")
        session_id = uuid.uuid4().hex[:16]
        cancel = threading.Event()
        self.cancels[session_id] = cancel
        self.store.create(session_id, {
            "title": task.strip()[:80], "task": task, "workspace": str(workspace),
            "model": self.settings.model, "backend": backend, "tools": registry.names(),
            "status": "queued", "round": 1,
            "limits": {"max_steps": max_steps, "max_cost": max_cost,
                       "max_seconds": max_seconds, "command_timeout": command_timeout},
            "tokens": {"prompt": 0, "completion": 0}, "cached_tokens": 0,
            "cost": None, "calls": 0})
        memories = self._recall(session_id, workspace, task)
        messages = [{"role": "system", "content": system_prompt(workspace, backend, memories)},
                    {"role": "user", "content": task}]
        self.pool.submit(self._execute, session_id, workspace, messages, registry, runner, cancel,
                         backend, max_steps, max_cost, max_seconds, command_timeout)
        return self.store.get(session_id)

    def continue_session(self, session_id, text):
        """终态会话续跑（pi 的 continue 语义）：同一会话历史继续，round+1，预算沿用。"""
        session = self.store.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session["status"] in ACTIVE_STATUS:
            raise ValueError("会话仍在运行中。")
        limits = session.get("limits") or {}
        try:
            registry = build_registry(set(session.get("tools") or []) or None)
        except ValueError as error:
            raise ValueError(str(error))
        try:
            runner = make_runner(session.get("backend", "docker"),
                                 allow_local=session.get("backend") == "local")
        except Exception as error:
            raise ValueError(f"执行后端不可用：{error}")
        if not self.settings.model_ready:
            raise ValueError("未配置模型：请在 .env 设置 EASYCODE_MODEL / EASYCODE_BASE_URL / EASYCODE_API_KEY。")
        workspace = Path(session["workspace"])
        memories = self._recall(session_id, workspace, f"{session.get('task') or ''}\n{text}")
        # 本轮指令在重建时还没写入事件流，从 extra_user 传入补在末尾（相邻 user 会
        # 合并），随后才记 user_message 事件——下一轮重建不会重复。
        messages = self._rebuild_messages(session, memories, extra_user=text)
        self.store.event(session_id, "user_message", {"text": text})
        cancel = threading.Event()
        self.cancels[session_id] = cancel
        self.store.update(session_id, status="queued", round=session.get("round", 1) + 1)
        self.pool.submit(self._execute, session_id, workspace, messages,
                         registry, runner, cancel, session.get("backend", "docker"),
                         limits.get("max_steps", 200),
                         limits.get("max_cost"), limits.get("max_seconds", 1800),
                         limits.get("command_timeout", 60))
        return self.store.get(session_id)

    def _recall(self, session_id, workspace, task):
        """召回记一条事件：命中条数与总字数，方便判断记忆到底有没有起作用。"""
        try:
            entries = self.memory.recall(workspace, task)
        except Exception:
            return []
        if entries:
            self.store.event(session_id, "memory_recalled",
                             {"entries": len(entries), "chars": sum(len(e.prompt_line()) for e in entries),
                              "titles": [e.title for e in entries]})
        return entries

    def _rebuild_messages(self, session, memories=None, extra_user=None):
        """从事件流重建协议消息；被取消/中断会话里未配对的 tool_calls 补占位结果，
        保证续跑轮的消息序列对兼容端合法。

        - 事件流读全（events_all），长会话重建不丢历史；
        - user_message 事件（continue 每轮记的新指令）按发生位置还原，否则续跑
          第 3 轮起模型看不到之前轮次的用户指令；首轮任务来自 session["task"]
          （start() 不记 user_message 事件），不会重复；
        - 连续两条 user 消息合并成一条（空行连接）——某一轮没产生助手回复就续跑
          时，任务/旧指令/新指令会相邻，兼容端不一定接受连续同角色消息；
        - extra_user 是本轮还没写入事件流的新指令，重建后补在末尾，不参与重放、
          不会重复。
        """
        messages = [{"role": "system", "content": system_prompt(Path(session["workspace"]),
                                                               session.get("backend"), memories)},
                    {"role": "user", "content": session.get("task") or session.get("title") or ""}]
        pending_ids: list[str] = []
        for event in self.store.events_all(session["id"]):
            kind, data = event["kind"], event["data"]
            if kind == "assistant_message":
                calls = data.get("tool_calls") or []
                message = {"role": "assistant", "content": data.get("content") or ""}
                if calls:
                    message["tool_calls"] = [
                        {"id": call["id"], "type": "function",
                         "function": {"name": call["name"], "arguments": call.get("arguments") or "{}"}}
                        for call in calls if call.get("id")]
                    pending_ids.extend(call["id"] for call in message["tool_calls"])
                messages.append(message)
            elif kind == "tool_result":
                call_id = pending_ids.pop(0) if pending_ids else "unknown"
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": data.get("output", "")})
            elif kind == "steer_applied":
                messages.append({"role": "user", "content": data.get("text", "")})
            elif kind == "user_message":
                messages.append({"role": "user", "content": data.get("text", "")})
        merged: list[dict] = []
        for message in messages:
            if message["role"] == "user" and merged and merged[-1]["role"] == "user":
                merged[-1] = {"role": "user",
                              "content": f"{merged[-1]['content']}\n\n{message['content']}"}
            else:
                merged.append(message)
        for call_id in pending_ids:  # 中断时工具未执行：占位结果紧跟发起调用的消息，保持协议完整
            merged.append({"role": "tool", "tool_call_id": call_id,
                           "content": "（会话在此被中断，该工具调用未执行。）"})
        if extra_user is not None:
            if merged and merged[-1]["role"] == "user":
                merged[-1] = {"role": "user", "content": f"{merged[-1]['content']}\n\n{extra_user}"}
            else:
                merged.append({"role": "user", "content": extra_user})
        return merged

    def _execute(self, session_id, workspace, messages, registry, runner, cancel, backend,
                 max_steps, max_cost, max_seconds, command_timeout):
        self.store.update(session_id, status="running")
        ctx = ToolContext(workspace=workspace, runner=runner, cancel=cancel,
                          command_timeout=command_timeout,
                          approve=lambda kind, detail: self._ask(session_id, kind, detail))

        def on_delta(text, seq):
            # 流式正文增量；None 表示重试需清空重画。
            self.store.event(session_id, "message_delta", {"text": text, "seq": seq})

        client = ChatCompletionsClient(model=self.settings.model, base_url=self.settings.base_url,
                                       api_key=self.settings.api_key, on_delta=on_delta,
                                       max_tokens=self.settings.max_tokens)

        def on_event(kind, data):
            self.store.event(session_id, kind, data)

        # 会话改动记录（P4）：跟踪器在工作线程里构造，任何失败降级为不可用；
        # 「开始前」快照必须在循环开始、模型有机会写文件之前完成。
        tracker = self.open_tracker(workspace, session_id)
        round_no = (self.store.get(session_id) or {}).get("round", 1)
        record = self._ensure_before_snapshot(session_id, tracker)

        result = None
        try:
            result = agent_loop(messages=messages, client=client, tools=registry, ctx=ctx,
                                on_event=on_event, cancel=cancel,
                                steer_source=lambda: self.store.take_queued(session_id),
                                max_steps=max_steps, max_cost=max_cost, max_seconds=max_seconds,
                                compactor=lambda items: context.compact(
                                    items, budget=self.context_budget, observed=_observed(client)),
                                emergency_fold=lambda items: context.fold_history(items,
                                                                                  keep_recent_turns=1))
        except Exception as error:  # 编排层兜底；循环内部已捕获 provider 异常
            self.store.event(session_id, "error", {"message": str(error)})
            result = {"stop_reason": "provider_error", "error": str(error)}
        finally:
            stop = result["stop_reason"] if result else "provider_error"
            status = {"completed": "completed", "provider_error": "error"}.get(stop, stop)
            # 改动记录收尾放在状态翻转**之前**：「结束后」快照有耗时（diff_summary 也在
            # 它之后），先翻状态会让轮询方在事件没落全时就看到终态。
            self._finish_changes(session_id, tracker, record, round_no)
            self.store.update(session_id, status=status, tokens=dict(client.tokens),
                              cached_tokens=client.cached_tokens, cost=client.cost_estimate,
                              calls=client.calls)
            approved = {policy.normalize(path) for path in ctx.approved}
            out_of_policy = [path for path in policy.diff_boundary(ctx.written)
                             if path not in approved]  # 经用户同意写入的不算越界
            self.store.event(session_id, "diff_summary", {
                "written": list(ctx.written), "denied": list(ctx.denied),
                "approved": list(ctx.approved),
                "out_of_policy": out_of_policy, "stop_reason": stop})
            _close_quietly(client)
            self.cancels.pop(session_id, None)
            if status == "completed":
                self.memory_pool.submit(self._distill, session_id)

    # ---- P4：会话改动记录 ----------------------------------------------------------
    def _snapshot_dir(self, session_id) -> Path:
        """一个会话的快照仓库：<data_dir>/snapshots/<session_id>/git。"""
        return self.settings.data_dir / "snapshots" / session_id / "git"

    def open_tracker(self, workspace, session_id) -> ChangeTracker | None:
        """构造这个会话的快照跟踪器；任何失败降级为 None——快照绝不影响会话。"""
        try:
            return ChangeTracker(Path(workspace), self._snapshot_dir(session_id))
        except Exception:
            return None

    @staticmethod
    def _take_snapshot(tracker) -> str | None:
        """拍一次快照；模块在加固后已不抛业务异常，这里再兜一层编程错误。"""
        if tracker is None:
            return None
        try:
            return tracker.snapshot()
        except Exception:
            return None

    @staticmethod
    def _tracker_reason(tracker) -> str | None:
        """不可用原因；跟踪器都没构造出来时按 git 层错误处理。"""
        if tracker is None:
            return "git_error"
        return tracker.last_reason or "git_error"

    def _ensure_before_snapshot(self, session_id, tracker) -> dict:
        """会话还没有「开始前」快照时拍一张（第一轮，或之前没拍成的续跑轮）。

        续跑轮沿用会话最初的「开始前」快照——清单表达的是整个会话到目前为止
        改了什么。结果写进会话数据 changes 字段；失败只记 reason，绝不抛。
        """
        session = self.store.get(session_id) or {}
        record = dict(session.get("changes") or {})
        record.setdefault("before", None)
        record.setdefault("after", None)
        record.setdefault("reason", None)
        record.setdefault("count", None)
        if record.get("before"):
            return record
        handle = self._take_snapshot(tracker)
        if handle:
            record["before"] = handle
            record["reason"] = None
        else:
            record["reason"] = self._tracker_reason(tracker)
        try:
            self.store.update(session_id, changes=record)
        except KeyError:  # 会话已被删除：快照结果随手丢弃
            pass
        return record

    def _finish_changes(self, session_id, tracker, record, round_no) -> None:
        """一轮收尾：「结束后」快照 → 算清单条数 → 更新会话数据 → 发 changes_summary 事件。

        不可用时 count 为 None 且带 reason；available 不单独存，由 before/after
        句柄是否都存在推出。
        """
        handle = self._take_snapshot(tracker)
        count = None
        reason = None
        if handle:
            record["after"] = handle
            if record.get("before"):
                try:
                    count = len(tracker.changes(record["before"], handle))
                except Exception:
                    reason = self._tracker_reason(tracker)
            else:
                reason = record.get("reason") or self._tracker_reason(tracker)
        else:
            reason = record.get("reason") or self._tracker_reason(tracker)
        record["count"] = count
        record["reason"] = reason if count is None else None
        try:
            self.store.update(session_id, changes=record)
        except KeyError:
            pass
        self.store.event(session_id, "changes_summary", {
            "before": record.get("before"), "after": handle, "count": count,
            "reason": record["reason"], "round": round_no})

    def changes_summary(self, session_id) -> dict:
        """改动清单摘要（GET /api/sessions/{id}/changes 的响应体）。

        available 由 before/after 句柄都存在推出；文件列表实时从两次快照算，
        最多 CHANGES_FILES_LIMIT 条，超出置 truncated 并给真实 total。
        """
        session = self.store.get(session_id)
        if session is None:
            raise KeyError(session_id)
        record = session.get("changes") or {}
        before, after = record.get("before"), record.get("after")
        payload = {"available": bool(before and after), "reason": record.get("reason"),
                   "before": before, "after": after, "count": record.get("count"),
                   "total": None, "truncated": False, "files": []}
        if not payload["available"]:
            return payload
        tracker = self.open_tracker(session["workspace"], session_id)
        if tracker is None:
            payload["available"] = False
            payload["reason"] = "git_error"
            payload["count"] = None
            return payload
        try:
            items = tracker.changes(before, after)
        except Exception:
            payload["available"] = False
            payload["reason"] = "git_error"
            payload["count"] = None
            return payload
        payload["total"] = len(items)
        payload["files"] = items[:CHANGES_FILES_LIMIT]
        payload["truncated"] = len(items) > CHANGES_FILES_LIMIT
        return payload

    def restore_changes(self, session_id, *, paths=None, restore_all=False) -> dict:
        """把列出的路径恢复成「开始前」的样子（会话新建的文件会被删除）。

        运行中的会话拒绝（ValueError → 409）；没有可用改动记录拒绝（ValueError
        → 409）；模块校验出不合法路径原样抛 ChangeTrackingError（→ 400，一个
        文件不动）。成功后重新拍「结束后」快照、更新会话数据、发
        changes_restored 事件，返回新的改动摘要。
        """
        session = self.store.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session["status"] in ACTIVE_STATUS:
            raise ValueError("会话还在运行，请等它结束后再还原改动。")
        record = session.get("changes") or {}
        before, after = record.get("before"), record.get("after")
        if not (before and after):
            raise ValueError(f"改动记录不可用（原因：{record.get('reason') or '未知'}），无法还原。")
        tracker = self.open_tracker(session["workspace"], session_id)
        if tracker is None:
            raise ValueError("快照记录不可用（无法打开快照仓库），无法还原。")
        if restore_all:
            targets = [item["path"] for item in tracker.changes(before, after)]
        else:
            targets = list(paths or [])
        done = tracker.restore(before, targets)  # 不合法路径在这里抛，一个文件不动
        new_after = self._take_snapshot(tracker)
        count = None
        reason = None
        if new_after:
            try:
                count = len(tracker.changes(before, new_after))
            except Exception:
                reason = self._tracker_reason(tracker)
        else:
            reason = self._tracker_reason(tracker)
        record = {"before": before, "after": new_after, "count": count,
                  "reason": reason if count is None else None}
        try:
            self.store.update(session_id, changes=record)
        except KeyError:
            pass
        self.store.event(session_id, "changes_restored",
                         {"paths": done, "count": len(done), "after": new_after})
        return self.changes_summary(session_id)

    def delete_session(self, session_id) -> bool:
        """删除会话：取消运行、删库行，并把这个会话的快照目录一并清掉
        （找不到或删除失败都忽略，不影响删除会话本身）。"""
        self.cancel(session_id)
        deleted = self.store.delete(session_id)
        if deleted:
            self._rmtree_force(self._snapshot_dir(session_id).parent)
        return deleted

    @staticmethod
    def _rmtree_force(path: Path) -> None:
        """强删目录树：Windows 上 git 的松散对象文件带只读属性，普通 rmtree 会
        把它们留下；删不掉的先清只读位再试一次，仍失败就随它去（不挡删会话）。"""
        def on_error(func, target, exc_info):
            try:
                os.chmod(target, stat.S_IWRITE)
                func(target)
            except OSError:
                pass
        shutil.rmtree(path, onerror=on_error)  # 3.13 及以前是 onerror（on_error 3.14 才有）

    # ---- P2：终态提炼 ------------------------------------------------------------
    def _distill(self, session_id):
        """会话完成后提炼经验入库；任何失败都只记一条事件，不改会话终态。"""
        if not self.settings.memory_enabled or not self.settings.model_ready:
            return
        session = self.store.get(session_id)
        if session is None:
            return
        events = self.store.events_all(session_id)
        if not memory.worth_distilling(events):
            return
        client = None
        try:
            client = ChatCompletionsClient(model=self.settings.model, base_url=self.settings.base_url,
                                           api_key=self.settings.api_key)
            entries = memory.extract(client, events, session.get("task") or session.get("title") or "",
                                     session_id=session_id)
            if not entries:
                return
            result = self.memory.append(Path(session["workspace"]), entries, session_id=session_id)
            self.store.event(session_id, "memory_extracted",
                             {**result, "titles": [entry.title for entry in entries]})
        except Exception as error:
            self.store.event(session_id, "memory_extract_failed", {"message": str(error)[:200]})
        finally:
            _close_quietly(client)

    # ---- P3：人工确认 ------------------------------------------------------------
    def _ask(self, session_id, kind, detail):
        """阻塞等用户点头；超时视为拒绝（agent 得到明确的"没同意"，会换做法）。"""
        request_id = uuid.uuid4().hex[:12]
        pending = _Pending()
        self.approvals[request_id] = pending
        self.approval_sessions[request_id] = session_id
        self.store.event(session_id, "approval_request", {
            "request_id": request_id, "kind": kind, "detail": str(detail)[:2000],
            "timeout": self.approval_timeout})
        try:
            self.store.update(session_id, status="waiting_approval")
        except KeyError:
            pass
        answered = pending.event.wait(self.approval_timeout)
        approved = bool(answered and pending.approved)
        self.approvals.pop(request_id, None)
        self.approval_sessions.pop(request_id, None)
        try:
            self.store.update(session_id, status="running")
        except KeyError:
            pass
        self.store.event(session_id, "approval_result", {
            "request_id": request_id, "approved": approved,
            "reason": "approved" if approved else ("denied" if answered else "timeout")})
        return approved

    def approve(self, session_id, request_id, approved):
        pending = self.approvals.get(request_id)
        if pending is None:
            raise ValueError("没有等待确认的操作（可能已超时或已被处理）。")
        if self.approval_sessions.get(request_id) != session_id:
            raise ValueError("该确认请求不属于这个会话。")
        pending.approved = bool(approved)
        pending.event.set()
        return {"approved": pending.approved, "request_id": request_id}

    # ---- steering / 取消 ---------------------------------------------------------
    def steer(self, session_id, text):
        session = self.store.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session["status"] not in ACTIVE_STATUS:
            raise ValueError("会话已结束；结束后的新需求请新建会话。")
        depth = self.store.queue(session_id, text)
        self.store.event(session_id, "steer_queued", {"text": text, "depth": depth})
        return depth

    def cancel(self, session_id):
        event = self.cancels.get(session_id)
        if event is not None:
            event.set()
        self.store.clear_queued(session_id)  # 取消即停止，排队插话一并丢弃
        for request_id, pending in list(self.approvals.items()):  # 取消时别让确认白等到超时
            if self.approval_sessions.get(request_id) == session_id:
                pending.approved = False
                pending.event.set()
