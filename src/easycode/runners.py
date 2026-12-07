"""bash 命令执行后端：加固容器与本地直跑两种后端。

默认 Docker 一次性加固容器：断网、非 root、系统层只读、CPU/内存/进程数受限；
--read-only 只锁容器根文件系统，工作目录的 bind mount 保持可写（Windows/9p 上
已实测 uid 10001 的写入落在宿主机）。这是相对 pi 默认 YOLO 的刻意差异——pi 作者
的建议是"不放心就进容器"，EasyCode 直接把容器做成了默认项。
可信目录可切本机直跑（LocalRunner，必须显式 allow_local）。Windows 上本机直跑优先用
Git for Windows 自带的 Git Bash（POSIX 语法，模型按习惯写的命令能直接跑通），找不到
才退回 cmd /c；环境变量 EASYCODE_SHELL 可显式指定。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import uuid

LOCAL_SHELL_ENV = "EASYCODE_SHELL"

# local_shell() 的进程内缓存；键含 EASYCODE_SHELL 的值，改了环境变量结果跟着变。
_LOCAL_SHELL_CACHE: dict[str, str | None] = {}


class ExecutionUnavailable(RuntimeError):
    pass


def process(argv, *, cwd, timeout, env=None, cancel=None):
    """Bounded log files prevent unbounded pipe buffers; kill the process tree on timeout/cancel."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err, stdin=subprocess.DEVNULL, **kwargs)
        timed_out = cancelled = False
        output_limited = False
        while child.poll() is None:
            timed_out = time.monotonic() - started > timeout
            cancelled = bool(cancel and cancel.is_set())
            output_limited = os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > 2_000_000
            if timed_out or cancelled or output_limited:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True, timeout=10)
                else:
                    import signal
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                child.kill()
                break
            time.sleep(0.05)
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        output_limited = output_limited or os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > 2_000_000
        def output(handle):
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 12000))
            return handle.read(12000).decode("utf-8", errors="replace")
        return {"exit_code": child.returncode, "timed_out": timed_out, "cancelled": cancelled,
                "output_limited": output_limited, "stdout": output(out), "stderr": output(err),
                "seconds": round(time.monotonic() - started, 3), "command": argv}


