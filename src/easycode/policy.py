"""权限与安全校验：写保护名单、危险命令转人工确认、diff 边界。

三条规则各自独立、都能单独上线：

1. 写保护——按路径**结构**判断：任意一层叫 `tests`/`test` 的目录、测试文件命名
   （`test_*.py` / `*_test.py` / `*.spec.ts` / `conftest.py` 等）、根目录的依赖与
   测试配置、`.github/**`、`.git/**`、`.env*`（示例文件除外）默认只读。
   拒写把错误文本当成工具结果回喂，模型自己换路径或向你请示，不崩循环。
2. 危险命令——规则表命中就转人工确认：`approval_request` 事件 + 循环阻塞等点头，
   超时按拒绝处理（宁可让 agent 换个做法，也不替用户按下破坏性回车）。
   命令先按引号拆分：引号外没有解释器入口（python/bash/eval/xargs…）时，引号内
   只是普通文字（`echo "rm -rf /"` 不该弹卡）；有入口才递归进引号里查（最多 3 层，
   `python -c 'os.system("rm -rf build")'` 这类套壳藏不住）。`--force-with-lease`
   是比 `--force` 更安全的强推方式，放行。
3. diff 边界——每轮把实际写过的路径与允许集合比对，越界进 `diff_summary` 标红。

注意：策略是"减小误伤"，不是沙箱。真隔离靠 containers（runners.py），这两层不互相
替代——用户可信目录可以关掉写保护，但关不掉容器。
"""
from __future__ import annotations

import fnmatch
import re

# 默认只读名单：调用方传这个对象（或与之相等的一份拷贝）时启用上面的结构化默认规则；
# 传空元组什么都不保护；传自定义模式则只按模式匹配。名字保留是为了调用方兼容。
DEFAULT_PROTECTED = ("tests/**", "test/**", "pyproject.toml", "setup.cfg", "tox.ini",
                     ".github/**", ".env", ".env.*", ".git/**")

# ---- 默认只读规则（按路径结构，不区分大小写） --------------------------------------

_DEFAULT_DIR_NAMES = {"tests", "test"}
_DEFAULT_NAME_PATTERNS = ("test_*.py", "*_test.py", "*_test.go", "conftest.py",
                          "*.test.js", "*.test.ts", "*.test.tsx", "*.spec.ts", "*.spec.js")
_DEFAULT_ROOT_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini")
_ENV_SAMPLE_NAMES = {".env.example", ".env.sample", ".env.template"}
DEFAULT_RULE_NAME = "默认只读规则（测试/依赖声明/CI/密钥）"


def _default_protected(path: str) -> bool:
    """路径结构判断：目录层、文件名模式、根目录配置、.github/.git/.env。"""
    low = path.lower()
    parts = low.split("/")
    if parts[0] in (".git", ".github"):
        return True
    dirs, name = parts[:-1], parts[-1]
    if any(d in _DEFAULT_DIR_NAMES for d in dirs):
        return True
    if not dirs:
        if name in _DEFAULT_ROOT_FILES:
            return True
        if name == ".env" or (name.startswith(".env.") and name not in _ENV_SAMPLE_NAMES):
            return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _DEFAULT_NAME_PATTERNS)


# ---- 危险命令表 ----------------------------------------------------------------

# 解释器/执行入口：引号外出现这些词时，才对引号内的内容递归检查（最多 3 层）。
_INTERPRETER_RE = re.compile(
    r"(?<![\w.])((?:python3?|py|node|deno|bun|zsh|bash|sh|powershell|pwsh|cmd|perl|ruby"
    r"|php|eval|xargs)|os\.system|subprocess)(?![\w])", re.I)

_QUOTE_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_SEGMENT_SPLIT = r"[;&|\n]"

# 不依赖引号拆分的规则：(正则, 原因)。
DANGEROUS = (
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.I), "丢弃本地改动"),
    (re.compile(r"\bchmod\s+(-[a-zA-Z]+\s+)*777\b", re.I), "全权限放开"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|k)?sh\b", re.I), "下载即执行"),
    (re.compile(r":\s*\(\s*\)\s*\{.*\|.*&.*\}", re.I), "fork 炸弹"),
    (re.compile(r"\b(mkfs(\.\w+)?|dd\s+[^\n]*of=/dev/)", re.I), "写裸设备"),
    (re.compile(r"\bshutdown\b|\breboot\b", re.I), "关机/重启"),
)

