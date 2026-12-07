"""内置工具：read / write / edit / bash（默认）+ ls / grep（--tools 显式开启）。

接口对齐 pi：read 带 1 起始 offset/limit（默认 2000 行）；write 新建或整文件重写
（自动建父目录）；edit 的 old 必须精确且唯一匹配（外科手术式修改）；bash 的
command + 可选 timeout，非零退出码是反馈不是错误。执行后端由 ToolContext.runner
决定（Docker 加固容器或可信本机）——这是 EasyCode 相对 pi 默认 YOLO 的差异点。

安全边界刻意收敛为一条：所有路径必须落在工作目录内（read/write/edit/ls/grep 同源
校验）；不做文件类型/扩展名白名单——通用编程 agent 面对的是任意目录。
"""
from __future__ import annotations

from pathlib import Path

import easycode.policy as policy
from easycode.tools import Registry, Tool

SKIP_DIRS = {".git", "__pycache__", ".easycode", "node_modules", ".venv", ".pytest_cache"}


def _resolve(workspace: Path, path: str) -> Path:
    candidate = (workspace / path).resolve()
    if not candidate.is_relative_to(workspace):
        raise ValueError(f"路径越界：{path}")
    return candidate


def _rel(workspace: Path, path: Path) -> str:
    return str(path.relative_to(workspace)).replace("\\", "/")


def _protected(ctx):
    """会话可覆盖只读名单（测试、特殊项目）；None 表示用 policy 的默认名单。"""
    return policy.DEFAULT_PROTECTED if ctx.protected is None else ctx.protected


DEFAULT_RULE_LABEL = "默认只读规则（测试/依赖声明/CI/密钥）"


def _rule_label(pattern):
    """给用户与模型看的规则名：默认规则用统称，自定义名单显示命中的模式。

    合并后的 policy.matched_protection 对默认名单返回规则名 DEFAULT_RULE_NAME
    （不再是具体模式），旧名单里的模式也要认——两条路都归到同一个统称。
    """
    if pattern == policy.DEFAULT_RULE_NAME or pattern in policy.DEFAULT_PROTECTED:
        return DEFAULT_RULE_LABEL
    return f"自定义只读规则（{pattern}）"


def _guard_write(ctx, rel):
    """写前策略校验：命中只读名单时，有确认通道先问用户（同意后本轮放行），没有就照旧直接拒写。

    - 未命中名单的路径在这里什么都不做，绝不弹确认；
    - 用户同意的路径记进 ctx.approved（本轮内再改不再问），拒绝/超时的记进 ctx.denied；
    - 必须在动文件之前问，拒绝时一个字节都不写。
    """
    hit = policy.matched_protection(rel, _protected(ctx))
    if hit is None:
        return
    if rel in ctx.approved:  # 本轮用户已同意过这条路径，不再重复打扰
        return
    if ctx.approve is None:  # 没有确认通道：保持原样，拒写并记入 denied（供 diff_summary 标红）
        if rel not in ctx.denied:
            ctx.denied.append(rel)
        policy.check_write(rel, _protected(ctx))  # 命中名单必抛，消息本身就是给模型的自纠说明
        return
    if ctx.approve("write", f"{rel}：{_rule_label(hit)}"):
        if rel not in ctx.approved:
            ctx.approved.append(rel)
        return
    if rel not in ctx.denied:
        ctx.denied.append(rel)
    raise policy.PolicyDenied(
        f"没有获得同意修改 {rel}：它属于只读范围（{_rule_label(hit)}）。"
        "请改用其它路径，或请用户手工修改；不要原样重试。")


def _record_write(ctx, rel):
    if rel not in ctx.written:
        ctx.written.append(rel)


# ---- read --------------------------------------------------------------------

READ_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "相对于工作目录的文件路径"},
        "offset": {"type": "integer", "minimum": 1, "description": "起始行（1 起始），默认 1"},
        "limit": {"type": "integer", "minimum": 1, "description": "读取行数，默认 2000"},
    },
    "required": ["path"],
}


def read_tool():
    def run(args, ctx):
        path = _resolve(ctx.workspace, str(args.get("path", "")))
        if not path.is_file():
            raise ValueError(f"文件不存在或不是普通文件：{args.get('path')}")
        offset = max(1, int(args.get("offset") or 1))
        limit = max(1, min(int(args.get("limit") or 2000), 5000))
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        window = lines[offset - 1:offset - 1 + limit]
        numbered = "\n".join(f"{offset + index:>6}\t{line}" for index, line in enumerate(window))
        details = {"path": _rel(ctx.workspace, path), "start": offset,
                   "end": offset + len(window) - 1, "total_lines": len(lines),
                   "truncated": offset - 1 + limit < len(lines)}
        output = numbered or "（空文件或范围为空）"
        if details["truncated"]:  # 还有没显示的行：明确告诉模型从哪里接着读
            output += (f"\n…（共 {len(lines)} 行，本次显示 {offset}–{details['end']} 行；"
                       f"继续读用 offset={details['end'] + 1}）")
        return output, details

    return Tool(name="read", description="读取工作目录内一个文本文件；默认前 2000 行，可用 offset/limit 翻页。",
                parameters=READ_PARAMETERS, run=run)