def _git_install_root():
    """由 git --exec-path 推导 Git 安装根目录；git 不存在或执行失败按没找到处理，返回 None。"""
    git = shutil.which("git")
    if not git:
        return None
    try:
        probe = subprocess.run([git, "--exec-path"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    exec_path = (probe.stdout or "").strip()
    if probe.returncode != 0 or not exec_path:
        return None
    parts = os.path.normpath(exec_path).split(os.sep)
    # Git for Windows 布局：<root>/mingw64/libexec/git-core（老版本是 usr/libexec/git-core）
    for marker in ("mingw64", "mingw32", "usr"):
        if marker in parts:
            return os.sep.join(parts[:parts.index(marker)]) or os.sep
    # 兜底：<root>/libexec/git-core
    return os.sep.join(parts[:-2]) if len(parts) >= 3 else None


def _is_wsl_bash(path):
    """C:\\Windows\\System32\\bash.exe（及 Sysnative 视图）是 WSL 启动器：会把命令跑进
    Linux 子系统、工作目录路径也对不上，明确不采用。"""
    lowered = os.path.normpath(path).lower()
    return lowered.endswith(("system32\\bash.exe", "sysnative\\bash.exe"))


def _resolve_local_shell(env_value):
    """local_shell() 的实际解析：EASYCODE_SHELL → git 推导的 Git Bash → None（Windows 退 cmd，POSIX 用 /bin/sh）。"""
    if env_value:
        candidate = os.path.normpath(env_value.strip())
        # 指向不存在的文件（或是 WSL 启动器）就忽略，继续往下找，不报错崩溃
        if candidate and os.path.isfile(candidate) and not _is_wsl_bash(candidate):
            return candidate
    if os.name != "nt":
        return None
    root = _git_install_root()
    if root:
        for relative in ("bin/bash.exe", "usr/bin/bash.exe"):
            candidate = os.path.normpath(os.path.join(root, relative))
            if os.path.isfile(candidate) and not _is_wsl_bash(candidate):
                return candidate
    return None


def local_shell():
    """本机直跑用的 shell 可执行文件，找不到返回 None。

    优先级：环境变量 EASYCODE_SHELL（须指向存在的文件）→ 由 git --exec-path 推导的
    Git Bash（bin/bash.exe，再 usr/bin/bash.exe）→ None。Windows 上明确不采用
    System32 下的 bash.exe。解析结果按进程缓存（git --exec-path 要起子进程），
    缓存键包含 EASYCODE_SHELL 的值。
    """
    key = os.environ.get(LOCAL_SHELL_ENV, "")
    if key not in _LOCAL_SHELL_CACHE:
        _LOCAL_SHELL_CACHE[key] = _resolve_local_shell(key)
    return _LOCAL_SHELL_CACHE[key]


def _shell_argv(command, shell=None):
    if shell is None:
        shell = local_shell()
    if shell:
        # --noprofile --norc：不读用户的 .bashrc/.profile，执行结果可复现
        return [shell, "--noprofile", "--norc", "-c", command]
    return ["cmd", "/c", command] if os.name == "nt" else ["/bin/sh", "-c", command]


def _shell_label(shell):
    if shell:
        return "bash"
    return "cmd" if os.name == "nt" else "sh"


class LocalRunner:
    name = "local"

    def __init__(self, *, allowed=False):
        if not allowed:
            raise ExecutionUnavailable("本地执行需要明确启用；仅适用于可信目录，不提供容器隔离。")

    def run_command(self, workspace, command, timeout, *, cancel=None, image=None):
        """Arbitrary shell command on the trusted host; environment secrets are filtered out."""
        env = {k: v for k, v in os.environ.items()
               if not any(s in k.upper() for s in ["KEY", "TOKEN", "SECRET", "PASSWORD"])}
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"})
        shell = local_shell()
        result = process(_shell_argv(command, shell), cwd=workspace, timeout=timeout, env=env, cancel=cancel)
        result["isolation"] = "trusted_local_only"
        result["shell"] = _shell_label(shell)
        return result


class DockerRunner:
    name = "docker"

    def __init__(self, *, check=True):
        if check:
            if not shutil.which("docker"):
                raise ExecutionUnavailable("未安装 Docker；请安装并启动 Docker，或为可信目录明确选择本地执行。")
            ping = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=15)
            if ping.returncode:
                raise ExecutionUnavailable("Docker 服务不可用，请先启动 Docker Desktop。")

    @staticmethod
    def command_run(workspace, command, image, name):
        """One-shot hardened container; the workspace mount is writable, argv is arbitrary.

        --read-only only locks the container's root filesystem; the bind mount stays writable
        (verified on Windows/9p: uid 10001 writes land on the host, root-fs writes are refused).
        POSIX 上容器以宿主 uid:gid 运行（root 仍用镜像内置的 10001）——这样容器写出的
        工作区文件属主是宿主用户，用户自己能改能删；仍是非 root。
        The workspace is the user's real directory — the agent may wreck it, history is in
        the session store, files are under the user's own version control.
        """
        if os.name == "nt":
            user = "10001:10001"  # Windows 没有 os.getuid，沿用镜像内置用户
        else:
            uid, gid = os.getuid(), os.getgid()
            user = "10001:10001" if uid == 0 else f"{uid}:{gid}"
        return ["docker", "run", "--rm", "--pull", "never", "--name", name, "--network", "none",
                "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", user, "--cpus", "1", "--memory", "512m", "--pids-limit", "64",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                "--mount", f"type=bind,source={workspace.resolve()},target=/workspace",
                "--workdir", "/workspace", "--env", "PYTHONDONTWRITEBYTECODE=1",
                image, "sh", "-c", command]

    def run_command(self, workspace, command, timeout, *, cancel=None, image="easycode-python:latest"):
        """One arbitrary shell command in a disposable hardened container."""
        name = "easycode-cmd-" + uuid.uuid4().hex[:14]
        try:
            result = process(self.command_run(workspace, command, image, name),
                             cwd=workspace, timeout=timeout, cancel=cancel)
            result["isolation"] = "docker"
            return result
        finally:
            # The timeout path kills the docker client; rm -f also terminates the in-container command.
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)


def make_runner(name, allow_local=False):
    return LocalRunner(allowed=allow_local) if name == "local" else DockerRunner()
