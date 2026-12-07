"""本机 shell 选择（local_shell / _shell_argv）与系统提示的一致性。

不依赖本机是否装了 Git 的用例一律用 monkeypatch 模拟；涉及真实 Git Bash 的执行用例
在本机没有 bash 时自动跳过。Docker 状态探测与镜像配置的用例见同文件后半部分。
"""
import os
import shutil
import subprocess

import pytest

from easycode import prompt, runners
from easycode.runners import LocalRunner, local_shell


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
    """EASYCODE_SHELL 指向不存在的文件：忽略它继续往下找，不报错崩溃。"""
    missing = str(tmp_path / "definitely-not-here.exe")
    monkeypatch.setenv("EASYCODE_SHELL", missing)
    result = local_shell()
    assert result != missing
    if os.name == "nt" and shutil.which("git"):
        # 回落到 git 推导：本机装了 Git for Windows 时应找到真实存在的 bash.exe
        assert result and result.endswith("bash.exe") and os.path.isfile(result)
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
