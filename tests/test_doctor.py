"""doctor 各检查项的模拟用例：外部探测全部 monkeypatch，不依赖本机真实环境（CI Linux/Windows 都能过）。

覆盖：Python 版本（ok / 过低 / pyproject 解析与兜底）、Git（找不到 / 找到 / 版本探测失败）、
本机 shell（Windows 找到与回退、EASYCODE_SHELL 采用与否、POSIX 一行 ok）、Docker 四种状态与
探测超时/出错、模型配置（未配置 fail；已配置 ok 且密钥值绝不进报告）、数据目录可写性、
工作目录三态，以及 render / overall / CLI 入口（--help 与退出码）。
"""
import argparse
import subprocess
import sys
import threading

import pytest

from easycode import doctor
from easycode.cli import cmd_doctor, main
from easycode.doctor import check_all, overall, render
from easycode.settings import Settings

UNIQUE_KEY = "sk-doctor-unique-3f9a2c-not-a-real-key"


def _item(items, name):
    return next(entry for entry in items if entry["name"] == name)


@pytest.fixture(autouse=True)
def _hermetic_probes(monkeypatch, tmp_path):
    """默认假环境：数据目录圈进 tmp_path，git / docker / shell 全用桩，不真跑任何探测。

    单个用例要换场景时直接再 monkeypatch 覆盖自己关心的那一项即可。
    """
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(tmp_path / "easycode-data"))
    monkeypatch.delenv("EASYCODE_IMAGE", raising=False)
    monkeypatch.delenv("EASYCODE_SHELL", raising=False)
    monkeypatch.setattr(doctor.shutil, "which",
                        lambda name, *a, **kw: "C:/fake/git.exe" if name == "git" else None)
    monkeypatch.setattr(doctor, "docker_status", lambda: {
        "state": "not_running", "server_version": None, "image": doctor.default_image(),
        "image_ready": None, "reason": "stub"})
    monkeypatch.setattr(doctor, "local_shell", lambda: None)


def _as_windows(monkeypatch):
    """把 doctor 的平台分支切到 Windows（本机 shell 检查只在 nt 分支找 Git Bash）。

    不 patch os.name 本身：pathlib 靠它选路径风格，动了会让 Path() 在"错误平台"上崩。
    """
    monkeypatch.setattr(doctor, "_is_windows", lambda: True)


def _as_windows_with_bash(monkeypatch):
    _as_windows(monkeypatch)
    monkeypatch.setattr(doctor, "local_shell", lambda: "C:/Git/bin/bash.exe")


# ---- Python 版本 -------------------------------------------------------------------

def test_python_version_ok(monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 13, 2, "final", 0))
    item = _item(check_all(Settings()), "Python")
    assert item["status"] == "ok"
    assert "3.13.2" in item["detail"] and item["hint"] == ""


def test_python_version_too_low_is_fail(monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 9, 1, "final", 0))
    item = _item(check_all(Settings()), "Python")
    assert item["status"] == "fail"
    assert "3.9.1" in item["detail"] and "3.11" in item["detail"] and item["hint"]


def test_min_python_version_from_pyproject_and_fallback(tmp_path):
    assert doctor.min_python_version(Settings().root) == (3, 11)  # 仓库 pyproject：requires-python = ">=3.11"
    assert doctor.min_python_version(tmp_path) == (3, 11)         # 没有文件 → 兜底同样给 (3, 11)


