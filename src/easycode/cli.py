"""EasyCode CLI：run（无界面 pi 式循环）与 serve（web 工作台，T3 提供）。"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import uuid
from pathlib import Path

from easycode.core.loop import agent_loop
from easycode.prompt import system_prompt
from easycode.providers.openai_compat import ChatCompletionsClient
from easycode.session import SessionStore
from easycode.settings import Settings
from easycode.tools import ToolContext
from easycode.tools.builtins import build_registry
from easycode.runners import make_runner
from easycode.doctor import check_all, overall, render

import easycode.context as context
import easycode.memory as memory

SESSION_STATUS = {"completed": "completed", "provider_error": "error"}


def _observed(client):
    """上次模型调用的真实用量，供压缩预算折算；脚本客户端没有就返回 None（退回 2.5 估算）。"""
    tokens = getattr(client, "last_prompt_tokens", None)
    chars = getattr(client, "last_prompt_chars", None)
    if tokens is None or chars is None:
        return None
    return {"prompt_tokens": tokens, "chars": chars}


def terminal_approver(kind, detail):
    """CLI 的确认通道：有终端就问一句，没终端就按拒绝（需要确认的操作绝不静默执行——危险命令与写保护都走这里）。"""
    if not sys.stdin.isatty():
        print(f"\n[policy] 无交互终端，需要确认的操作已拒绝：{str(detail)[:200]}", file=sys.stderr)
        return False
    print(f"\n[policy] 需要确认（{kind}）：\n{detail}\n允许执行？[y/N] ", end="", flush=True)
    try:
        return input().strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def render_console(kind, data):
    if kind == "assistant_message":
        text = (data.get("content") or "").strip()
        if text:
            print(f"\n[assistant] {text}")
    elif kind == "tool_result":
        args = data.get("arguments")
        args_text = json.dumps(args, ensure_ascii=False)[:160] if args is not None else str(data.get("arguments_text", ""))[:160]
        print(f"\n[tool] {data['name']}({args_text})")
        for line in data.get("output", "").splitlines()[:40]:
            print("  " + line)
        if data.get("ok") is False:
            print("  [工具反馈错误，等待模型自纠]")
    elif kind == "steer_applied":
        print(f"\n[steer] 注入用户插话：{data['text'][:160]}")
    elif kind == "context_compact":
        print(f"\n[context] 已压缩 {data.get('freed_chars', 0)} 字符"
              f"（{'/'.join(data.get('levels') or [])}，折叠 {data.get('folded_steps', 0)} 步）")
    elif kind == "error":
        print(f"\n[error] {data['message']}", file=sys.stderr)
    elif kind == "done":
        print(f"\n[done] {data['stop_reason']}")


def cmd_run(args):
    settings = Settings()
    workspace = Path(args.cwd).resolve()
    if not workspace.is_dir():
        raise SystemExit(f"工作目录不存在：{workspace}")
    try:
        registry = build_registry({name.strip() for name in args.tools.split(",")} if args.tools else None)
    except ValueError as error:
        raise SystemExit(str(error))
    if not registry.names():
        raise SystemExit("没有可用工具。")
    try:
        runner = make_runner(args.backend, allow_local=args.backend == "local")
    except Exception as error:
        raise SystemExit(str(error))
    ctx = ToolContext(workspace=workspace, runner=runner, cancel=threading.Event(),
                      command_timeout=args.command_timeout, approve=terminal_approver)
    store = SessionStore(settings.data_dir / "sessions.sqlite3")
    session_id = uuid.uuid4().hex[:16]
    store.create(session_id, {"title": args.task[:80], "workspace": str(workspace),
                              "model": settings.model, "backend": args.backend,
                              "tools": registry.names(), "status": "running", "round": 1})

    def on_event(kind, data):
        store.event(session_id, kind, data)
        render_console(kind, data)

    if not settings.model_ready:
        raise SystemExit("未配置模型：请在 .env 设置 EASYCODE_MODEL / EASYCODE_BASE_URL / EASYCODE_API_KEY。")
    client = ChatCompletionsClient(model=settings.model, base_url=settings.base_url,
                                   api_key=settings.api_key, max_tokens=settings.max_tokens)
    memories = memory.MemoryStore(settings.data_dir / "memory").recall(workspace, args.task) \
        if settings.memory_enabled else []
    messages = [{"role": "system", "content": system_prompt(workspace, args.backend, memories)},
                {"role": "user", "content": args.task}]
    result = None
    try:
        result = agent_loop(messages=messages, client=client, tools=registry, ctx=ctx,
                            on_event=on_event, cancel=ctx.cancel,
                            steer_source=lambda: store.take_queued(session_id),
                            max_steps=args.max_steps, max_cost=args.max_cost,
                            max_seconds=args.max_seconds,
                            compactor=lambda items: context.compact(
                                items, budget=settings.context_budget, observed=_observed(client)),
                            emergency_fold=lambda items: context.fold_history(items,
                                                                              keep_recent_turns=1))
    finally:
        stop = result["stop_reason"] if result else "error"
        store.update(session_id, status=SESSION_STATUS.get(stop, stop),
                     tokens=dict(client.tokens), cached_tokens=client.cached_tokens,
                     cost=client.cost_estimate, calls=client.calls)
        client.close()
    print(json.dumps({"session": session_id, **result}, ensure_ascii=False))
    return 0 if result["stop_reason"] == "completed" else 1


def cmd_doctor(args):
    """环境体检：打印报告；返回 overall() 作退出码（有不通就 1，提醒不算失败）。"""
    settings = Settings()
    workspace = Path(args.cwd).resolve() if getattr(args, "cwd", None) else None
    items = check_all(settings, workspace=workspace)
    print(render(items))
    return overall(items)


def _ensure_utf8_stdio():
    """把 stdout/stderr 重配成 UTF-8（errors=replace），任何控制台代码页都不崩。

    西文 Windows 的 ANSI 代码页是 cp1252 之类：argparse/doctor 的中文帮助文案
    一打印就 UnicodeEncodeError 直接退出（产品缺陷，任何西文 Windows 用户可复现）。
    Python 3.7+ 的 TextIOWrapper.reconfigure 就地改编码即可；流可能为 None
    （pythonw、已分离进程）或没有 reconfigure（被换成的非文件流对象），跳过；
    已关闭的流 reconfigure 会抛 ValueError，也按"不帮它"处理。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def main():
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="EasyCode — 极简编程 agent（pi 式循环 + 工具 + 沙箱 bash）")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="在指定目录无界面执行一个任务")
    run.add_argument("task", help="任务描述")
    run.add_argument("--cwd", default=".", help="工作目录（默认当前目录）")
    run.add_argument("--backend", choices=["docker", "local"], default="docker",
                     help="bash 执行后端：docker 一次性加固容器（默认）/ local 本机直跑（仅可信目录）")
    run.add_argument("--tools", default="",
                     help="逗号分隔的工具子集（默认 read,bash,edit,write；ls/grep 需显式开启）")
    run.add_argument("--max-steps", type=int, default=200, help="工具轮次保险丝（pi 无此旋钮，这里默认宽松）")
    run.add_argument("--max-cost", type=float, default=None, help="人民币成本上限（按牌价估算）")
    run.add_argument("--max-seconds", type=int, default=1800, help="总时限秒数")
    run.add_argument("--command-timeout", type=int, default=60, help="单条命令默认秒数")
    serve = commands.add_parser("serve", help="启动 web 工作台")
    serve.add_argument("--port", type=int, default=8767)
    doctor_cmd = commands.add_parser(
        "doctor", help="环境体检：Python、Git、shell、Docker、模型、数据目录，哪里没就绪、怎么修一次说清")
    doctor_cmd.add_argument("--cwd", default=None, help="顺带检查这个工作目录（在不在、是不是 git 仓库；默认跳过）")
    args = parser.parse_args()
    if args.command == "run":
        sys.exit(cmd_run(args))
    if args.command == "doctor":
        sys.exit(cmd_doctor(args))
    import uvicorn
    from easycode.api import create_app
    uvicorn.run(create_app(Settings()), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
