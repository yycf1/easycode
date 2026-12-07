"""权限与安全校验：写保护名单、危险命令转人工确认、diff 边界。

三条规则各自独立、都能单独上线：

1. 写保护——`tests/**`、`pyproject.toml`、`.github/**`、`.env*`、`.git/**` 默认只读。
   拒写把错误文本当成工具结果回喂，模型自己换路径或向你请示，不崩循环。
2. 危险命令——正则表命中就转人工确认：`approval_request` 事件 + 循环阻塞等点头，
   超时按拒绝处理（宁可让 agent 换个做法，也不替用户按下破坏性回车）。
3. diff 边界——每轮把实际写过的路径与允许集合比对，越界进 `diff_summary` 标红。

注意：策略是"减小误伤"，不是沙箱。真隔离靠 containers（runners.py），这两层不互相
替代——用户可信目录可以关掉写保护，但关不掉容器。
"""
from __future__ import annotations

import fnmatch
import re

# 默认只读名单：这些是"改坏了最贵"的东西——测试、依赖声明、CI、密钥、版本库内部
DEFAULT_PROTECTED = ("tests/**", "test/**", "pyproject.toml", "setup.cfg", "tox.ini",
                     ".github/**", ".env", ".env.*", ".git/**")

# 危险命令表：(正则, 给用户看的原因)。命中即需要人工点头，不做"自动放行白名单"
DANGEROUS = (
    (re.compile(r"\bgit\s+push\b.*(--force|--force-with-lease|\s-f\b)", re.I), "强推远端"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.I), "丢弃本地改动"),
    (re.compile(r"\bchmod\s+(-[a-zA-Z]+\s+)*777\b", re.I), "全权限放开"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|k)?sh\b", re.I), "下载即执行"),
    (re.compile(r":\s*\(\s*\)\s*\{.*\|.*&.*\}", re.I), "fork 炸弹"),
    (re.compile(r"\b(mkfs(\.\w+)?|dd\s+[^\n]*of=/dev/)", re.I), "写裸设备"),
    (re.compile(r"\bshutdown\b|\breboot\b", re.I), "关机/重启"),
)


def _forced_recursive_rm(command) -> bool:
    """`rm` 同时带递归与强制（-rf / -r -f / --no-preserve-root）才算危险。

    单看 -r 会误伤 `rm -r build` 这类正常清理，单看 -f 也不该拦——两个一起才是
    "不问就删干净"。
    """
    for segment in re.split(r"[;&|\n]", command):
        if not re.search(r"\brm\b", segment, re.I):
            continue
        flags = [token for token in segment.split() if token.startswith("-") and not token.startswith("--")]
        joined = "".join(flags).lower()
        if ("r" in joined and "f" in joined) or "--no-preserve-root" in segment.lower():
            return True
    return False


class PolicyDenied(RuntimeError):
    """写保护拒绝：不是崩溃，是要回喂给模型的自纠信息。"""


def normalize(rel) -> str:
    text = str(rel or "").strip().replace("\\", "/")
    text = re.sub(r"/{2,}", "/", text)
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def matched_protection(rel, protected=DEFAULT_PROTECTED):
    """命中的只读规则（无命中返回 None）。`**` 在 fnmatch 里等价于跨层通配，够用。"""
    path = normalize(rel)
    if not path:
        return None
    for pattern in protected:
        if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.rstrip("/*")):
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
    """→ ("allow"|"need_confirm", 原因)。空命令按 allow 交给工具层报参数错。"""
    text = str(command or "")
    if _forced_recursive_rm(text):
        return "need_confirm", "递归强制删除"
    for pattern, reason in DANGEROUS:
        if pattern.search(text):
            return "need_confirm", reason
    return "allow", ""


def diff_boundary(written, protected=DEFAULT_PROTECTED) -> list[str]:
    """本会话写过的路径里，仍落在只读名单上的（越界）。正常情况下应为空。"""
    return [normalize(path) for path in written or [] if matched_protection(path, protected)]
