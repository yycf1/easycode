"""easycode doctor：一条命令检查运行环境——能不能跑、哪里没就绪、怎么修。

check_all 逐项探测（Python 版本 / Git / 本机 shell / Docker / 模型配置 / 数据目录，
可选加查工作目录），每项给 status（ok / warn / fail）、detail 和一条可操作的 hint；
render 输出人读的报告，overall 给出进程退出码（有 fail 才算 1，提醒不算失败）。
任何情况下输出都不得包含 API key 的值：模型一项只显示 协议+主机名+端口 与"已设置"。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
import uuid
from pathlib import Path

from easycode.runners import default_image, docker_status, local_shell

# docker_status() 内部每个子进程探测各带 15s 超时，正常最慢约 30s；这里再整体兜一道：
# 探测线程卡死时最多等这么久，之后按"引擎未启动"处理，doctor 绝不无限等。
DOCKER_PROBE_TIMEOUT = 45.0

_FALLBACK_MIN_PYTHON = (3, 11)  # pyproject.toml 缺失或解析失败时的兜底，与 requires-python = ">=3.11" 一致

_MARKS = {"ok": "✓", "warn": "!", "fail": "×"}
_LABELS = {"ok": "正常", "warn": "提醒", "fail": "不通"}


def min_python_version(root):
    """项目要求的最低 Python 版本 (major, minor)：读 root/pyproject.toml 的 requires-python。

    文件缺失或解析失败回退 (3, 11)——doctor 自己不该因为体检而崩。
    """
    spec = ""
    try:
        import tomllib
        data = tomllib.loads((Path(root) / "pyproject.toml").read_text(encoding="utf-8"))
        spec = str(data.get("project", {}).get("requires-python", ""))
    except (OSError, ValueError, ModuleNotFoundError):
        spec = ""
    match = re.search(r"(\d+)\.(\d+)", spec)
    return (int(match.group(1)), int(match.group(2))) if match else _FALLBACK_MIN_PYTHON


def _python_check(settings):
    minimum = min_python_version(settings.root)
    info = sys.version_info
    current = ".".join(str(part) for part in info[:3])
    if (info[0], info[1]) < minimum:
        required = f"{minimum[0]}.{minimum[1]}"
        return {"name": "Python", "status": "fail",
                "detail": f"当前 {current}，项目要求 ≥ {required}",
                "hint": f"安装 Python {required} 或更高版本，再用它运行 EasyCode"}
    return {"name": "Python", "status": "ok", "detail": current, "hint": ""}


def _git_version(git):
    """git --version 的首行输出（如 "git version 2.45.0"）；执行失败返回空串。"""
    try:
        probe = subprocess.run([git, "--version"], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = (probe.stdout or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def _git_check():
    git = shutil.which("git")
    if not git:
        return {"name": "Git", "status": "fail", "detail": "PATH 里找不到 git",
                "hint": "安装 Git（Windows 建议 Git for Windows，自带 Git Bash）后重试"}
    version = _git_version(git)
    detail = f"{version}（{git}）" if version else git
    return {"name": "Git", "status": "ok", "detail": detail, "hint": ""}


def _is_windows():
    """本机 shell 检查的平台分支；单独拎成函数便于测试切换，不动 os.name（pathlib 靠它选路径风格）。"""
    return os.name == "nt"


def _shell_check():
    """本机执行（--backend local）用的 shell：Windows 找 Git Bash，其余系统直接用系统 sh。"""
    if not _is_windows():
        return {"name": "本机 shell", "status": "ok",
                "detail": "非 Windows 系统，本机执行直接用系统 shell（sh）", "hint": ""}
    shell = local_shell()
    if shell:
        configured = (os.environ.get("EASYCODE_SHELL") or "").strip()
        if configured and os.path.normpath(configured) == os.path.normpath(shell):
            detail = f"{shell}（已采用环境变量 EASYCODE_SHELL）"
        elif configured:
            detail = f"{shell}（EASYCODE_SHELL 未被采用，已回退为按 Git 安装位置推导）"
        else:
            detail = f"{shell}（Git Bash，按 Git 安装位置推导；可用 EASYCODE_SHELL 显式指定）"
        return {"name": "本机 shell", "status": "ok", "detail": detail, "hint": ""}
    return {"name": "本机 shell", "status": "warn",
            "detail": "没找到 Git Bash：本机执行会退回 cmd /c，模型写的命令更容易出错",
            "hint": "安装 Git for Windows（自带 Git Bash），或用环境变量 EASYCODE_SHELL 指定一个 bash.exe"}


def _docker_status_guarded():
    """docker_status() 的整体超时保护：探测卡住时按 not_running 处理，而不是无限等。"""
    box = {}
    probe_fn = docker_status  # 调用时取模块级引用（测试可以整只替换）

    def probe():
        try:
            box["status"] = probe_fn()
        except Exception as error:  # 探测自身出错也归为未启动，doctor 不因此崩
            box["status"] = {"state": "not_running", "server_version": None, "image": default_image(),
                             "image_ready": None,
                             "reason": f"Docker 状态探测出错（{error}），按引擎未启动处理。"}

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    worker.join(DOCKER_PROBE_TIMEOUT)
    if "status" not in box:
        return {"state": "not_running", "server_version": None, "image": default_image(),
                "image_ready": None,
                "reason": f"Docker 状态探测超过 {DOCKER_PROBE_TIMEOUT:g} 秒未返回，按引擎未启动处理。"}
    return box["status"]


def _docker_check():
    status = _docker_status_guarded()
    image = status.get("image") or default_image()
    version = (status.get("server_version") or "").strip() or "未知"
    if status.get("state") == "not_installed":
        return {"name": "Docker", "status": "warn",
                "detail": "未安装 Docker：PATH 里找不到 docker 可执行文件",
                "hint": "安装 Docker Desktop；可信目录也可以改用本机执行（easycode run --backend local）"}
    if status.get("state") != "ok":
        return {"name": "Docker", "status": "warn",
                "detail": "Docker 已安装，但引擎未启动或没有响应",
                "hint": "先启动 Docker Desktop（Linux 上是 docker 服务），等引擎就绪后再试"}
    if not status.get("image_ready"):
        return {"name": "Docker", "status": "warn",
                "detail": f"Docker 引擎可用（server {version}），但默认镜像 {image} 还没构建",
                "hint": f"在 EasyCode 仓库根目录执行：docker build -f Dockerfile.runner -t {image} ."}
    return {"name": "Docker", "status": "ok",
            "detail": f"Docker 引擎可用（server {version}），镜像 {image} 已就绪", "hint": ""}


def _endpoint_origin(base_url):
    """接口地址只保留 协议+主机名+端口：路径、查询串、用户凭证一律不进输出。"""
    parts = urllib.parse.urlsplit(base_url)
    host = parts.hostname or ""
    if not host:
        return "（接口地址无法解析，已省略）"
    if ":" in host:  # IPv6 字面量补上方括号
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    origin = f"{parts.scheme or 'http'}://{host}"
    return f"{origin}:{port}" if port else origin


def _model_check(settings):
    """模型配置检查。detail 只含模型名与接口的 协议+主机+端口；API key 的值任何情况不外泄。"""
    if not settings.model_ready:
        entries = [("EASYCODE_MODEL", settings.model), ("EASYCODE_BASE_URL", settings.base_url),
                   ("EASYCODE_API_KEY", settings.api_key)]
        missing = "、".join(name for name, value in entries if not value)
        detail = "模型未配置" + (f"（缺 {missing}）" if missing else "")
        return {"name": "模型", "status": "fail", "detail": detail,
                "hint": "在 EasyCode 仓库根目录的 .env 里设置 EASYCODE_MODEL / EASYCODE_BASE_URL / "
                        "EASYCODE_API_KEY（键名见 .env.example），保存后重新运行"}
    key = settings.api_key
    detail = f"模型 {settings.model}；接口 {_endpoint_origin(settings.base_url)}；密钥已设置"
    if key and key in detail:  # 极端配置把 key 拼进了模型名/地址：兜底抹掉，绝不让它进输出
        detail = detail.replace(key, "已设置")
    return {"name": "模型", "status": "ok", "detail": detail, "hint": ""}


def _data_dir_check(settings):
    """数据目录要能创建、能写：实际落一个探针文件再删掉，不留痕迹。"""
    data_dir = settings.data_dir
    probe = data_dir / f".doctor-probe-{uuid.uuid4().hex[:8]}"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as error:
        reason = error.strerror or str(error)
        return {"name": "数据目录", "status": "fail",
                "detail": f"数据目录不可用：{data_dir}（{reason}）",
                "hint": "检查 EASYCODE_DATA_DIR 指向的位置和磁盘权限，或换一个可写目录"}
    return {"name": "数据目录", "status": "ok", "detail": f"{data_dir}（可创建、可写）", "hint": ""}


def _workspace_check(workspace):
    """工作目录检查：不存在 fail；不是 git 仓库 warn（改动记录/回退依赖不了 git 历史）。"""
    workspace = Path(workspace)
    if not workspace.exists():
        return {"name": "工作目录", "status": "fail", "detail": f"目录不存在：{workspace}",
                "hint": "确认路径是否写对，或先创建这个目录"}
    if not workspace.is_dir():
        return {"name": "工作目录", "status": "fail", "detail": f"不是目录：{workspace}",
                "hint": "--cwd 应指向一个目录"}
    if not (workspace / ".git").exists():
        return {"name": "工作目录", "status": "warn",
                "detail": f"{workspace} 不是 git 仓库：改动记录与回退依赖不了 git 历史",
                "hint": "在该目录执行 git init，或换一个已是 git 仓库的目录"}
    return {"name": "工作目录", "status": "ok", "detail": str(workspace), "hint": ""}


def check_all(settings, workspace=None):
    """环境体检：返回检查项列表，每项 {name, status, detail, hint}；workspace 传了才查工作目录。"""
    items = [_python_check(settings), _git_check(), _shell_check(),
             _docker_check(), _model_check(settings), _data_dir_check(settings)]
    if workspace is not None:
        items.append(_workspace_check(workspace))
    return items


def render(items):
    """体检报告文本：首行总览，每项一行（✓ / ! / ×），warn/fail 下一行缩进给提示。"""
    counts = {label: 0 for label in _LABELS}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    lines = [f"环境检查：共 {len(items)} 项 —— "
             f"{counts['ok']} 项正常，{counts['warn']} 项提醒，{counts['fail']} 项不通"]
    for item in items:
        mark = _MARKS.get(item["status"], "?")
        detail = item.get("detail") or ""
        lines.append(f"{mark} {item['name']}：{detail}" if detail else f"{mark} {item['name']}")
        if item["status"] in ("warn", "fail"):
            hint = item.get("hint") or ""
            if hint:
                lines.append(f"  → 提示：{hint}")
    return "\n".join(lines)


def overall(items):
    """退出码：有任何 fail 返回 1；全 ok 或只有 warn 返回 0。"""
    return 1 if any(item.get("status") == "fail" for item in items) else 0