def test_min_python_version_parses_specifier(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.12"\n', encoding="utf-8")
    assert doctor.min_python_version(tmp_path) == (3, 12)


# ---- Git ---------------------------------------------------------------------------

def test_git_missing_is_fail(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **kw: None)
    item = _item(check_all(Settings()), "Git")
    assert item["status"] == "fail"
    assert "安装" in item["hint"]


def test_git_found_ok_with_version(monkeypatch):
    def fake_run(argv, *a, **kw):
        return subprocess.CompletedProcess(list(argv), 0, stdout="git version 2.45.0\n", stderr="")

    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    item = _item(check_all(Settings()), "Git")
    assert item["status"] == "ok"
    assert "2.45.0" in item["detail"]


def test_git_found_ok_even_if_version_probe_fails(monkeypatch):
    """git 在 PATH 上但 --version 执行不了：仍是 ok，detail 至少带路径。"""

    def broken_run(argv, *a, **kw):
        raise OSError("git vanished")

    monkeypatch.setattr(doctor.subprocess, "run", broken_run)
    item = _item(check_all(Settings()), "Git")
    assert item["status"] == "ok" and "git" in item["detail"]


# ---- 本机 shell --------------------------------------------------------------------

def test_shell_windows_bash_found_without_env(monkeypatch):
    _as_windows_with_bash(monkeypatch)
    item = _item(check_all(Settings()), "本机 shell")
    assert item["status"] == "ok" and "bash.exe" in item["detail"]
    assert "EASYCODE_SHELL" in item["detail"]  # 说明这一项与 EASYCODE_SHELL 的关系


def test_shell_windows_env_var_adopted(monkeypatch, tmp_path):
    _as_windows(monkeypatch)
    fake = str(tmp_path / "mybash.exe")
    monkeypatch.setenv("EASYCODE_SHELL", fake)
    monkeypatch.setattr(doctor, "local_shell", lambda: fake)
    item = _item(check_all(Settings()), "本机 shell")
    assert item["status"] == "ok" and "已采用" in item["detail"]


def test_shell_windows_env_var_not_adopted(monkeypatch):
    """EASYCODE_SHELL 设了但没被采用（比如指向不存在的文件）：ok 但要说清楚。"""
    _as_windows(monkeypatch)
    monkeypatch.setenv("EASYCODE_SHELL", "D:/missing/mybash.exe")
    monkeypatch.setattr(doctor, "local_shell", lambda: "C:/Git/bin/bash.exe")
    item = _item(check_all(Settings()), "本机 shell")
    assert item["status"] == "ok" and "未被采用" in item["detail"]


def test_shell_windows_missing_warns_cmd_fallback(monkeypatch):
    _as_windows(monkeypatch)
    monkeypatch.setattr(doctor, "local_shell", lambda: None)
    item = _item(check_all(Settings()), "本机 shell")
    assert item["status"] == "warn"
    assert "cmd" in item["detail"]
    assert "Git for Windows" in item["hint"]


def test_shell_posix_uses_system_sh(monkeypatch):
    monkeypatch.setattr(doctor, "_is_windows", lambda: False)
    monkeypatch.setattr(doctor, "local_shell", lambda: None)
    item = _item(check_all(Settings()), "本机 shell")
    assert item["status"] == "ok" and "sh" in item["detail"]


# ---- Docker ------------------------------------------------------------------------

def _docker_stub(monkeypatch, state, *, image_ready=None, version="24.0.7"):
    monkeypatch.setattr(doctor, "docker_status", lambda: {
        "state": state, "server_version": version if state == "ok" else None,
        "image": doctor.default_image(), "image_ready": image_ready, "reason": "stub"})


def test_docker_ready_is_ok(monkeypatch):
    _docker_stub(monkeypatch, "ok", image_ready=True)
    item = _item(check_all(Settings()), "Docker")
    assert item["status"] == "ok" and item["hint"] == ""
    assert "24.0.7" in item["detail"]


def test_docker_ok_but_image_missing_gives_build_hint(monkeypatch):
    monkeypatch.setenv("EASYCODE_IMAGE", "  my-image:9 ")
    _docker_stub(monkeypatch, "ok", image_ready=False)
    item = _item(check_all(Settings()), "Docker")
    assert item["status"] == "warn"
    assert "docker build -f Dockerfile.runner" in item["hint"]
    assert "my-image:9" in item["hint"]  # 镜像名取 default_image()


def test_docker_not_running_warns_start_hint(monkeypatch):
    _docker_stub(monkeypatch, "not_running")
    item = _item(check_all(Settings()), "Docker")
    assert item["status"] == "warn"
    assert "启动" in item["hint"] and "Docker Desktop" in item["hint"]


def test_docker_not_installed_warns_local_alternative(monkeypatch):
    _docker_stub(monkeypatch, "not_installed")
    item = _item(check_all(Settings()), "Docker")
    assert item["status"] == "warn"
    assert "Docker Desktop" in item["hint"]
    assert "本机执行" in item["hint"] or "local" in item["hint"]


def test_docker_probe_timeout_treated_as_not_running(monkeypatch):
    """探测卡住：整体超时兜底生效，按未启动处理，不无限等。"""
    monkeypatch.setattr(doctor, "DOCKER_PROBE_TIMEOUT", 0.2)
    release = threading.Event()

    def stuck():
        release.wait(2.0)
        return {"state": "ok", "server_version": "9.9", "image": "img", "image_ready": True, "reason": ""}

    monkeypatch.setattr(doctor, "docker_status", stuck)
    item = _item(check_all(Settings()), "Docker")
    assert item["status"] == "warn"
    assert "启动" in item["hint"] and "Docker Desktop" in item["hint"]
    release.set()  # 让兜底线程尽快退出


def test_docker_probe_error_treated_as_not_running(monkeypatch):
    def boom():
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(doctor, "docker_status", boom)
    item = _item(check_all(Settings()), "Docker")
    assert item["status"] == "warn" and "启动" in item["hint"]


# ---- 模型配置 ----------------------------------------------------------------------

def test_model_missing_is_fail(monkeypatch):
    for name in ("EASYCODE_MODEL", "EASYCODE_BASE_URL", "EASYCODE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    item = _item(check_all(Settings()), "模型")
    assert item["status"] == "fail"
    for key in ("EASYCODE_MODEL", "EASYCODE_BASE_URL", "EASYCODE_API_KEY"):
        assert key in item["hint"]
    assert ".env" in item["hint"]


def test_model_configured_report_hides_key_and_path(monkeypatch):
    """已配置 → ok；报告只含模型名与 协议+主机+端口；密钥值与路径/查询串一律不出现。"""
    monkeypatch.setenv("EASYCODE_MODEL", "gpt-x")
    monkeypatch.setenv("EASYCODE_BASE_URL", "https://api.host.example:8443/v1?key=leak-me-not")
    monkeypatch.setenv("EASYCODE_API_KEY", UNIQUE_KEY)
    items = check_all(Settings())
    item = _item(items, "模型")
    assert item["status"] == "ok"
    assert "gpt-x" in item["detail"]
    assert "https://api.host.example:8443" in item["detail"]
    assert "已设置" in item["detail"]
    assert "/v1" not in item["detail"]
    report = render(items)
    assert UNIQUE_KEY not in report
    assert "leak-me-not" not in report


def test_model_key_hidden_even_if_splattered_into_model_name(monkeypatch):
    """极端配置把 key 拼进模型名：兜底逻辑也要把它抹掉。"""
    monkeypatch.setenv("EASYCODE_MODEL", "x " + UNIQUE_KEY)
    monkeypatch.setenv("EASYCODE_BASE_URL", "https://h.example/v1")
    monkeypatch.setenv("EASYCODE_API_KEY", UNIQUE_KEY)
    item = _item(check_all(Settings()), "模型")
    assert item["status"] == "ok"
    assert UNIQUE_KEY not in item["detail"] and "已设置" in item["detail"]


# ---- 数据目录 ----------------------------------------------------------------------

def test_data_dir_writable_ok(tmp_path):
    item = _item(check_all(Settings()), "数据目录")
    data_dir = tmp_path / "easycode-data"
    assert item["status"] == "ok" and data_dir.is_dir()
    assert list(data_dir.iterdir()) == []  # 探针文件写完就删，不留痕迹


def test_data_dir_unwritable_is_fail(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("EASYCODE_DATA_DIR", str(blocker / "child"))  # 父级是普通文件，必写不进去
    item = _item(check_all(Settings()), "数据目录")
    assert item["status"] == "fail" and item["hint"]


# ---- 工作目录 ----------------------------------------------------------------------

def test_workspace_missing_is_fail(tmp_path):
    item = _item(check_all(Settings(), workspace=tmp_path / "nope"), "工作目录")
    assert item["status"] == "fail" and item["hint"]


def test_workspace_without_git_warns_git_init(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    item = _item(check_all(Settings(), workspace=plain), "工作目录")
    assert item["status"] == "warn"
    assert "git init" in item["hint"]


def test_workspace_git_repo_is_ok(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=False)
    assert (repo / ".git").exists()
    item = _item(check_all(Settings(), workspace=repo), "工作目录")
    assert item["status"] == "ok"


def test_workspace_not_checked_when_not_given():
    assert all(entry["name"] != "工作目录" for entry in check_all(Settings()))


# ---- render / overall --------------------------------------------------------------

def test_render_lists_items_overview_and_hints():
    items = [
        {"name": "Python", "status": "ok", "detail": "3.13.2", "hint": ""},
        {"name": "Docker", "status": "warn", "detail": "已安装但引擎未启动", "hint": "启动 Docker Desktop"},
        {"name": "模型", "status": "fail", "detail": "未配置", "hint": "去 .env 配置"},
    ]
    report = render(items)
    for name in ("Python", "Docker", "模型"):
        assert name in report
    assert "✓ Python：3.13.2" in report
    assert "! Docker：已安装但引擎未启动" in report
    assert "× 模型：未配置" in report
    assert "  → 提示：启动 Docker Desktop" in report
    assert "  → 提示：去 .env 配置" in report
    assert "共 3 项" in report and "1 项正常" in report and "1 项提醒" in report and "1 项不通" in report


def test_overall_codes():
    ok = {"name": "a", "status": "ok", "detail": "", "hint": ""}
    warn = {"name": "b", "status": "warn", "detail": "", "hint": ""}
    fail = {"name": "c", "status": "fail", "detail": "", "hint": ""}
    assert overall([ok]) == 0
    assert overall([ok, warn]) == 0
    assert overall([fail]) == 1
    assert overall([ok, warn, fail]) == 1


# ---- CLI 入口 ----------------------------------------------------------------------

def test_cli_doctor_help(monkeypatch, capsys):
    """顶层 --help 列出 doctor（中文描述），doctor --help 能解析且不报错。"""
    monkeypatch.setattr(sys, "argv", ["easycode", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    top_help = capsys.readouterr().out
    assert "doctor" in top_help and "体检" in top_help

    monkeypatch.setattr(sys, "argv", ["easycode", "doctor", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "doctor" in out and "--cwd" in out


def test_cli_main_doctor_all_set_exit_zero(monkeypatch, capsys):
    _as_windows_with_bash(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["easycode", "doctor"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in ("Python", "Git", "本机 shell", "Docker", "模型", "数据目录"):
        assert name in out
    assert "已设置" in out


def test_cli_main_doctor_cwd_missing_dir_exits_one(monkeypatch, tmp_path):
    _as_windows_with_bash(monkeypatch)
    missing = tmp_path / "no-such-dir"
    monkeypatch.setattr(sys, "argv", ["easycode", "doctor", "--cwd", str(missing)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1


def test_cli_main_doctor_cwd_non_repo_warns_but_exits_zero(monkeypatch, tmp_path, capsys):
    _as_windows_with_bash(monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(sys, "argv", ["easycode", "doctor", "--cwd", str(plain)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0  # 非 git 仓库只是提醒
    assert "工作目录" in capsys.readouterr().out


def test_cmd_doctor_direct_call_model_missing_exits_one(monkeypatch):
    """cmd_doctor(args) 可直接调用：模型未配置时返回 1。"""
    _as_windows_with_bash(monkeypatch)
    for name in ("EASYCODE_MODEL", "EASYCODE_BASE_URL", "EASYCODE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert cmd_doctor(argparse.Namespace(cwd=None)) == 1


def test_python_m_easycode_subprocess_help():
    """`python -m easycode`（__main__.py）：doctor --help 不报错，顶层 --help 列出 run/serve/doctor。

    走子进程真跑一次模块入口；PYTHONPATH 指到本仓 src，避免依赖安装方式。
    """
    import os
    from pathlib import Path
    src = str(Path(doctor.__file__).resolve().parent.parent)
    existing = os.environ.get("PYTHONPATH")
    env = dict(os.environ, PYTHONPATH=f"{src}{os.pathsep}{existing}" if existing else src)
    for argv, expected in (
        (["-m", "easycode", "doctor", "--help"], ("doctor", "--cwd")),
        (["-m", "easycode", "--help"], ("run", "serve", "doctor")),
    ):
        result = subprocess.run([sys.executable, *argv], capture_output=True,
                                encoding="utf-8", errors="replace", env=env, timeout=60)
        assert result.returncode == 0, f"{argv} 退出码 {result.returncode}：{result.stderr}"
        for token in expected:
            assert token in result.stdout, f"{argv} 输出缺少 {token}"
