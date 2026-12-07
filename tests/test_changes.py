"""会话改动记录：快照清单、外部进程可见性、不碰用户 git 仓库、排除表、还原与安全边界。

对应 docs/会话改动记录设计.md 里的验收项 C1～C12；全部使用自建临时工作区，
不碰任何真实目录，也不假设文件权限位（符号链接建不出来就跳过该条断言）。
"""
import os
import shutil
import subprocess
import sys

import pytest

from easycode.changes import ChangeTracker, ChangeTrackingError

# 干净环境给测试自己要跑的 git 子进程用：避免继承GIT_*变量串到别的仓库
_CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def make_tracker(tmp_path, **kwargs):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ChangeTracker(ws, tmp_path / "snaps" / "git", **kwargs)


def wf(ws, rel, data: bytes):
    """按字节写文件（精确控制 CRLF 等内容），自动建父目录。"""
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def tree_bytes(root) -> dict:
    """收集目录下全部文件的字节内容（相对路径，正斜杠），用于逐字节对比。"""
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            out[path.relative_to(root).as_posix()] = path.read_bytes()
    return out


def test_snapshot_changes_lists_three_kinds(tmp_path, capsys):
    """C1：改动一个、新建一个、删除一个，清单恰好这三项且状态正确。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    wf(ws, "a.txt", b"one\n")
    wf(ws, "old.txt", b"gone\n")
    wf(ws, "sub/b.txt", b"bee\n")
    a = tracker.snapshot("A")
    assert a and tracker.last_reason is None
    (ws / "a.txt").write_bytes(b"uno\n")
    (ws / "old.txt").unlink()
    wf(ws, "new.txt", b"fresh\n")
    b = tracker.snapshot("B")
    assert b and b != a
    assert tracker.changes(a, b) == [
        {"path": "a.txt", "status": "modified"},
        {"path": "new.txt", "status": "added"},
        {"path": "old.txt", "status": "deleted"},
    ]
    assert tracker.changes(a, a) == []
    assert capsys.readouterr().out == ""  # 模块不向标准输出打印任何东西


def test_changes_see_external_subprocess_writes(tmp_path):
    """C2：subprocess 起子进程写文件，同样出现在清单里。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    a = tracker.snapshot("A")
    script = "import sys\nopen(sys.argv[1], 'wb').write(b'written by child\\n')\n"
    subprocess.run([sys.executable, "-c", script, str(ws / "child.txt")], check=True)
    b = tracker.snapshot("B")
    assert {"path": "child.txt", "status": "added"} in tracker.changes(a, b)


def test_workspace_git_repo_untouched(tmp_path):
    """C3：工作区本身是 git 仓库且带未提交改动时，它的 HEAD 与 porcelain 调用前后不变。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    wf(ws, "keep.txt", b"keep\n")
    wf(ws, "dirty.txt", b"user edited\n")

    def git_run(*args):
        subprocess.run(["git", *args], cwd=ws, capture_output=True, check=True, env=_CLEAN_ENV)

    git_run("init", "-q")
    git_run("add", "-A")
    git_run("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "init")
    (ws / "dirty.txt").write_bytes(b"user edited again\n")  # 用户自己未提交的改动

    def state():
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True,
                              check=True, env=_CLEAN_ENV).stdout
        status = subprocess.run(["git", "status", "--porcelain"], cwd=ws, capture_output=True,
                                check=True, env=_CLEAN_ENV).stdout
        return head, status

    before = state()
    tracker = ChangeTracker(ws, tmp_path / "snaps" / "git")
    a = tracker.snapshot("A")
    assert state() == before  # 拍快照本身不动用户的仓库
    assert tracker.file_text(a, "dirty.txt") == "user edited again\n"  # 基线带上用户的未提交内容

    (ws / "dirty.txt").write_bytes(b"agent edited\n")
    wf(ws, "agent.txt", b"agent file\n")
    b = tracker.snapshot("B")
    report = tracker.changes(a, b)
    assert {(item["path"], item["status"]) for item in report} == {
        ("agent.txt", "added"),
        ("dirty.txt", "modified"),
    }
    assert all(not item["path"].startswith(".git") for item in report)  # 用户的 .git 不进清单
    tracker.restore(a, [item["path"] for item in report])
    assert state() == before  # HEAD 与 porcelain 完全一致，用户的 .git 没被碰


def test_builtin_excludes_and_gitignore_respected(tmp_path):
    """C4：内置排除目录与工作区 .gitignore 列的文件都不进快照。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    (ws / ".gitignore").write_bytes(b"secret.txt\nlogs/\n")
    wf(ws, "keep.txt", b"v1\n")
    wf(ws, "secret.txt", b"s1\n")
    wf(ws, "node_modules/pkg/x.js", b"js1\n")
    wf(ws, ".venv/pyvenv.cfg", b"v\n")
    wf(ws, "__pycache__/m.pyc", b"c\n")
    wf(ws, ".easycode/memory.md", b"m\n")
    wf(ws, ".data/store.db", b"d\n")
    wf(ws, "logs/app.log", b"l\n")
    a = tracker.snapshot("A")
    assert a
    (ws / "keep.txt").write_bytes(b"v2\n")
    (ws / "secret.txt").write_bytes(b"s2\n")
    (ws / "node_modules/pkg/x.js").write_bytes(b"js2\n")
    b = tracker.snapshot("B")
    assert tracker.changes(a, b) == [{"path": "keep.txt", "status": "modified"}]
    for hidden in ("secret.txt", "node_modules/pkg/x.js", ".venv/pyvenv.cfg",
                   "__pycache__/m.pyc", ".easycode/memory.md", ".data/store.db", "logs/app.log"):
        assert tracker.file_bytes(a, hidden) is None
    assert tracker.file_bytes(a, "keep.txt") == b"v1\n"


