"""process() 的 Windows 作业对象收尾：超时/取消/输出超限整组结束、不留孤儿进程。

孤儿检测：命令里带唯一数字标记（如 `sleep 730001`），命令结束后用 CIM
（Get-CimInstance Win32_Process）按「进程名 + 命令行含标记」查询；只查名字不够
（要确认是我们那条命令），只查命令行也不够（裸数字会撞上无关进程的参数）。
Git Bash/MSYS 派生的后代不在 Windows 父子链上，只能这样从外部确认。清理一律按
查到的 PID 精确 taskkill，绝不按映像名全杀（机器上还有别的进程在跑）。

正常结束路径不碰作业：EasyCode 不主动收尾后台进程（K4 用 monkeypatch 计数断言，
不做时序探测）。Git Bash 下命令返回后 `&` 留下的后台进程约半秒内自行结束——这是
Git Bash 自身的行为，与作业对象无关，别指望 `&` 让服务常驻。
"""
import ctypes
import os
import random
import subprocess
import sys
import threading
import time

import pytest

from easycode import runners
from easycode.runners import LocalRunner, local_shell, process

pytestmark = pytest.mark.skipif(os.name != "nt", reason="作业对象收尾只在 Windows 上验证")

# 每会话随机 8 位数基数、模块内递增：既是 sleep/ping 的时长（不会真等完），又是 CIM
# 检索关键字。随机基数避免两次 pytest 会话的标记撞车（上一次会话的残留误判这一次）。
_NEXT_MARKER = [random.randrange(73_000_000, 74_000_000)]

# K1/K2 的三种命令形态：Git Bash 派生的后代不在 Windows 父子链上，taskkill /T 杀不到
SHAPES = {
    "nested_shell": "sh -c 'sleep {m}'; echo finished",
    "subshell_pipe": "(sleep {m} | cat) & echo started; wait",
    "background": "sleep {m} & wait",
}


def _next_marker():
    marker = _NEXT_MARKER[0]
    _NEXT_MARKER[0] += 1
    return marker


def _require_git_bash():
    if local_shell() is None:
        pytest.skip("本机没有可用的 Git Bash")


def _find_marker_processes(marker, image):
    """CIM 查「映像名为 image 且命令行含 marker」的进程，返回 "pid|name|cmdline" 列表。"""
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-CimInstance Win32_Process -Filter \"Name='" + image + "' AND CommandLine LIKE '%"
        + str(marker) + "%'\" | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.Name)|$($_.CommandLine)\" }"
    )
    probe = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    return [line for line in (probe.stdout or "").splitlines() if line.strip()]


def _wait_no_marker(marker, image, grace_seconds=6.0):
    """轮询直到带标记的进程消失（整组终止后后代死亡有毫秒级收尾），返回最终残留列表。"""
    deadline = time.monotonic() + grace_seconds
    found = _find_marker_processes(marker, image)
    while found and time.monotonic() < deadline:
        time.sleep(0.5)
        found = _find_marker_processes(marker, image)
    return found


def _assert_no_marker(marker, image):
    """断言无残留；即使断言要失败也先按 PID 清掉，避免失败残留继续占机器。"""
    leftovers = _wait_no_marker(marker, image)
    if leftovers:
        for line in leftovers:
            _kill_by_pid(line)
    assert leftovers == [], f"标记 {marker} 仍有残留: {leftovers}"


def _kill_by_pid(found_line):
    """按查到的 PID 精确清理（绝不 taskkill /IM 按映像名全杀）。"""
    pid = found_line.split("|", 1)[0]
    subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, timeout=15)


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_timeout_kills_whole_tree_git_bash(tmp_path, shape):
    """K1：超时后三种形态（嵌套 shell / 子 shell+管道 / 后台任务）都不留 sleep.exe，各连跑 3 次防竞态。"""
    _require_git_bash()
    runner = LocalRunner(allowed=True)
    for _ in range(3):
        marker = _next_marker()
        result = runner.run_command(tmp_path, SHAPES[shape].format(m=marker), 2.0)
        assert result["timed_out"] and result["kill_mode"] == "job"
        _assert_no_marker(marker, "sleep.exe")


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_cancel_kills_whole_tree_git_bash(tmp_path, shape):
    """K2：取消路径同样的三种形态，杀干净。"""
    _require_git_bash()
    runner = LocalRunner(allowed=True)
    marker = _next_marker()
    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    result = runner.run_command(tmp_path, SHAPES[shape].format(m=marker), 60, cancel=cancel)
    assert result["cancelled"] and not result["timed_out"] and result["kill_mode"] == "job"
    _assert_no_marker(marker, "sleep.exe")