# ---- write -------------------------------------------------------------------

WRITE_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "相对于工作目录的文件路径"},
        "content": {"type": "string", "description": "完整文件内容（UTF-8 文本）"},
    },
    "required": ["path", "content"],
}


def write_tool():
    def run(args, ctx):
        path = _resolve(ctx.workspace, str(args.get("path", "")))
        rel = _rel(ctx.workspace, path)
        _guard_write(ctx, rel)
        content = str(args.get("content", ""))
        existed = path.is_file()
        before = path.read_text(encoding="utf-8", errors="replace") if existed else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        _record_write(ctx, rel)
        action = "覆盖" if existed else "创建"
        return f"已{action} {rel}（{len(content)} 字符，{len(content.splitlines())} 行）", {
            "path": rel, "created": not existed, "chars": len(content),
            "before_lines": len(before.splitlines()), "before_chars": len(before),
            "before_head": "\n".join(before.splitlines()[:50])}

    return Tool(name="write", description="把完整内容写入工作目录内一个文件：新建或整体重写（自动创建父目录）；局部修改请用 edit。",
                parameters=WRITE_PARAMETERS, run=run)


# ---- edit --------------------------------------------------------------------

EDIT_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "相对于工作目录的文件路径"},
        "old": {"type": "string", "description": "要被替换的原文片段（必须逐字符精确匹配且全文唯一）"},
        "new": {"type": "string", "description": "替换后的新片段"},
    },
    "required": ["path", "old", "new"],
}


def edit_tool():
    def run(args, ctx):
        path = _resolve(ctx.workspace, str(args.get("path", "")))
        rel = _rel(ctx.workspace, path)
        if not path.is_file():
            raise ValueError(f"文件不存在或不是普通文件：{args.get('path')}")
        _guard_write(ctx, rel)
        old, new = str(args.get("old", "")), str(args.get("new", ""))
        if not old:
            raise ValueError("old 不能为空。")
        text = path.read_text(encoding="utf-8", errors="replace")
        count = text.count(old)
        if count == 0:
            raise ValueError("old 在文件中未找到；请先 read 确认精确内容（含空白与缩进）。")
        if count > 1:
            # 多匹配时直接给出首处位置与上下文，省掉模型再 read 一圈的往返
            first = text.index(old)
            line = text.count("\n", 0, first) + 1
            preview = text.splitlines()[line - 1].strip()[:120]
            raise ValueError(f"old 匹配 {count} 处，需要唯一匹配；首处在第 {line} 行：{preview}。"
                             "请扩大上下文片段（带上相邻行）后重试。")
        path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")
        _record_write(ctx, rel)
        return f"已修改 {rel}（替换 1 处，{len(old)} → {len(new)} 字符）", {
            "path": rel, "replacements": 1, "old": old, "new": new}

    return Tool(name="edit", description="对工作目录内一个文件做精确替换：old 必须逐字符匹配且全文唯一；适合外科手术式小修改。",
                parameters=EDIT_PARAMETERS, run=run)


# ---- bash --------------------------------------------------------------------

BASH_PARAMETERS = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "要执行的 shell 命令（在工作目录内执行）"},
        "timeout": {"type": "integer", "minimum": 1, "description": "秒数上限，默认 60"},
    },
    "required": ["command"],
}


def bash_tool():
    def run(args, ctx):
        if ctx.runner is None:
            raise ValueError("当前会话没有可用的命令执行后端。")
        command = str(args.get("command", "")).strip()
        if not command:
            raise ValueError("command 不能为空。")
        decision, reason = policy.guard_command(command)
        if decision == "need_confirm":  # 危险命令不直接执行，转人工点头（默认超时即拒绝）
            if ctx.approve is None:
                raise ValueError(f"这条命令被判定为危险操作（{reason}），当前会话没有确认通道；"
                                 "请换一种更安全的做法，或让用户手工执行。")
            if not ctx.approve("bash", command):
                raise ValueError(f"用户拒绝执行该命令（{reason}）；请换一种做法，不要原样重试。")
        timeout = max(1, min(int(args.get("timeout") or ctx.command_timeout), 600))
        result = ctx.runner.run_command(ctx.workspace, command, timeout,
                                        cancel=ctx.cancel, image=ctx.image)
        details = {"exit_code": result["exit_code"], "seconds": result["seconds"],
                   "timed_out": result["timed_out"], "cancelled": result["cancelled"],
                   "output_limited": result["output_limited"],
                   "stdout": result["stdout"][-4000:], "stderr": result["stderr"][-2000:]}
        head = f"exit {result['exit_code']}" + ("（超时被终止）" if result["timed_out"] else "")
        output = head + ("\n--- stdout ---\n" + result["stdout"] if result["stdout"] else "") \
                      + ("\n--- stderr ---\n" + result["stderr"] if result["stderr"] else "")
        return output, details

    return Tool(name="bash", description="在工作目录执行一条 shell 命令并返回 stdout/stderr 与退出码；非零退出码不是错误，是反馈。",
                parameters=BASH_PARAMETERS, run=run)