def test_unicode_space_nested_paths_roundtrip(tmp_path):
    """C5：中文、空格、多级目录都能正确进清单并正确还原。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    p1, c1 = "目录 一/内 层/文 档.txt", "中文内容\r\n第二行\r\n".encode("utf-8")
    p2, c2 = "a b/c d.txt", b"spaced\n"
    p3, c3 = "顶层 中文.md", b"# hello\n"
    wf(ws, p1, c1)
    wf(ws, p2, c2)
    wf(ws, p3, c3)
    a = tracker.snapshot("A")
    wf(ws, p1, c1 + "改动\r\n".encode("utf-8"))
    (ws / p3).unlink()
    wf(ws, "新 目录/带 空格 新文件.log", b"created\n")
    b = tracker.snapshot("B")
    report = tracker.changes(a, b)
    assert {(item["path"], item["status"]) for item in report} == {
        ("新 目录/带 空格 新文件.log", "added"),
        ("目录 一/内 层/文 档.txt", "modified"),
        ("顶层 中文.md", "deleted"),
    }
    assert report == sorted(report, key=lambda item: item["path"])  # 按路径排序
    tracker.restore(a, [item["path"] for item in report])
    assert (ws / p1).read_bytes() == c1
    assert (ws / p2).read_bytes() == c2
    assert (ws / p3).read_bytes() == c3
    assert not (ws / "新 目录").exists()  # 新建文件删除后，变空的父目录一并清掉


def test_restore_to_snapshot_byte_exact(tmp_path):
    """C6：restore 之后工作区与快照 A 逐字节一致（含 CRLF 与二进制）。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    originals = {
        "normal.txt": b"line1\nline2\n",
        "crlf.txt": b"win\r\nlines\r\nstay\r\n",
        "bin.dat": bytes(range(256)),
        "deep/only.txt": b"sole\n",
    }
    for rel, data in originals.items():
        wf(ws, rel, data)
    a = tracker.snapshot("A")
    (ws / "normal.txt").write_bytes(b"changed\n")
    (ws / "crlf.txt").write_bytes(b"win\r\nlines\r\nchanged\r\n")
    (ws / "bin.dat").write_bytes(b"\x00\x01binary")
    (ws / "deep/only.txt").unlink()
    b = tracker.snapshot("B")
    paths = [item["path"] for item in tracker.changes(a, b)]
    assert set(paths) == set(originals)
    tracker.restore(a, paths)
    assert tree_bytes(ws) == originals
    c = tracker.snapshot("C")
    assert tracker.changes(a, c) == []  # 与快照 A 完全一致