def test_output_limit_kills_python_tree(tmp_path):
    """K3：输出超限时命令行带标记的 python 进程不留残留。"""
    _require_git_bash()
    marker = _next_marker()
    py = str(sys.executable).replace("\\", "/")
    command = f"\"{py}\" -c \"print('x' * 2100000); import time; time.sleep({marker})\""
    result = LocalRunner(allowed=True).run_command(tmp_path, command, 30)
    assert result["output_limited"] and result["kill_mode"] == "job"
    _assert_no_marker(marker, "python.exe")


def test_timeout_kills_direct_sleep(tmp_path):
    """K5a：直接 `sleep N`（原本 taskkill 就能杀干净的形态）仍然干净。"""
    _require_git_bash()
    marker = _next_marker()
    result = LocalRunner(allowed=True).run_command(tmp_path, f"sleep {marker}", 1.5)
    assert result["timed_out"] and result["kill_mode"] == "job"
    _assert_no_marker(marker, "sleep.exe")


def test_timeout_kills_python_with_ping_grandchild(tmp_path):
    """K5b：bash → python → ping 链（原本就干净的形态）仍然干净。"""
    _require_git_bash()
    marker = _next_marker()
    py = str(sys.executable).replace("\\", "/")
    command = f"\"{py}\" -c \"import subprocess, sys; subprocess.run(['ping', '-n', '{marker}', '127.0.0.1'])\""
    result = LocalRunner(allowed=True).run_command(tmp_path, command, 1.5)
    assert result["timed_out"] and result["kill_mode"] == "job"
    _assert_no_marker(marker, "ping.exe")


def test_normal_exit_does_not_call_cleanup(tmp_path, monkeypatch):
    """K4：命令正常结束时，作业收尾函数一次都不被调用——EasyCode 不动正常退出的命令。

    旧版这里用 CIM 轮询断言「`&` 留下的后台 sleep 仍在运行」，但 Git Bash 在命令返回
    后约半秒内就会结束这些后台进程（不经 EasyCode 直接启动 bash 也是同样表现，与作业
    对象无关），靠时序判断存活在 CI 上偶发失败。改为确定性断言：正常结束路径不触碰
    作业（既不终止也不查询）。本用例同时是 Git Bash 冒烟：命令经 Git Bash 执行、
    退出码 0。在本机后端里不要指望用 `&` 让服务常驻（见 docs/本机运行方式.md）。
    """
    _require_git_bash()
    calls = {"kill": 0, "count": 0}

    def count_kill_calls(job, exit_code=1):
        calls["kill"] += 1

    def count_probe_calls(job):
        calls["count"] += 1
        return 0

    monkeypatch.setattr(runners, "_nt_kill_job", count_kill_calls)
    monkeypatch.setattr(runners, "_nt_job_process_count", count_probe_calls)
    result = LocalRunner(allowed=True).run_command(tmp_path, "echo done", 30)
    assert result["exit_code"] == 0 and "done" in result["stdout"]
    assert result["shell"] == "bash" and result["kill_mode"] == "job"
    assert calls == {"kill": 0, "count": 0}


def test_job_assignment_failure_degrades_to_taskkill(tmp_path, monkeypatch):
    """K6：作业分配失败时降级 taskkill——命令照常能跑、超时照常终止，kill_mode 为降级值。"""
    def refuse(job, process_handle):
        raise OSError(5, "simulated AssignProcessToJobObject refusal")

    monkeypatch.setattr(runners, "_nt_assign_job", refuse)
    runner = LocalRunner(allowed=True)
    result = runner.run_command(tmp_path, "echo degraded-run-ok", 30)
    assert result["exit_code"] == 0 and "degraded-run-ok" in result["stdout"]
    assert result["kill_mode"] == "taskkill"

    marker = _next_marker()
    timed = process([sys.executable, "-c", f"import time; time.sleep({marker})"], cwd=tmp_path, timeout=1.0)
    assert timed["timed_out"] and timed["kill_mode"] == "taskkill"
    _assert_no_marker(marker, "python.exe")


def test_repeated_commands_do_not_leak_job_handles(tmp_path):
    """K7：连续 30 条短命令后本进程句柄数不持续增长（作业句柄在 finally 里关闭）。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetProcessHandleCount.restype = ctypes.c_int
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    count = ctypes.c_ulong()

    def handle_count():
        assert kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(count))
        return count.value

    for _ in range(3):  # 预热：排除首次调用的惰性初始化对基线的扰动
        process([sys.executable, "-c", "print(1)"], cwd=tmp_path, timeout=30)
    before = handle_count()
    for _ in range(30):
        result = process([sys.executable, "-c", "print(1)"], cwd=tmp_path, timeout=30)
        assert result["exit_code"] == 0 and result["kill_mode"] == "job"
    after = handle_count()
    assert after <= before + 12, f"句柄数持续增长: before={before} after={after}"
