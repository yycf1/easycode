"""EasyCode web 工作台 API：会话 CRUD + SSE 事件流 + steering。

SSE 模式沿用已在本地压过的形态：0.4s 轮询事件游标、Last-Event-ID
断线续传、定期 heartbeat、终态且无新事件时关流；客户端断开由 starlette 以
GeneratorExit 终止生成器。
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from easycode.changes import ChangeTrackingError
from easycode.service import TERMINAL_STATUS, SessionService
from easycode.settings import Settings

WEB_DIR = Path(__file__).parent / "web"

EXAMPLE_WORKSPACE = "示例（只读）"   # 示例会话的工作区标记名：没有真实目录，也不该有

CHANGES_TEXT_LIMIT = 200_000    # 单侧文件文本的字符上限，超出截断并置 *_truncated
CHANGES_PATCH_LIMIT = 400_000   # 补丁文本的字符上限


def _read_side(tracker, tree, path):
    """读快照 tree 里某路径的一侧内容：(binary, text, truncated)。

    路径在该侧不存在（会话新建/删除）→ (False, None, False)，不算二进制；
    含 NUL 字节或解不出 UTF-8 视为二进制，文本给 None。
    """
    raw = tracker.file_bytes(tree, path)
    if raw is None:
        return False, None, False
    if b"\x00" in raw:
        return True, None, False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return True, None, False
    truncated = len(text) > CHANGES_TEXT_LIMIT
    return False, (text[:CHANGES_TEXT_LIMIT] if truncated else text), truncated


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cwd: str = Field(min_length=1, max_length=500)
    task: str = Field(min_length=1, max_length=20000)
    backend: str = Field(default="docker", pattern="^(docker|local)$")
    tools: list[str] = Field(default_factory=list, max_length=8)
    max_steps: int = Field(default=200, ge=1, le=1000)
    max_cost: float | None = Field(default=None, gt=0, le=50)
    max_seconds: int = Field(default=1800, ge=10, le=7200)
    command_timeout: int = Field(default=60, ge=1, le=600)


class SteerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=6000)


class ContinueBody(SteerBody):
    pass


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=64)
    approved: bool


class ModelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=300)
    api_key: str = Field(default="", max_length=300)


class PickBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    initial: str = Field(default="", max_length=500)


class RenameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)


class RestoreBody(BaseModel):
    """还原改动：{"paths": [...]} 指定路径，或 {"all": true} 全部还原。"""
    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(default_factory=list, max_length=2000)
    all: bool = False


def create_app(settings=None):
    settings = settings or Settings()
    service = SessionService(settings)

    @asynccontextmanager
    async def lifespan(app):
        yield
        service.close()

    app = FastAPI(title="EasyCode", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])

    @app.get("/")
    def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/api/config")
    def config():
        return settings.public()

    @app.get("/api/sessions")
    def sessions():
        return service.store.list()

    @app.post("/api/sessions", status_code=201)
    def start(body: StartBody):
        try:
            return service.start(cwd=body.cwd, task=body.task, backend=body.backend,
                                 tools=body.tools or None, max_steps=body.max_steps,
                                 max_cost=body.max_cost, max_seconds=body.max_seconds,
                                 command_timeout=body.command_timeout)
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.get("/api/sessions/{session_id}")
    def session_detail(session_id: str):
        session = service.store.get(session_id)
        if session is None:
            raise HTTPException(404, "会话不存在。")
        return session

    @app.delete("/api/sessions/{session_id}")
    def session_delete(session_id: str):
        if not service.delete_session(session_id):
            raise HTTPException(404, "会话不存在。")
        return {"deleted": True}

    @app.patch("/api/sessions/{session_id}")
    def session_rename(session_id: str, body: RenameBody):
        """会话重命名（pisesh 式自定义标题）；只改展示标题，不动事件流。"""
        title = body.title.strip()
        if not title:
            raise HTTPException(400, "标题不能为空。")
        try:
            service.store.update(session_id, title=title)
        except KeyError:
            raise HTTPException(404, "会话不存在。")
        return service.store.get(session_id)

    @app.get("/api/sessions/{session_id}/events")
    def session_events(session_id: str, after: int = 0):
        if service.store.get(session_id) is None:
            raise HTTPException(404, "会话不存在。")
        return service.store.events(session_id, after=after)

    @app.get("/api/sessions/{session_id}/stream")
    def session_stream(session_id: str, request: Request, after: int = 0):
        if service.store.get(session_id) is None:
            raise HTTPException(404, "会话不存在。")

        def generate():
            cursor, terminal_beats = after, 0
            while True:
                events = service.store.events(session_id, after=cursor)
                for event in events:
                    cursor = event["id"]
                    yield f"id: {event['id']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                row = service.store.get(session_id)
                if row is None:  # 会话已删除：立即收尾，不空转心跳
                    yield f"data: {json.dumps({'kind': 'close', 'data': {'reason': 'deleted'}}, ensure_ascii=False)}\n\n"
                    return
                status = row["status"]
                if events:
                    terminal_beats = 0
                elif status in TERMINAL_STATUS:
                    terminal_beats += 1
                    if terminal_beats >= 5:
                        yield f"data: {json.dumps({'kind': 'close', 'data': {}}, ensure_ascii=False)}\n\n"
                        return
                else:
                    yield f"data: {json.dumps({'kind': 'heartbeat', 'data': {}}, ensure_ascii=False)}\n\n"
                time.sleep(0.4)

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/sessions/{session_id}/steer")
    def session_steer(session_id: str, body: SteerBody):
        try:
            depth = service.steer(session_id, body.text)
        except KeyError:
            raise HTTPException(404, "会话不存在。")
        except ValueError as error:
            raise HTTPException(400, str(error))
        return {"queued": True, "depth": depth}

    @app.post("/api/sessions/{session_id}/approve")
    def session_approve(session_id: str, body: ApproveBody):
        """危险命令的人工确认：批准或拒绝那一次 approval_request。"""
        if service.store.get(session_id) is None:
            raise HTTPException(404, "会话不存在。")
        try:
            return service.approve(session_id, body.request_id, body.approved)
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.post("/api/sessions/{session_id}/continue")
    def session_continue(session_id: str, body: ContinueBody):
        try:
            return service.continue_session(session_id, body.text)
        except KeyError:
            raise HTTPException(404, "会话不存在。")
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.get("/api/sessions/{session_id}/export")
    def session_export(session_id: str):
        """JSONL 会话导出（pi 对齐：文档化格式，可自动后处理）。首行是会话元数据。"""
        from fastapi.responses import Response
        session = service.store.get(session_id)
        if session is None:
            raise HTTPException(404, "会话不存在。")
        lines = [json.dumps({"kind": "session", "data": session}, ensure_ascii=False)]
        for event in service.store.events_all(session_id):
            lines.append(json.dumps({"kind": event["kind"], "created": event["created"],
                                     "data": event["data"]}, ensure_ascii=False))
        return Response("\n".join(lines) + "\n", media_type="application/x-ndjson",
                        headers={"Content-Disposition": f'attachment; filename="{session_id}.jsonl"'})

    @app.post("/api/sessions/{session_id}/cancel")
    def session_cancel(session_id: str):
        if service.store.get(session_id) is None:
            raise HTTPException(404, "会话不存在。")
        service.cancel(session_id)
        return {"cancelling": True}

    # ---- 示例会话：包内真实录制（已匿名化）的一键导入 -----------------------------------

    def _load_example():
        """读包内示例会话文件：首行是会话元数据，其余逐条是事件（导出格式）。"""
        path = WEB_DIR / "examples" / "demo-session.jsonl"
        if not path.exists():
            raise HTTPException(404, "示例会话文件没有随包带上。")
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
        if not entries or entries[0].get("kind") != "session":
            raise HTTPException(500, "示例会话文件的首行不是会话元数据。")
        return entries[0].get("data") or {}, entries[1:]

    @app.post("/api/sessions/example", status_code=201)
    def session_example():
        """一键导入包内示例会话：建一条终态会话行，事件按原序带原时刻写入。

        时间戳保留原值——结果卡的用时按事件时刻差算，重排会归零；会话行的
        created 仍是导入时刻（侧栏「刚刚」）。不做防重导入：点几次就多几份，
        删除照常；改动记录没有快照，改动面板走正常的不可用降级。
        """
        meta, events = _load_example()
        task = str(meta.get("task") or meta.get("title") or "示例会话")
        session_id = uuid.uuid4().hex[:16]
        service.store.create(session_id, {
            "title": f"示例 · {task}"[:80], "task": task,
            "workspace": EXAMPLE_WORKSPACE,
            "model": meta.get("model"), "backend": meta.get("backend", "local"),
            "tools": meta.get("tools") or [], "round": meta.get("round", 1),
            "limits": meta.get("limits") or {"max_steps": 200, "max_cost": None,
                                             "max_seconds": 1800, "command_timeout": 60},
            "tokens": meta.get("tokens") or {"prompt": 0, "completion": 0},
            "cached_tokens": meta.get("cached_tokens", 0),
            "cost": meta.get("cost"), "calls": meta.get("calls", 0),
            "example": True,
            "changes": {"before": None, "after": None, "reason": "example", "count": None}})
        for event in events:
            service.store.event(session_id, str(event.get("kind") or "probe"),
                                event.get("data") or {}, created=event.get("created"))
        service.store.update(session_id, status="completed")
        return service.store.get(session_id)

    # ---- 会话改动记录：清单 / 单文件内容与补丁 / 还原 ---------------------------------

    def _changes_context(session_id):
        """文件与还原接口共用的校验：404 会话不存在；409 改动记录不可用（带原因）。"""
        session = service.store.get(session_id)
        if session is None:
            raise HTTPException(404, "会话不存在。")
        record = session.get("changes") or {}
        before, after = record.get("before"), record.get("after")
        if not (before and after):
            raise HTTPException(409, f"改动记录不可用（原因：{record.get('reason') or '未知'}）。")
        tracker = service.open_tracker(session["workspace"], session_id)
        if tracker is None:
            raise HTTPException(409, "改动记录不可用（原因：git_error）。")
        return before, after, tracker

    @app.get("/api/sessions/{session_id}/changes")
    def session_changes(session_id: str):
        """整个会话到目前为止的改动清单；available 由 before/after 句柄都存在推出。"""
        try:
            return service.changes_summary(session_id)
        except KeyError:
            raise HTTPException(404, "会话不存在。")

    @app.get("/api/sessions/{session_id}/changes/file")
    def session_changes_file(session_id: str, path: str):
        """改动清单里单个文件的改前/改后文本与统一补丁；二进制只给 binary 标记。"""
        posix = path.replace("\\", "/")
        before, after, tracker = _changes_context(session_id)
        try:
            items = tracker.changes(before, after)
            status = next((item["status"] for item in items if item["path"] == posix), None)
            if status is None:
                raise HTTPException(404, "路径不在改动清单里。")
            side_before = _read_side(tracker, before, posix)
            side_after = _read_side(tracker, after, posix)
            patch = tracker.patch(before, after, paths=[posix])
        except ChangeTrackingError as error:
            raise HTTPException(409, f"改动记录不可用（原因：{error}）。")
        binary = side_before[0] or side_after[0]
        before_text, after_text = side_before[1], side_after[1]
        before_truncated, after_truncated = side_before[2], side_after[2]
        if binary:  # 二进制文件不给文本（一侧是二进制就整体按二进制处理）
            before_text = after_text = None
            before_truncated = after_truncated = False
        patch_truncated = len(patch) > CHANGES_PATCH_LIMIT
        return {"path": posix, "status": status, "binary": binary,
                "before_text": before_text, "after_text": after_text,
                "before_truncated": before_truncated, "after_truncated": after_truncated,
                "patch": patch[:CHANGES_PATCH_LIMIT] if patch_truncated else patch,
                "patch_truncated": patch_truncated}

    @app.post("/api/sessions/{session_id}/changes/restore")
    def session_changes_restore(session_id: str, body: RestoreBody):
        """把改动还原成会话开始前的样子；覆盖当前内容、不可撤销，接口不做二次确认。"""
        if not body.all and not any(path.strip() for path in body.paths):
            raise HTTPException(400, "请给出要还原的路径（paths），或 all=true 全部还原。")
        try:
            return service.restore_changes(session_id, paths=body.paths, restore_all=body.all)
        except KeyError:
            raise HTTPException(404, "会话不存在。")
        except ChangeTrackingError as error:  # 模块的拒绝原因原样带回；一个文件都没动
            raise HTTPException(400, str(error))
        except ValueError as error:  # 会话还在运行 / 改动记录不可用
            raise HTTPException(409, str(error))

    @app.get("/api/model")
    def model_get():
        from easycode.model_config import public_model_settings
        return public_model_settings(settings)

    @app.get("/api/providers")
    def providers_get():
        from easycode.model_config import PROVIDERS
        return {"items": PROVIDERS}

    @app.put("/api/model")
    def model_put(body: ModelBody):
        """写入 .env 并即时生效；api_key 留空表示沿用已保存的密钥（页面只显示掩码）。"""
        from easycode.model_config import API_KEY_KEY, apply_to_process, public_model_settings, read_env_config, write_env_config
        current = read_env_config(settings.env_path)
        api_key = body.api_key.strip() or current[API_KEY_KEY] or settings.api_key
        if not api_key:
            raise HTTPException(400, "请填写密钥。")
        values = write_env_config(settings.env_path, model=body.model.strip(),
                                  base_url=body.base_url.strip().rstrip("/"), api_key=api_key)
        apply_to_process(values)
        return public_model_settings(settings)

    @app.post("/api/model/test")
    def model_test(body: ModelBody):
        from easycode.model_config import test_connection
        return test_connection(body.base_url.strip().rstrip("/"), body.api_key.strip(), body.model.strip())

    @app.post("/api/pick-directory")
    def pick_directory(body: PickBody | None = None):
        """Windows 系统目录选择对话框（独立 STA 进程）；其他平台 501。"""
        import os
        from easycode import directory_picker
        try:
            return directory_picker.choose_directory((body or PickBody()).initial)
        except RuntimeError as error:
            raise HTTPException(501 if os.name != "nt" else 400, str(error))

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    return app