def test_restore_single_path_leaves_others(tmp_path):
    """C7：只还原其中一个路径，其它路径不受影响。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    wf(ws, "one.txt", b"one-1\n")
    wf(ws, "two.txt", b"two-1\n")
    a = tracker.snapshot("A")
    (ws / "one.txt").write_bytes(b"one-2\n")
    (ws / "two.txt").write_bytes(b"two-2\n")
    tracker.snapshot("B")
    assert tracker.restore(a, ["one.txt"]) == ["one.txt"]
    assert (ws / "one.txt").read_bytes() == b"one-1\n"
    assert (ws / "two.txt").read_bytes() == b"two-2\n"


def test_restore_rejects_escaping_paths_without_touching_workspace(tmp_path):
    """C8：../、绝对路径、外指符号链接都被整体拒绝，工作区一个文件都不动。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    wf(ws, "safe.txt", b"safe\n")
    wf(ws, "dir/nested.txt", b"n\n")
    a = tracker.snapshot("A")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"out\n")
    bad = ["../outside.txt", str(outside), "dir/../../escape.txt", "", ".", "C:\\abs.txt"]
    before = tree_bytes(ws)
    with pytest.raises(ChangeTrackingError) as exc:  # 好路径混在里面也必须整体拒绝
        tracker.restore(a, ["safe.txt", *bad])
    assert "../outside.txt" in str(exc.value)
    assert "C:\\abs.txt" in str(exc.value)
    assert tree_bytes(ws) == before
    link = ws / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境无法创建符号链接")
    with pytest.raises(ChangeTrackingError):
        tracker.restore(a, ["link.txt"])
    link.unlink()
    assert tree_bytes(ws) == before
    if sys.platform == "win32":  # junction 不需要特权，专门在 Windows 上验证同一套逃逸检测
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(ws / "jdir"), str(outside)],
                              capture_output=True)
        if made.returncode == 0:
            with pytest.raises(ChangeTrackingError):
                tracker.restore(a, ["jdir"])
            subprocess.run(["cmd", "/c", "rmdir", str(ws / "jdir")], capture_output=True)
            assert tree_bytes(ws) == before