# 只在引号内的代码里认的破坏标记（引号外是文字，不查）。
_QUOTED_CODE_MARKERS = (
    (re.compile(r"\brmtree\s*\(", re.I), "引号内代码递归删除"),
    (re.compile(r"\brmSync\s*\(", re.I), "引号内代码删除文件"),
    (re.compile(r"\brimraf\b", re.I), "引号内代码删除文件"),
    (re.compile(r"\bunlinkSync\s*\(", re.I), "引号内代码删除文件"),
    (re.compile(r"\bRemove-Item\b", re.I), "引号内代码删除文件"),
    (re.compile(r"\brm\s+-[a-z]*r", re.I), "引号内代码删除文件"),
)


def _rm_forced_recursive(segment) -> bool:
    """`rm` 同时带递归与强制才算危险：短选项合并写法（-rf/-fr/-r -f）与长选项
    （--recursive/--force）及交叉组合都算；单 -r 或单 -f 不拦，避免误伤正常清理。"""
    for part in re.split(_SEGMENT_SPLIT, segment):
        if not re.search(r"(?<![\w.-])rm(?![\w-])", part, re.I):
            continue
        shorts = "".join(token for token in part.split()
                         if token.startswith("-") and not token.startswith("--")).lower()
        longs = " ".join(token for token in part.split() if token.startswith("--")).lower()
        has_recurse = "r" in shorts or "--recursive" in longs
        has_force = "f" in shorts or "--force" in longs
        if (has_recurse and has_force) or "--no-preserve-root" in part.lower():
            return True
    return False


def _git_push_forced(segment) -> bool:
    """真正的强推（--force / -f）。--force-with-lease 是带保险的强推，放行；
    注意它含有 --force 子串，必须先排除再判。"""
    for part in re.split(_SEGMENT_SPLIT, segment):
        if not re.search(r"\bgit\s+push\b", part, re.I):
            continue
        if "--force-with-lease" in part.lower():
            continue
        if re.search(r"--force\b|\s-f\b|-{2,}f\b", part, re.I):
            return True
    return False


def _segment_reason(segment, from_quote: bool) -> str:
    """单段命令的命中原因（空串表示放行）。"""
    if _rm_forced_recursive(segment):
        return "递归强制删除"
    if _git_push_forced(segment):
        return "强推远端"
    rules = [
        # Windows / PowerShell 递归删除：Remove-Item/ri/del/rd/rmdir 带 -Recurse 或 /s
        (re.compile(r"\b(Remove-Item|ri|del|rd|rmdir)\b[^;&|\n]*"
                    r"(?:-[r]ecurse\b|(?:\s|^)/s\b)", re.I), "递归删除文件"),
        # git clean 带 -f 才拦；-n 是预演，放行
        (re.compile(r"\bgit\s+clean\b[^;&|\n]*\s-[a-z]*f", re.I), "强制清理未跟踪文件"),
        # 整棵工作区的丢弃（路径部分就是 "."）；单文件的 checkout -- path 放行
        (re.compile(r"\bgit\s+(?:checkout|restore)\b[^;&|\n]*\.\s*$", re.I), "丢弃整个工作区改动"),
        # 强制删除分支（小写 -d 是安全删除，放行）
        (re.compile(r"\bgit\s+branch\b[^;&|\n]*\s-D\b"), "强制删除分支"),
        (re.compile(r"\bgit\s+push\b[^;&|\n]*\s--delete\b", re.I), "删除远端分支"),
        (re.compile(r"\bgit\s+push\b(?![^;&|\n]*--force-with-lease)[^;&|\n]*\s:[^\s/]*\S", re.I),
         "删除远端分支"),
        # 丢弃贮藏
        (re.compile(r"\bgit\s+stash\s+(?:drop|clear)\b", re.I), "丢弃贮藏"),
        # find 批量删除
        (re.compile(r"\bfind\b[^;&|\n]*-delete\b", re.I), "批量删除文件"),
        (re.compile(r"\bfind\b[^;&|\n]*-exec(?:dir)?\s+['\"]?\s*rm\b", re.I), "批量删除文件"),
    ]
    for pattern, reason in rules:
        if pattern.search(segment):
            return reason
    for pattern, reason in DANGEROUS:
        if pattern.search(segment):
            return reason
    if from_quote:
        for pattern, reason in _QUOTED_CODE_MARKERS:
            if pattern.search(segment):
                return reason
    return ""


