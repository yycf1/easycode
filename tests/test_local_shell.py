"""本机 shell 选择（local_shell / _shell_argv）、系统提示一致性、Docker 状态探测与镜像配置。

不依赖本机环境的用例一律用 monkeypatch 模拟（git / docker 子进程都不真跑）；涉及真实
Git Bash 的执行用例在本机没有 bash 时自动跳过；Docker 相关用例完全不依赖本机引擎。
"""
import os
import shutil
import subprocess

import pytest

from easycode import prompt, runners
from easycode.runners import DockerRunner, ExecutionUnavailable, LocalRunner, default_image, docker_status, local_shell


@pytest.fixture(autouse=True)
def _fresh_shell_cache(monkeypatch):
    """local_shell 按进程缓存（键含 EASYCODE_SHELL）；每个测试给一份空缓存，互不污染。"""
    monkeypatch.setattr(runners, "_LOCAL_SHELL_CACHE", {})


# ---- 解析优先级 ------------------------------------------------------------------

def test_local_shell_env_var_takes_priority(tmp_path, monkeypatch):
    fake = tmp_path / "mybash.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv("EASYCODE_SHELL", str(fake))
    assert local_shell() == str(fake)


def test_local_shell_env_var_missing_file_is_ignored(tmp_path, monkeypatch):
    """EASYCODE_SHELL 指向不存在的文件：忽略它继续往下找，不报错崩溃。

    git 推导用假安装根（monkeypatch _git_install_root）："机器上有 git"不等于
    "exec-path 推导根下真有 bash.exe"（CI runner 上 which("git") 找得到 git、
    推导却落到 None），回落逻辑不能依赖本机 Git 的安装位置与布局。
    """
    missing = str(tmp_path / "definitely-not-here.exe")
    monkeypatch.setenv("EASYCODE_SHELL", missing)
    fake_root = tmp_path / "GitRoot"
    (fake_root / "bin").mkdir(parents=True)
    fake_bash = fake_root / "bin" / "bash.exe"
    fake_bash.write_bytes(b"")
    monkeypatch.setattr(runners, "_git_install_root", lambda: str(fake_root))
    result = local_shell()
    assert result != missing
    if os.name == "nt":
        # 回落到 git 推导：拿到推导根下真实存在的 bin/bash.exe
        assert result == str(fake_bash) and os.path.isfile(result)
    else:
        assert result is None


def test_local_shell_cache_key_includes_env_value(tmp_path, monkeypatch):
    """缓存键必须包含 EASYCODE_SHELL 的值：换一个值就要重新解析，不能吐上一个结果的缓存。"""
    first = tmp_path / "first-bash.exe"
    first.write_bytes(b"")
    monkeypatch.setenv("EASYCODE_SHELL", str(first))
    assert local_shell() == str(first)
    monkeypatch.setenv("EASYCODE_SHELL", str(tmp_path / "missing-bash.exe"))
    second = local_shell()
    assert second != str(first)


def test_local_shell_caches_resolution(monkeypatch):
    """同一个 EASYCODE_SHELL 值只解析一次（git --exec-path 不能每条命令查一次）。"""
    calls = {"git": 0}
    real_which = shutil.which

    def counting_which(name, *args, **kwargs):
        if name == "git":
            calls["git"] += 1
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(runners.shutil, "which", counting_which)
    monkeypatch.delenv("EASYCODE_SHELL", raising=False)
    local_shell()
    local_shell()
    assert calls["git"] <= 1


# ---- git --exec-path 推导（模拟，不依赖本机 Git）----------------------------------

def _fake_git(monkeypatch, exec_path=None, returncode=0, raise_error=None):
    """模拟 git 可执行文件：--exec-path 返回给定路径；其余 subprocess 调用透传或吞掉。"""
    monkeypatch.setattr(runners.shutil, "which",
                        lambda name, *a, **kw: "C:/fake/git.exe" if name == "git" else None)
    real_run = subprocess.run

    def fake_run(argv, *a, **kw):
        if "--exec-path" in argv:
            if raise_error is not None:
                raise raise_error
            return subprocess.CompletedProcess(argv, returncode, stdout=(exec_path or "") + "\n", stderr="")
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(runners.subprocess, "run", fake_run)