def test_patch_is_unified_diff_with_headers_and_paths(tmp_path):
    """C9：patch 是非空统一差异，含 ---/+++ 行头与改动文件路径。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    wf(ws, "code.txt", b"old line\n")
    wf(ws, "多级/文件 名.md", b"# old\n")
    a = tracker.snapshot("A")
    (ws / "code.txt").write_bytes(b"new line\n")
    wf(ws, "多级/文件 名.md", b"# new\n")
    b = tracker.snapshot("B")
    patch = tracker.patch(a, b)
    assert patch.strip()
    assert "--- a/code.txt" in patch and "+++ b/code.txt" in patch
    assert "多级/文件 名.md" in patch
    patch_one = tracker.patch(a, b, paths=["code.txt"])
    assert "code.txt" in patch_one and "文件 名" not in patch_one


def test_file_text_and_bytes_return_snapshot_content(tmp_path):
    """C10：file_text/file_bytes 返回的是那一次快照时的内容。"""
    tracker = make_tracker(tmp_path)
    ws = tracker.workspace
    wf(ws, "notes.txt", "第一版\n".encode("utf-8"))
    a = tracker.snapshot("A")
    (ws / "notes.txt").write_bytes("第二版\n".encode("utf-8"))
    b = tracker.snapshot("B")
    assert tracker.file_text(a, "notes.txt") == "第一版\n"
    assert tracker.file_bytes(a, "notes.txt") == "第一版\n".encode("utf-8")
    assert tracker.file_text(b, "notes.txt") == "第二版\n"
    assert tracker.file_text(a, "没有.txt") is None
    assert tracker.file_bytes(a, "没有.txt") is None


def test_git_not_found(tmp_path, monkeypatch):
    """C11：找不到 git 时 available 为假，snapshot 返回 None。"""
    monkeypatch.setattr(shutil, "which", lambda name, **kwargs: None)
    tracker = ChangeTracker(tmp_path / "ws", tmp_path / "git")
    assert tracker.available is False
    assert tracker.snapshot("A") is None
    assert tracker.last_reason


def test_too_many_files_limit(tmp_path):
    """C12：超过 max_files 时 snapshot 返回 None 且 last_reason 为 too_many_files。"""
    tracker = make_tracker(tmp_path, max_files=1)
    ws = tracker.workspace
    wf(ws, "a.txt", b"a\n")
    wf(ws, "b.txt", b"b\n")
    assert tracker.snapshot("A") is None
    assert tracker.last_reason == "too_many_files"
    ok = make_tracker(tmp_path, max_files=2)  # 上限放宽到刚好够，就能拍成功
    assert ok.snapshot("A") is not None
    assert ok.last_reason is None


def test_snapshot_timeout_reason(tmp_path, monkeypatch):
    """补充：git 命令超时返回 None 且 last_reason 为 timeout（不抛异常）。"""
    tracker = make_tracker(tmp_path, timeout=5)
    wf(tracker.workspace, "a.txt", b"a\n")

    def slow_run(args, *, timeout=None, check=True):
        raise subprocess.TimeoutExpired(cmd="git " + args[0], timeout=timeout or 5)

    monkeypatch.setattr(tracker, "_run", slow_run)
    assert tracker.snapshot("A") is None
    assert tracker.last_reason == "timeout"


def test_child_env_strips_all_git_vars(tmp_path, monkeypatch):
    """H1：环境里所有 GIT_* 变量都被删掉——环境式配置（GIT_CONFIG_*）优先级
    高于仓库本地配置，不删会让 commit.gpgsign 之类注入压过确定性配置。"""
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    from easycode.changes import _child_env
    assert not [key for key in _child_env() if key.startswith("GIT_")]
    tracker = make_tracker(tmp_path)  # 构造与快照都带着这组污染环境跑
    wf(tracker.workspace, "a.txt", b"a\n")
    assert tracker.snapshot("A") is not None  # gpg 注入不再让提交失败
    assert tracker.last_reason is None


def test_snapshot_git_error_does_not_raise(tmp_path, monkeypatch):
    """H2：git 命令失败降级为 None（last_reason=git_error，last_error ≤200 字符），不抛业务异常。"""
    tracker = make_tracker(tmp_path)
    wf(tracker.workspace, "a.txt", b"a\n")

    def broken_run(args, *, timeout=None, check=True, work_tree=True):
        raise ChangeTrackingError("git commit 失败（退出码 128）: " + "x" * 500)

    monkeypatch.setattr(tracker, "_run", broken_run)
    assert tracker.snapshot("A") is None
    assert tracker.last_reason == "git_error"
    assert tracker.last_error is not None
    assert len(tracker.last_error) == 200  # 500 字符的长错误被截断到上限
    assert tracker.last_error.startswith("git commit 失败")


def test_snapshot_resets_reason_and_error(tmp_path):
    """H2 补充：上次失败的 reason/last_error 不残留到下一次成功的快照。"""
    tracker = make_tracker(tmp_path, max_files=1)
    wf(tracker.workspace, "a.txt", b"a\n")
    wf(tracker.workspace, "b.txt", b"b\n")
    assert tracker.snapshot("A") is None and tracker.last_reason == "too_many_files"
    ok = ChangeTracker(tracker.workspace, tracker.git_dir, max_files=10)
    handle = ok.snapshot("B")
    assert handle
    assert ok.last_reason is None and ok.last_error is None


def test_repo_construction_runs_git_only_when_needed(tmp_path, monkeypatch):
    """H3：同一个 git_dir 第二次构造不再跑十几条 git config（_run ≤2 次）；
    配置文件被人为删掉后再次构造能自动补回，快照照常可用。"""
    first = make_tracker(tmp_path)
    wf(first.workspace, "a.txt", b"a\n")
    assert first.snapshot("A") is not None

    calls: list[list[str]] = []
    original = ChangeTracker._run

    def counting_run(self, args, *, timeout=None, check=True, work_tree=True):
        calls.append(args)
        return original(self, args, timeout=timeout, check=check, work_tree=work_tree)

    monkeypatch.setattr(ChangeTracker, "_run", counting_run)
    second = make_tracker(tmp_path)
    assert len(calls) <= 2  # 配置还在：零条 git config，至多剩廉价检查
    assert second.snapshot("B") is not None
    config_text = (first.git_dir / "config").read_text(encoding="utf-8")
    assert "name = easycode" in config_text  # git 写的是 [user] 分节形式

    # 删掉配置文件与 exclude，再构造：自动补回，快照功能不受影响
    calls.clear()
    (first.git_dir / "config").unlink()
    (first.git_dir / "exclude").unlink()
    third = make_tracker(tmp_path)
    assert "name = easycode" in (first.git_dir / "config").read_text(encoding="utf-8")
    assert (first.git_dir / "exclude").exists()
    assert third.snapshot("C") is not None