def _eval_fetch(segment) -> bool:
    """eval 后接命令替换（$(...) 或反引号），且内容里有 curl/wget：下载即执行。"""
    for match in re.finditer(r"\beval\b[^\n]*?(\$\((.*?)\)|`([^`]*)`)", segment, re.I):
        inner = match.group(2) or match.group(3) or ""
        if re.search(r"\b(curl|wget)\b", inner, re.I):
            return True
    return False


def _split_quotes(text) -> tuple[str, list[str]]:
    """→ (引号外文本, 引号内各段)。不配对的引号按普通文字留在引号外。"""
    outside, quoted, last = [], [], 0
    for match in _QUOTE_RE.finditer(text):
        outside.append(text[last:match.start()])
        quoted.append(match.group(1) if match.group(1) is not None else match.group(2))
        last = match.end()
    outside.append(text[last:])
    return "".join(outside), quoted


def _check_targets(text, depth=3) -> list[tuple[str, bool]]:
    """→ [(待查文本, 是否来自引号)]。引号外没有解释器入口时引号内不查（只是文字）。"""
    outside, quoted = _split_quotes(text)
    targets = [(outside, False)]
    if quoted and depth > 0 and _INTERPRETER_RE.search(outside):
        for piece in quoted:
            targets.extend((piece, True) for piece, _ in _check_targets(piece, depth - 1))
    return targets


class PolicyDenied(RuntimeError):
    """写保护拒绝：不是崩溃，是要回喂给模型的自纠信息。"""


def normalize(rel) -> str:
    text = str(rel or "").strip().replace("\\", "/")
    text = re.sub(r"/{2,}", "/", text)
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _using_default_rules(protected) -> bool:
    """传 DEFAULT_PROTECTED 本身（或内容相同的一份拷贝）→ 用结构化默认规则。"""
    if protected is None:
        return True
    return protected is DEFAULT_PROTECTED or tuple(protected) == DEFAULT_PROTECTED


def matched_protection(rel, protected=DEFAULT_PROTECTED):
    """命中的只读规则（无命中返回 None）。

    默认名单按路径结构判断（tests 目录、测试文件命名、根配置、.github/.git/.env）；
    自定义模式大小写不敏感地做 fnmatch 匹配，不再叠加默认规则；空元组不保护。
    """
    path = normalize(rel)
    if not path:
        return None
    if _using_default_rules(protected):
        return DEFAULT_RULE_NAME if _default_protected(path) else None
    low = path.lower()
    for pattern in tuple(protected or ()):
        low_pattern = str(pattern).lower()
        if fnmatch.fnmatchcase(low, low_pattern) or fnmatch.fnmatchcase(low, low_pattern.rstrip("/*")):
            return pattern
    return None


def check_write(rel, protected=DEFAULT_PROTECTED) -> None:
    """写前校验；命中只读名单抛 PolicyDenied（消息本身就是给模型看的说明）。"""
    hit = matched_protection(rel, protected)
    if hit:
        raise PolicyDenied(f"策略拒绝写入 {normalize(rel)}：命中只读名单（{hit}）。"
                           "这类文件默认只读，请改用其它路径，或让用户手工确认后再改。")


def writable(rel, protected=DEFAULT_PROTECTED) -> bool:
    return matched_protection(rel, protected) is None


def guard_command(command) -> tuple[str, str]:
    """→ ("allow"|"need_confirm", 原因)。空命令按 allow 交给工具层报参数错。

    命令按引号拆段：只有引号外出现解释器/执行入口时才递归查引号内（最多 3 层）；
    否则引号内容当普通文字——`echo "rm -rf /"`、`git commit -m 'fix shutdown bug'`
    不该弹卡。
    """
    text = str(command or "")
    if not text.strip():
        return "allow", ""
    targets = _check_targets(text)
    for segment, from_quote in targets:
        reason = _segment_reason(segment, from_quote)
        if reason:
            return "need_confirm", reason
    eval_seen = any(_INTERPRETER_RE.search(segment) for segment, _ in targets)
    if eval_seen and _eval_fetch(text):
        return "need_confirm", "下载即执行"
    return "allow", ""


def diff_boundary(written, protected=DEFAULT_PROTECTED) -> list[str]:
    """本会话写过的路径里，仍落在只读名单上的（越界）。正常情况下应为空。"""
    return [normalize(path) for path in written or [] if matched_protection(path, protected)]