@pytest.mark.skipif(os.name != "nt", reason="Git Bash 推导只在 Windows 上进行")
def test_local_shell_derives_bash_from_git_exec_path(monkeypatch, tmp_path):
    root = tmp_path / "GitRoot"
    (root / "mingw64" / "libexec" / "git-core").mkdir(parents=True)
    (root / "bin").mkdir()
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "bin" / "bash.exe").write_bytes(b"")
    (root / "usr" / "bin" / "bash.exe").write_bytes(b"")
    # git --exec-path 实际返回正斜杠路径（如 D:/Git/mingw64/libexec/git-core）
    exec_path = str(root / "mingw64" / "libexec" / "git-core").replace("\\", "/")
    _fake_git(monkeypatch, exec_path=exec_path)

    assert local_shell() == str(root / "bin" / "bash.exe")

    # 没有 bin/bash.exe 时退到 usr/bin/bash.exe
    (root / "bin" / "bash.exe").unlink()
    monkeypatch.setattr(runners, "_LOCAL_SHELL_CACHE", {})
    assert local_shell() == str(root / "usr" / "bin" / "bash.exe")

    # 两处都没有 → None
    (root / "usr" / "bin" / "bash.exe").unlink()
    monkeypatch.setattr(runners, "_LOCAL_SHELL_CACHE", {})
    assert local_shell() is None


@pytest.mark.skipif(os.name != "nt", reason="git 推导失败的处理只在 Windows 分支上生效")
def test_local_shell_git_failure_means_not_found(monkeypatch):
    """git 不存在、执行失败、返回码非零：都按"没找到"处理。"""
    for kwargs in ({"raise_error": OSError("git disappeared")},
                   {"returncode": 1, "exec_path": "D:/Git/mingw64/libexec/git-core"},
                   {"returncode": 0, "exec_path": ""}):
        monkeypatch.setattr(runners, "_LOCAL_SHELL_CACHE", {})
        _fake_git(monkeypatch, **kwargs)
        assert local_shell() is None


# ---- WSL 启动器不采用 ------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="System32 bash.exe 是 Windows 特有")
def test_wsl_bash_launcher_is_rejected(monkeypatch):
    wsl = r"C:\Windows\System32\bash.exe"
    monkeypatch.setenv("EASYCODE_SHELL", wsl)
    result = local_shell()
    assert result != wsl
    assert result is None or "system32" not in result.lower()


# ---- argv 形态与真实执行 ----------------------------------------------------------

def test_shell_argv_bash_and_fallback(monkeypatch):
    monkeypatch.setattr(runners, "local_shell", lambda: "X:/Git/bin/bash.exe")
    assert runners._shell_argv("echo hi") == ["X:/Git/bin/bash.exe", "--noprofile", "--norc", "-c", "echo hi"]
    monkeypatch.setattr(runners, "local_shell", lambda: None)
    if os.name == "nt":
        assert runners._shell_argv("echo hi") == ["cmd", "/c", "echo hi"]
    else:
        assert runners._shell_argv("echo hi") == ["/bin/sh", "-c", "echo hi"]


def test_local_run_command_with_bash(tmp_path, monkeypatch):
    """R2：Git Bash 下算术展开、退出码透传、文件确实落在工作目录。"""
    monkeypatch.delenv("EASYCODE_SHELL", raising=False)
    if os.name != "nt" or local_shell() is None:
        pytest.skip("本机没有可用的 Git Bash")
    runner = LocalRunner(allowed=True)
    result = runner.run_command(tmp_path, "echo $((6*7))", 30)
    assert result["exit_code"] == 0 and "42" in result["stdout"]
    assert result["shell"] == "bash"
    assert result["command"][:4] == [local_shell(), "--noprofile", "--norc", "-c"]

    failed = runner.run_command(tmp_path, "exit 3", 30)
    assert failed["exit_code"] == 3 and failed["shell"] == "bash"

    written = runner.run_command(tmp_path, "printf 'a\\nb\\n' > f.txt", 30)
    assert written["exit_code"] == 0
    assert (tmp_path / "f.txt").read_text(encoding="utf-8") == "a\nb\n"


def test_local_run_command_falls_back_to_cmd(tmp_path, monkeypatch):
    """R3：解析结果为 None 时 Windows 走 cmd /c，结果标 shell=cmd。"""
    if os.name != "nt":
        pytest.skip("cmd 回退仅 Windows")
    monkeypatch.setattr(runners, "local_shell", lambda: None)
    runner = LocalRunner(allowed=True)
    result = runner.run_command(tmp_path, "echo cmd-fallback-ok", 30)
    assert result["exit_code"] == 0 and "cmd-fallback-ok" in result["stdout"]
    assert result["shell"] == "cmd"