# ---- ls（可选）----------------------------------------------------------------

LS_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "相对于工作目录的子目录，默认根目录"},
    },
}


def ls_tool():
    def run(args, ctx):
        base = _resolve(ctx.workspace, str(args.get("path") or "."))
        if not base.is_dir():
            raise ValueError(f"目录不存在：{args.get('path') or '.'}")
        entries = sorted(base.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        lines = [entry.name + ("/" if entry.is_dir() else "") for entry in entries]
        return ("\n".join(lines) or "（空目录）"), {"path": _rel(ctx.workspace, base) or ".",
                                                   "count": len(lines)}

    return Tool(name="ls", description="列出一个目录的直接条目（目录带 / 后缀）；看全仓结构请配合 bash。",
                parameters=LS_PARAMETERS, run=run)


# ---- grep（可选）---------------------------------------------------------------

GREP_PARAMETERS = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "description": "要查找的文本（大小写不敏感的子串匹配）"},
        "path": {"type": "string", "description": "搜索起点（文件或目录），默认整个工作目录"},
        "max_hits": {"type": "integer", "minimum": 1,
                     "description": "命中数上限，默认 200（上限 2000）；命中多时用更长的 pattern 缩小范围"},
    },
    "required": ["pattern"],
}


def grep_tool():
    def run(args, ctx):
        pattern = str(args.get("pattern", ""))
        if not pattern:
            raise ValueError("pattern 不能为空。")
        cap = max(1, min(int(args.get("max_hits") or 200), 2000))
        base = _resolve(ctx.workspace, str(args.get("path") or "."))
        needle = pattern.casefold()
        hits, searched = [], 0
        files = [base] if base.is_file() else (
            path for path in base.rglob("*") if path.is_file()
            and not (set(path.parts) & SKIP_DIRS or any(part in SKIP_DIRS for part in path.parts)))
        truncated = False
        for path in files:
            searched += 1
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for number, line in enumerate(lines, 1):
                if needle in line.casefold():
                    hits.append(f"{_rel(ctx.workspace, path)}:{number}: {line.strip()[:200]}")
                    if len(hits) >= cap:
                        break
            if len(hits) >= cap:
                truncated = True
                break
        header = f"共 {len(hits)} 处命中（扫描 {searched} 个文件）" if hits else "没有命中"
        body = "\n".join(hits) + (f"\n…（命中超过 {cap} 条，已截断；用更长的 pattern 或 max_hits 收窄）"
                                  if truncated else "")
        return (header + ("\n" + body if hits else "")), {
            "hits": len(hits), "searched_files": searched, "max_hits": cap, "truncated": truncated}

    return Tool(name="grep", description="在整个工作目录按子串查找文本（大小写不敏感），返回 文件:行号: 内容 列表。",
                parameters=GREP_PARAMETERS, run=run)


# ---- 装配 ----------------------------------------------------------------------

# pi 对齐：默认四工具；ls/grep 属可选只读加速器，用 --tools 显式开启。
DEFAULT_TOOL_NAMES = ("read", "bash", "edit", "write")
TOOL_FACTORIES = {"read": read_tool, "bash": bash_tool, "edit": edit_tool, "write": write_tool,
                  "ls": ls_tool, "grep": grep_tool}


def build_registry(names=None):
    """names=None → 默认四工具；否则按集合装配（未知名报错，交 CLI 转为友好退出）。"""
    if names is None:
        names = set(DEFAULT_TOOL_NAMES)
    unknown = set(names) - set(TOOL_FACTORIES)
    if unknown:
        raise ValueError(f"未知工具：{'、'.join(sorted(unknown))}；可用：{'、'.join(TOOL_FACTORIES)}")
    registry = Registry()
    for name, factory in TOOL_FACTORIES.items():
        if name in names:
            registry.register(factory())
    return registry
