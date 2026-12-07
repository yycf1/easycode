"""会话改动记录：给直接在真实目录里干活的 agent 留下可核对、可退回的清单。

做法是在用户文件夹之外放一个专用 git 仓库（git_dir 由调用方指定），用
`--git-dir/--work-tree` 指向用户工作区拍快照：每次快照提交成一个 commit 并
挂到固定分支上，句柄即 commit 对象号，旧快照作为祖先始终可达、不会被 gc
清掉；清单就是两次快照树之间的差异，会话开始前用户已有的未提交改动不会混进来。

关键约束：用户工作区自己可能就是一个 git 仓库，本模块绝不能碰它的 .git——
所有命令都显式给出 --git-dir/--work-tree，并从子进程环境里**删除**（而不是
置空）继承的 GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE；确定性配置全部落在快照
仓库本地，压过全局配置。另在 <git_dir>/info/attributes 写入 `* -text -filter
-eol`（优先级最高），关掉行尾转换与 smudge/clean 过滤器，保证内容按字节
原样存取，CRLF 文件还原后仍是 CRLF，也不会被 LFS 之类改写。

已知边界（详见 docs/会话改动记录设计.md）：用户在会话期间自己改的文件会混进
清单，无法区分；被排除目录里的改动看不到；超过文件数上限的工作区退化为
不可用；二进制文件只记录变化，补丁里不显示内容。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

# 内置排除表：写进 <git_dir>/exclude 并经 core.excludesFile 生效；工作区自己的
# .gitignore 由 git 自动生效，这里只补与工具链相关的固定目录。
BUILTIN_EXCLUDES = (
    ".git/", ".easycode/", ".data/", ".venv/", "venv/", "node_modules/",
    "__pycache__/", ".pytest_cache/", ".ruff_cache/", ".mypy_cache/", ".tox/", ".idea/",
)

# 所有快照 commit 都挂在这条分支上：新快照是旧快照的子提交，历史快照因此始终可达。
SNAPSHOT_BRANCH = "refs/heads/changes"

_STDERR_MAX = 500  # 错误信息里 stderr 的截断长度
_DRIVE = re.compile(r"^[A-Za-z]:")  # Windows 盘符开头的路径一律视为绝对路径


class ChangeTrackingError(RuntimeError):
    """快照记录操作失败：git 命令非零退出，或 restore 收到不合法路径。"""


def _child_env() -> dict[str, str]:
    # git 靠 GIT_DIR 等环境变量定位仓库；继承下来的值（哪怕是空串）都会把命令
    # 引到别的仓库上，必须从子进程环境里删掉，只靠命令行参数显式指定。
    env = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    return env


def _posix(path: str) -> str:
    return path.replace("\\", "/")


class ChangeTracker:
    """用一个仓库外的 git 记录给 workspace 拍快照、出清单、打补丁、做还原。"""

    def __init__(self, workspace: Path | str, git_dir: Path | str, *,
                 max_files: int = 20000, timeout: float = 120):
        self.workspace = Path(workspace)
        self.git_dir = Path(git_dir)
        self.max_files = max_files
        self.timeout = timeout
        self.last_reason: str | None = None  # 上一次 snapshot 不可用时其原因
        self._git_exe = shutil.which("git")
        self.available: bool = self._git_exe is not None
        if self.available:
            self._ensure_repo()

    # ---- 内部机制 -----------------------------------------------------------

    def _run(self, args: list[str], *, timeout: float | None = None, check: bool = True,
             work_tree: bool = True) -> subprocess.CompletedProcess:
        """跑一条 git 命令；check 时非零退出抛 ChangeTrackingError（带退出码与截断的 stderr）。"""
        if not self.available or self._git_exe is None:
            raise ChangeTrackingError("找不到 git 可执行文件，无法操作快照记录")
        cmd = [self._git_exe, f"--git-dir={self.git_dir}"]
        if work_tree:  # git init 不接受 --work-tree，只在仓库建好后的命令里给
            cmd.append(f"--work-tree={self.workspace}")
        cmd.extend(args)
        proc = subprocess.run(cmd, cwd=self.workspace, env=_child_env(),
                              capture_output=True, timeout=timeout)
        if check and proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace").strip()
            if len(stderr) > _STDERR_MAX:
                stderr = stderr[:_STDERR_MAX] + "…(截断)"
            raise ChangeTrackingError(
                f"git {args[0]} 失败（退出码 {proc.returncode}）: {stderr or '(无 stderr)'}")
        return proc

    def _ensure_repo(self) -> None:
        """git_dir 不存在（或还不是仓库）就初始化裸仓库；配置全部写本地，压过全局配置。"""
        self.git_dir.mkdir(parents=True, exist_ok=True)
        if not (self.git_dir / "HEAD").exists():
            self._run(["init", "--bare", "--quiet"], work_tree=False)
        self._run(["symbolic-ref", "HEAD", SNAPSHOT_BRANCH])
        settings = {
            "core.autocrlf": "false",        # 进出都不做行尾转换，内容按字节存取
            "gc.auto": "0",                  # 快照历史不能被自动 gc 动
            "core.fsmonitor": "false",
            "core.untrackedCache": "false",
            "core.quotepath": "false",       # 非 ASCII 路径原样输出
            "core.excludesFile": (self.git_dir / "exclude").as_posix(),
            "core.hooksPath": (self.git_dir / "hooks").as_posix(),  # 不吃全局 hooks
            "commit.gpgsign": "false",
            "user.name": "easycode",         # 不依赖调用方的全局身份配置
            "user.email": "easycode@local",
        }
        for key, value in settings.items():
            self._run(["config", key, value])
        (self.git_dir / "exclude").write_text("\n".join(BUILTIN_EXCLUDES) + "\n", encoding="utf-8")
        info = self.git_dir / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* -text -filter -eol\n", encoding="utf-8")

    def _remaining(self, deadline: float) -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(cmd="git", timeout=self.timeout)
        return left

    # ---- 快照与查询 ---------------------------------------------------------

    def snapshot(self, label: str = "") -> str | None:
        """给整个工作区拍快照，成功返回 commit 对象号；不可用/超限/超时返回 None 并写 last_reason。"""
        self.last_reason = None
        if not self.available:
            self.last_reason = "git_not_found"
            return None
        deadline = time.monotonic() + self.timeout
        try:
            self._run(["add", "-A"], timeout=self._remaining(deadline))
            count = self._run(["ls-files", "-z"], timeout=self._remaining(deadline)).stdout.count(b"\0")
            if count > self.max_files:
                self.last_reason = "too_many_files"
                return None
            message = label.strip() or "工作区快照"
            self._run(["commit", "-q", "--allow-empty", "--no-verify", "-m", message],
                      timeout=self._remaining(deadline))
            return self._run(["rev-parse", "HEAD"], timeout=self._remaining(deadline)).stdout.decode().strip()
        except subprocess.TimeoutExpired:
            self.last_reason = "timeout"
            return None

    def changes(self, before: str, after: str) -> list[dict]:
        """两次快照之间的差异清单，按路径排序；路径为相对路径（正斜杠）。"""
        tokens = self._run(
            ["diff", "--name-status", "-z", "--no-renames", before, after]).stdout.split(b"\0")
        items: list[dict] = []
        for i in range(0, len(tokens) - 1, 2):  # -z 输出成对出现：状态、路径；末尾多一个空串
            path = tokens[i + 1].decode("utf-8")
            if path:
                kind = {"A": "added", "D": "deleted"}.get(tokens[i][:1].decode("ascii", "replace"), "modified")
                items.append({"path": path, "status": kind})
        items.sort(key=lambda item: item["path"])
        return items

    def file_bytes(self, tree: str, path: str) -> bytes | None:
        """快照 tree 里某个路径的原始字节；路径不存在返回 None。"""
        proc = self._run(["cat-file", "blob", f"{tree}:{_posix(path)}"], check=False)
        return proc.stdout if proc.returncode == 0 else None

    def file_text(self, tree: str, path: str) -> str | None:
        """同 file_bytes，但按 utf-8 解码（解不了的字节替换），便于直接展示。"""
        raw = self.file_bytes(tree, path)
        return None if raw is None else raw.decode("utf-8", "replace")

    def patch(self, before: str, after: str, paths: Iterable[str] | None = None) -> str:
        """两次快照间的统一差异文本；paths 为空表示全部改动。"""
        args = ["diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
                "--src-prefix=a/", "--dst-prefix=b/", before, after]
        if paths:
            args.append("--")
            args.extend(_posix(p) for p in paths)
        return self._run(args).stdout.decode("utf-8", "replace")

    # ---- 还原 ---------------------------------------------------------------

    def restore(self, tree: str, paths: Iterable[str]) -> list[str]:
        """把这些路径恢复成 tree 时的样子；tree 里没有的（会话新建）就删除。

        先校验全部路径再动手：只要有不合法的，抛 ChangeTrackingError 且一个文件不动。
        返回实际处理的路径（规范化为正斜杠相对路径）。
        """
        normalized = self._validate(paths)
        done: list[str] = []
        seen: set[str] = set()
        for path in normalized:
            if path in seen:
                continue
            seen.add(path)
            if self._run(["cat-file", "-e", f"{tree}:{path}"], check=False).returncode == 0:
                self._run(["checkout", tree, "--", path])  # 同时写回索引与工作区，字节原样
            else:
                target = self.workspace.joinpath(*path.split("/"))
                if target.is_symlink() or target.is_file():
                    target.unlink()
                self._run(["rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", path])
                self._prune_empty_dirs(target.parent)
            done.append(path)
        return done

    def _validate(self, paths: Iterable[str]) -> list[str]:
        """校验 restore 的路径：必须是相对路径，resolve 后仍落在工作区内（防 .. 与外指符号链接）。"""
        root = self.workspace.resolve()
        bad: list[str] = []
        normalized: list[str] = []
        for raw in paths:
            text = raw if isinstance(raw, str) else ""
            posix = _posix(text)
            parts = posix.split("/")
            ok = (bool(text.strip()) and not posix.startswith("/")
                  and not _DRIVE.match(posix) and ".." not in parts)
            clean = ""
            if ok:
                clean = str(PurePosixPath(*parts))  # 归一化掉 "//"、"./" 等写法
                ok = clean not in ("", ".")
            if ok:
                target = self.workspace.joinpath(*clean.split("/")).resolve()
                ok = target != root and target.is_relative_to(root)
            if ok:
                normalized.append(clean)
            else:
                bad.append(text if text else repr(raw))
        if bad:
            raise ChangeTrackingError(
                "restore 拒绝执行，以下路径不合法（未改动任何文件）: " + ", ".join(bad))
        return normalized

    def _prune_empty_dirs(self, start: Path) -> None:
        """删文件后把变空的父目录一并删掉，只删到工作区根为止。"""
        root = self.workspace.resolve()
        current = start
        while True:
            try:
                current = current.resolve()
            except OSError:
                return
            if current == root or not current.is_relative_to(root):
                return
            try:
                current.rmdir()  # 非空目录 rmdir 会失败，就地停下
            except OSError:
                return
            current = current.parent