def test_bash_skips_user_startup_files(tmp_path, monkeypatch):
    """R5：--noprofile --norc 生效，HOME 里的 .bashrc/.bash_profile 不影响输出。"""
    monkeypatch.delenv("EASYCODE_SHELL", raising=False)
    if os.name != "nt" or local_shell() is None:
        pytest.skip("本机没有可用的 Git Bash")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("echo MARKER-from-bashrc\n", encoding="utf-8")
    (home / ".bash_profile").write_text("echo MARKER-from-bash_profile\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    result = LocalRunner(allowed=True).run_command(tmp_path, "echo ok", 30)
    assert result["exit_code"] == 0 and "ok" in result["stdout"]
    assert "MARKER" not in result["stdout"]


# ---- shell 提示与实际 shell 一致 ---------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Git Bash 提示是 Windows 特有分支")
def test_shell_hint_local_follows_resolution(monkeypatch):
    monkeypatch.setattr(runners, "local_shell", lambda: "D:/Git/bin/bash.exe")
    hint_bash = prompt.shell_hint("local")
    assert "POSIX" in hint_bash and "Git Bash" in hint_bash
    assert "无需 cd" in hint_bash

    monkeypatch.setattr(runners, "local_shell", lambda: None)
    assert prompt.shell_hint("local") == prompt.SHELL_HINT_LOCAL_NT


def test_shell_hint_docker_and_none_unchanged():
    assert prompt.shell_hint("docker") == prompt.SHELL_HINT_DOCKER
    assert prompt.shell_hint(None) == ""
    if os.name != "nt":
        assert prompt.shell_hint("local") == prompt.SHELL_HINT_LOCAL_POSIX


# ---- Docker 状态探测（模拟，不依赖本机引擎）---------------------------------------

def _fake_docker_cli(monkeypatch, *, docker_on_path=True, info_returncode=0, info_stdout="",
                     inspect_returncode=0, info_raises=None):
    """模拟 docker CLI：info 与 image inspect 返回给定结果，其余子进程调用直接吞掉。"""
    monkeypatch.setattr(runners.shutil, "which",
                        lambda name, *a, **kw: "C:/fake/docker.exe" if name == "docker" and docker_on_path else None)

    def fake_run(argv, *a, **kw):
        argv = list(argv)
        if argv[1:2] == ["info"]:
            if info_raises is not None:
                raise info_raises
            return subprocess.CompletedProcess(argv, info_returncode, stdout=info_stdout, stderr="")
        if argv[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(argv, inspect_returncode, stdout="", stderr="not found")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")  # 如 finally 里的 docker rm -f

    monkeypatch.setattr(runners.subprocess, "run", fake_run)


def test_docker_status_three_states(monkeypatch):
    """R7：未安装 / 未启动 / 就绪三种情形，state、image_ready、reason 各不相同。"""
    monkeypatch.delenv("EASYCODE_IMAGE", raising=False)

    _fake_docker_cli(monkeypatch, docker_on_path=False)
    missing = docker_status()
    assert missing["state"] == "not_installed"
    assert missing["server_version"] is None and missing["image_ready"] is None
    assert missing["image"] == "easycode-python:latest"

    _fake_docker_cli(monkeypatch, info_returncode=1)
    stopped = docker_status()
    assert stopped["state"] == "not_running"
    assert stopped["server_version"] is None and stopped["image_ready"] is None

    _fake_docker_cli(monkeypatch, info_returncode=0, info_stdout="24.0.7\n", inspect_returncode=0)
    ready = docker_status()
    assert ready["state"] == "ok"
    assert ready["server_version"] == "24.0.7" and ready["image_ready"] is True

    # 引擎可用但镜像缺失：state 仍是 ok，image_ready 变 False
    _fake_docker_cli(monkeypatch, info_returncode=0, info_stdout="24.0.7\n", inspect_returncode=1)
    no_image = docker_status()
    assert no_image["state"] == "ok" and no_image["image_ready"] is False

    reasons = {missing["reason"], stopped["reason"], ready["reason"], no_image["reason"]}
    assert len(reasons) == 4
    assert missing["reason"] != stopped["reason"] != ready["reason"]


def test_docker_status_probe_timeout_is_not_running(monkeypatch):
    _fake_docker_cli(monkeypatch, info_raises=subprocess.TimeoutExpired(cmd="docker info", timeout=15))
    status = docker_status()
    assert status["state"] == "not_running"
    assert status["server_version"] is None and status["image_ready"] is None


def test_docker_runner_gives_actionable_errors(monkeypatch):
    """三种不可用情形各给一条不同且可操作的 ExecutionUnavailable。"""
    monkeypatch.delenv("EASYCODE_IMAGE", raising=False)
    messages = []

    _fake_docker_cli(monkeypatch, docker_on_path=False)
    with pytest.raises(ExecutionUnavailable) as exc:
        DockerRunner()
    messages.append(str(exc.value))
    assert "未安装" in messages[-1]

    _fake_docker_cli(monkeypatch, info_returncode=1)
    with pytest.raises(ExecutionUnavailable) as exc:
        DockerRunner()
    messages.append(str(exc.value))
    assert "启动" in messages[-1]

    _fake_docker_cli(monkeypatch, info_returncode=0, info_stdout="24.0.7", inspect_returncode=1)
    with pytest.raises(ExecutionUnavailable) as exc:
        DockerRunner()  # R8：引擎可用但镜像缺失
    messages.append(str(exc.value))
    assert "easycode-python:latest" in messages[-1]
    assert "docker build -f Dockerfile.runner" in messages[-1]
    # require_image=False 只查引擎，镜像缺失不抛
    assert DockerRunner(require_image=False) is not None

    assert len(set(messages)) == 3


def test_make_runner_backward_compatible(monkeypatch):
    """make_runner(name, allow_local=False) 签名不变；"docker" 走带镜像检查的路径。"""
    _fake_docker_cli(monkeypatch, docker_on_path=False)
    with pytest.raises(ExecutionUnavailable):
        runners.make_runner("docker")
    with pytest.raises(ExecutionUnavailable):
        runners.make_runner("local")  # 未 allow_local 仍拒绝
    assert runners.make_runner("local", allow_local=True).name == "local"


# ---- 镜像可配置 -------------------------------------------------------------------

def test_default_image_env_and_fallback(monkeypatch):
    monkeypatch.delenv("EASYCODE_IMAGE", raising=False)
    assert default_image() == "easycode-python:latest"
    monkeypatch.setenv("EASYCODE_IMAGE", "   ")  # 空白视为未设
    assert default_image() == "easycode-python:latest"
    monkeypatch.setenv("EASYCODE_IMAGE", "  my-image:1 ")
    assert default_image() == "my-image:1"


def test_run_command_image_resolution(tmp_path, monkeypatch):
    """R9：image=None 在调用时按 EASYCODE_IMAGE 解析；显式 image 优先；加固参数与 shell 标记齐全。"""
    monkeypatch.setenv("EASYCODE_IMAGE", "my-image:1")
    captured = {}

    def fake_process(argv, *, cwd, timeout, env=None, cancel=None):
        captured["argv"] = argv
        return {"exit_code": 0, "timed_out": False, "cancelled": False, "output_limited": False,
                "stdout": "hi", "stderr": "", "seconds": 0.01, "command": list(argv)}

    monkeypatch.setattr(runners, "process", fake_process)
    runner = DockerRunner(check=False)

    result = runner.run_command(tmp_path, "echo hi", 5)
    argv = captured["argv"]
    assert argv[-4] == "my-image:1"
    assert argv[-3:] == ["sh", "-c", "echo hi"]
    assert result["isolation"] == "docker" and result["shell"] == "sh"
    # 加固参数原样保留
    assert argv[argv.index("--pull") + 1] == "never"
    assert argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv and "--cap-drop" in argv and "--security-opt" in argv
    assert argv[argv.index("--cpus") + 1] == "1" and argv[argv.index("--memory") + 1] == "512m"
    assert argv[argv.index("--pids-limit") + 1] == "64"
    assert argv[argv.index("--tmpfs") + 1].startswith("/tmp:rw,noexec,nosuid")

    runner.run_command(tmp_path, "echo hi", 5, image="explicit:2")
    assert captured["argv"][-4] == "explicit:2"
