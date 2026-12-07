"""bash 命令执行后端：加固容器与本地直跑两种后端。

默认 Docker 一次性加固容器：断网、非 root、系统层只读、CPU/内存/进程数受限；
--read-only 只锁容器根文件系统，工作目录的 bind mount 保持可写（Windows/9p 上
已实测 uid 10001 的写入落在宿主机）。这是相对 pi 默认 YOLO 的刻意差异——pi 作者
的建议是"不放心就进容器"，EasyCode 直接把容器做成了默认项。
可信目录可切本机直跑（LocalRunner，必须显式 allow_local）。Windows 上本机直跑优先用
Git for Windows 自带的 Git Bash（POSIX 语法，模型按习惯写的命令能直接跑通），找不到
才退回 cmd /c；环境变量 EASYCODE_SHELL 可显式指定，EASYCODE_IMAGE 可换容器镜像。
Docker 后端初始化时先探测引擎与镜像状态（docker_status），三种不可用情形（未安装 /
未启动 / 镜像没构建）各给一条可操作的报错。超时 / 取消 / 输出超限时整组结束命令及
其后代：Windows 用作业对象（Git Bash/MSYS 派生的链外后代也逃不掉），其他系统用
进程组；命令正常结束时不主动收尾（Git Bash 下 `&` 留下的后台进程约半秒内自行结束，
别指望 `&` 让服务常驻，见 docs/本机运行方式.md）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import uuid

DEFAULT_IMAGE = "easycode-python:latest"
LOCAL_SHELL_ENV = "EASYCODE_SHELL"
IMAGE_ENV = "EASYCODE_IMAGE"

# local_shell() 的进程内缓存；键含 EASYCODE_SHELL 的值，改了环境变量结果跟着变。
_LOCAL_SHELL_CACHE: dict[str, str | None] = {}


class ExecutionUnavailable(RuntimeError):
    pass


def default_image():
    """容器默认镜像：环境变量 EASYCODE_IMAGE（去空白）优先，未设或为空回 easycode-python:latest。"""
    configured = (os.environ.get(IMAGE_ENV) or "").strip()
    return configured or DEFAULT_IMAGE


def docker_status():
    """探测 Docker 引擎与默认镜像状态；所有探测子进程都带超时。

    返回 dict：state（"ok" / "not_running" / "not_installed"）、server_version
    （引擎可用时为字符串，否则 None）、image（当前默认镜像名）、image_ready
    （引擎可用时为 bool，否则 None）、reason（给人看的中文说明）。
    """
    image = default_image()
    if not shutil.which("docker"):
        return {"state": "not_installed", "server_version": None, "image": image, "image_ready": None,
                "reason": "未安装 Docker：没有找到 Docker，请先安装 Docker Desktop；"
                          "或者新建会话时把执行方式选成「直接在本机跑」（仅建议可信文件夹）。"}
    try:
        ping = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return {"state": "not_running", "server_version": None, "image": image, "image_ready": None,
                "reason": "Docker 已安装但引擎没有响应（docker info 超时或失败）；"
                          "请先启动 Docker Desktop，等它就绪后再试。"}
    if ping.returncode != 0:
        return {"state": "not_running", "server_version": None, "image": image, "image_ready": None,
                "reason": "Docker 已安装但引擎未启动（docker info 返回失败）；请先启动 Docker Desktop 再重试。"}
    version = (ping.stdout or "").strip()
    try:
        inspect = subprocess.run(["docker", "image", "inspect", image],
                                 capture_output=True, encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        inspect = None
    image_ready = bool(inspect is not None and inspect.returncode == 0)
    if image_ready:
        reason = f"Docker 引擎可用（server {version}），镜像 {image} 已就绪，可以直接选 Docker 后端。"
    else:
        reason = (f"Docker 引擎可用，但默认镜像 {image} 还没构建；请在 EasyCode 仓库根目录执行 "
                  f"docker build -f Dockerfile.runner -t {image} . 构建后再选 Docker 后端。")
    return {"state": "ok", "server_version": version, "image": image,
            "image_ready": image_ready, "reason": reason}


# ---- Windows 作业对象：超时/取消/输出超限时整棵进程树一起结束 ------------------------
# Git Bash（MSYS 运行时）派生的后代不在 Windows 父子链上（子 shell、管道、后台任务
# 的真实 PPID 指向链外进程号），taskkill /T 顺着父子链追杀追不到它们，超时后会留下
# 孤儿进程（agent 起的后台服务会一直占着端口）。作业对象没有这个盲区：进程一旦进
# 作业，它此后创建的所有后代自动同属该作业，与 Windows 父子链无关，MSYS 的
# fork/spawn 也逃不掉。
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CREATE_SUSPENDED = 0x00000004  # 主线程挂起启动：进作业之前没有机会派生后代
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", ctypes.c_long), ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
        ]

    class _JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", wintypes.DWORD),
            ("NumberOfProcessIdsInList", wintypes.DWORD),
            ("ProcessIdList", ctypes.c_size_t * 512),
        ]

    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Thread32First.restype = wintypes.BOOL
    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32Next.restype = wintypes.BOOL
    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]


def _nt_create_job():
    """创建作业对象；失败抛 OSError，调用方降级回 taskkill。"""
    handle = _kernel32.CreateJobObjectW(None, None)
    if not handle or handle == _INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    return handle


def _nt_assign_job(job, process_handle):
    """把（挂起中的）子进程加入作业；被拒（如外部作业策略不允许嵌套）抛 OSError。"""
    if not _kernel32.AssignProcessToJobObject(job, process_handle):
        raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")


def _nt_resume_process(pid):
    """恢复挂起启动进程的线程，返回成功 Resume 的线程数（0 = 一个都没恢复成）。

    选文档化 API（Toolhelp32 线程快照 + OpenThread + ResumeThread）而不是未文档化的
    ntdll.NtResumeProcess：CREATE_SUSPENDED 进程此刻只有主线程，快照枚举足够可靠，
    不必押注 ntdll 的内部行为。ResumeThread 返回恢复前的挂起计数，0xFFFFFFFF 表示
    失败；对一个已经不在挂起的线程 Resume 是无害的空操作（返回 0）。
    """
    resumed = 0
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        return 0
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(_THREADENTRY32)
        ok = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                thread = _kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if thread:
                    try:
                        if _kernel32.ResumeThread(thread) != 0xFFFFFFFF:
                            resumed += 1
                    finally:
                        _kernel32.CloseHandle(thread)
            ok = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return resumed


def _nt_kill_job(job, exit_code=1):
    """终止作业里的全部进程：启动后派生的所有后代（含 MSYS fork 的）一并结束。"""
    _kernel32.TerminateJobObject(job, exit_code)


def _nt_job_process_count(job):
    """查询作业里还活着的进程数；查询失败按非 0 处理（宁可多补一刀，不可漏杀）。"""
    info = _JOBOBJECT_BASIC_PROCESS_ID_LIST()
    returned = wintypes.DWORD()
    ok = _kernel32.QueryInformationJobObject(job, 3, ctypes.byref(info), ctypes.sizeof(info),
                                             ctypes.byref(returned))
    if not ok:
        return 1
    return info.NumberOfProcessIdsInList


def _nt_close_handle(handle):
    if handle:
        _kernel32.CloseHandle(handle)


def _popen_windows_tracked(argv, *, cwd, env, stdout, stderr):
    """挂起启动 → 加入作业 → 恢复主线程；返回 (child, job, kill_mode)。

    消灭竞态的关键在顺序：CREATE_SUSPENDED 让进程的主线程还没执行任何用户代码，
    AssignProcessToJobObject 在它有机会 fork 之前完成，之后才恢复主线程——因此
    不存在"先跑起来、漏掉派生"的窗口。创建 / 分配作业失败时降级：仍恢复主线程让
    命令照常运行，kill 退回 taskkill /T + child.kill()（kill_mode="taskkill"），
    命令不能因为作业不可用而跑不起来。
    """
    resumed = False
    job = None
    child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr,
                             stdin=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED)
    try:
        job = _nt_create_job()
        _nt_assign_job(job, int(child._handle))
        resumed = _nt_resume_process(child.pid) > 0
        if not resumed:
            raise OSError(f"no thread resumed for pid {child.pid}")
        return child, job, "job"
    except OSError:
        if not resumed and _nt_resume_process(child.pid) == 0:
            # 主线程恢复不了（预期之外的路径）：不能留一个永远挂起的进程
            if job is not None:
                _nt_kill_job(job)
                _nt_close_handle(job)
            child.kill()
            child.wait()
            raise
        if job is not None:
            _nt_close_handle(job)
        return child, None, "taskkill"


def process(argv, *, cwd, timeout, env=None, cancel=None):
    """Bounded log files prevent unbounded pipe buffers; kill the process tree on timeout/cancel.

    Windows 上子进程放进作业对象：超时 / 取消 / 输出超限走 TerminateJobObject 整组
    结束（Git Bash/MSYS 派生的链外后代也算在内）；命令正常结束则不动作业——不主动
    收尾它留下的后台进程（如 `npm run dev &`；实测 Git Bash 会在命令返回后约半秒内
    让它们自行结束，与作业对象无关），因此刻意不设 KILL_ON_JOB_CLOSE，作业
    句柄在 finally 里关闭、所有路径不泄漏。作业创建/分配失败时降级回
    taskkill /PID /T /F + child.kill()。kill_mode 记录实际用的收尾方式：
    "job" / "taskkill"（Windows）与 "killpg"（POSIX 进程组，行为不变）。
    """
    started = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        job = None
        kill_mode = "taskkill" if os.name == "nt" else "killpg"
        try:
            if os.name == "nt":
                child, job, kill_mode = _popen_windows_tracked(argv, cwd=cwd, env=env, stdout=out, stderr=err)
            else:
                child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err,
                                         stdin=subprocess.DEVNULL, start_new_session=True)
            timed_out = cancelled = False
            output_limited = False
            killed = False
            while child.poll() is None:
                timed_out = time.monotonic() - started > timeout
                cancelled = bool(cancel and cancel.is_set())
                output_limited = os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > 2_000_000
                if timed_out or cancelled or output_limited:
                    if os.name == "nt":
                        if job is not None:
                            _nt_kill_job(job)
                            killed = True
                        else:
                            # 降级路径：作业不可用，沿旧路顺父子链杀（Git Bash 后代可能漏）
                            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                                           capture_output=True, timeout=10)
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
            if killed and job is not None:
                # TerminateJobObject 只清扫调用时刻已在作业里的进程：直接子进程死透前
                # 恰好 fork/exec 出来的"迟到者"加入的是已清扫过的作业，会漏网（实测在
                # 机器负载高、进程创建变慢时出现过 sleep.exe 残留）。等直接子进程退出后
                # 补刀，直到作业清空（有界循环，防某个成员卡死拖垮收尾）。
                for _ in range(20):
                    if _nt_job_process_count(job) == 0:
                        break
                    _nt_kill_job(job)
                    time.sleep(0.05)
            total_size = os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size
            output_limited = output_limited or total_size > 2_000_000
            def output(handle):
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 12000))
                return handle.read(12000).decode("utf-8", errors="replace")
            return {"exit_code": child.returncode, "timed_out": timed_out, "cancelled": cancelled,
                    "output_limited": output_limited, "stdout": output(out), "stderr": output(err),
                    "seconds": round(time.monotonic() - started, 3), "command": argv,
                    "kill_mode": kill_mode}
        finally:
            # 作业句柄所有路径都要关；正常结束不 Terminate（EasyCode 不主动收尾后台
            # 进程——Git Bash 下命令返回后它们约半秒内自行结束，见 docs/本机运行方式.md）
            if job is not None:
                _nt_close_handle(job)


def _git_install_root():
    """由 git --exec-path 推导 Git 安装根目录；git 不存在或执行失败按没找到处理，返回 None。"""
    git = shutil.which("git")
    if not git:
        return None
    try:
        # 不用 text=True：它按 locale 编码（西文 Windows 是 cp1252）解码，git 输出
        # 一含非 ASCII 字节读管线线程就 UnicodeDecodeError 死掉，stdout 变 None，
        # 明明找得到的 git 被当成"没找到"。显式 UTF-8 + replace 任何输出都解得动。
        probe = subprocess.run([git, "--exec-path"], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=10)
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

    def __init__(self, *, check=True, require_image=True):
        if check:
            status = docker_status()
            if status["state"] == "not_installed":
                raise ExecutionUnavailable(status["reason"])
            if status["state"] == "not_running":
                raise ExecutionUnavailable(status["reason"])
            if require_image and not status["image_ready"]:
                image = status["image"]
                raise ExecutionUnavailable(
                    f"默认镜像 {image} 还没构建：请在 EasyCode 仓库根目录执行"
                    f" docker build -f Dockerfile.runner -t {image} ."
                    "（Dockerfile.runner 与 README 同级），构建完成后再选 Docker 后端；"
                    "或者新建会话时把执行方式选成「直接在本机跑」（仅建议可信文件夹）。")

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

    def run_command(self, workspace, command, timeout, *, cancel=None, image=None):
        """One arbitrary shell command in a disposable hardened container."""
        if image is None:
            image = default_image()  # 调用时解析：EASYCODE_IMAGE 改了立即生效
        name = "easycode-cmd-" + uuid.uuid4().hex[:14]
        try:
            result = process(self.command_run(workspace, command, image, name),
                             cwd=workspace, timeout=timeout, cancel=cancel)
            result["isolation"] = "docker"
            result["shell"] = "sh"
            return result
        finally:
            # The timeout path kills the docker client; rm -f also terminates the in-container command.
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)


def make_runner(name, allow_local=False):
    return LocalRunner(allowed=allow_local) if name == "local" else DockerRunner()
