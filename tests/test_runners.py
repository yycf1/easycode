"""执行后端（bash 工具的引擎）：超时/取消/输出上限、本机直跑的显式允许、容器加固 argv。

覆盖 process 层与两种后端的命令执行路径（bash 工具只走 run_command）。
"""
import os
import shutil
import subprocess
import sys
import threading

import pytest

from easycode.runners import DockerRunner, ExecutionUnavailable, LocalRunner, process


def test_local_execution_requires_opt_in():
    with pytest.raises(ExecutionUnavailable):
        LocalRunner()


def test_local_run_command_executes_and_captures(tmp_path):
    runner = LocalRunner(allowed=True)
    result = runner.run_command(tmp_path, "echo local-ok", 30)
    assert result["exit_code"] == 0 and "local-ok" in result["stdout"]
    assert result["isolation"] == "trusted_local_only"
    assert result["shell"] in {"bash", "cmd", "sh"}
    # exit 是 cmd / bash / sh 三种 shell 共有的内建命令，写法与实际后端无关
    failed = runner.run_command(tmp_path, "exit 3", 30)
    assert failed["exit_code"] != 0


def test_docker_command_run_keeps_hardening_and_writable_mount(tmp_path):
    argv = DockerRunner.command_run(tmp_path, "echo hi", "easycode-python:latest", "cmd-x")
    assert argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv
    if os.name == "nt":
        expected_user = "10001:10001"  # Windows 没有 os.getuid，沿用镜像内置用户
    else:
        expected_user = "10001:10001" if os.getuid() == 0 else f"{os.getuid()}:{os.getgid()}"
    assert argv[argv.index("--user") + 1] == expected_user
    assert "--cap-drop" in argv and "--pids-limit" in argv
    mount = argv[argv.index("--mount") + 1]
    assert "type=bind" in mount and "readonly" not in mount
    assert argv[-3:] == ["sh", "-c", "echo hi"]
    assert not any("KEY=" in arg for arg in argv)


def test_process_timeout_and_cancel(tmp_path):
    result = process([sys.executable, "-c", "import time;time.sleep(20)"], cwd=tmp_path, timeout=0.2)
    assert result["timed_out"] and result["seconds"] < 5
    cancel = threading.Event()
    cancel.set()
    result = process([sys.executable, "-c", "import time;time.sleep(20)"], cwd=tmp_path, timeout=30, cancel=cancel)
    assert result["cancelled"] and result["seconds"] < 5


def test_process_limits_output_even_when_program_exits_quickly(tmp_path):
    result = process([sys.executable, "-c", "print('x'*2100000)"], cwd=tmp_path, timeout=5)
    assert result["output_limited"]
    assert len(result["stdout"]) <= 12000


def _docker_bin():
    """Docker 可执行文件：PATH 优先，Windows 再试标准安装位置；都没有返回 None（容器用例跳过）。"""
    found = shutil.which("docker")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\DockerDesktop\resources\bin\docker.exe"),
            r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
        ]
        for candidate in candidates:
            if candidate.strip() and os.path.isfile(candidate):
                return candidate
    return None


DOCKER_BIN = _docker_bin()


def _docker_ready():
    if not DOCKER_BIN:
        return False
    try:
        probe = subprocess.run([DOCKER_BIN, "info", "--format", "{{.ServerVersion}}"],
                               capture_output=True, timeout=20)
        if probe.returncode != 0:
            return False
        # 容器用例依赖 easycode-python:latest（运行参数是 --pull never，不会现拉镜像）；
        # 引擎可用但镜像没构建（如 CI 的普通 tests 作业）时同样跳过。
        image = subprocess.run([DOCKER_BIN, "image", "inspect", "easycode-python:latest"],
                               capture_output=True, timeout=20)
        return image.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_ready(), reason="Docker engine not running")
def test_docker_run_command_roundtrip_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.path.dirname(DOCKER_BIN) + os.pathsep + os.environ["PATH"])
    runner = DockerRunner(check=False)
    result = runner.run_command(tmp_path, "echo container-ok && touch /workspace/from-container", 60)
    assert result["exit_code"] == 0 and "container-ok" in result["stdout"]
    assert result["isolation"] == "docker"
    assert (tmp_path / "from-container").is_file()
    timed_out = runner.run_command(tmp_path, "sleep 30", 3)
    assert timed_out["timed_out"] and timed_out["seconds"] < 20


@pytest.mark.skipif(not _docker_ready(), reason="Docker engine not running")
def test_docker_cancel_leaves_no_container_behind(tmp_path, monkeypatch):
    """取消/超时必须连容器一起收掉：残留容器会一直占着资源与端口。"""
    monkeypatch.setenv("PATH", os.path.dirname(DOCKER_BIN) + os.pathsep + os.environ["PATH"])
    runner = DockerRunner(check=False)
    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    result = runner.run_command(tmp_path, "sleep 30", 60, cancel=cancel)
    assert result["cancelled"] and result["seconds"] < 20
    listing = subprocess.run([DOCKER_BIN, "ps", "-a", "--filter", "name=easycode-cmd-",
                              "--format", "{{.Names}}"], capture_output=True, text=True, timeout=30)
    assert "easycode-cmd-" not in listing.stdout
