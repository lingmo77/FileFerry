"""分片上传接口（断点续传），只对登录用户开放。

- ``POST   /api/uploads``                建任务；同一个文件已有未完成的任务时返回它（``resumed``）
- ``GET    /api/uploads``                我的未完成上传
- ``GET    /api/uploads/{id}``           进度；已完成时带上文件
- ``PATCH  /api/uploads/{id}``           上传一块：请求体是原始字节，``Upload-Offset`` 是这块的起点；
                                         最后一块写完自动入库，响应里带上文件
- ``POST   /api/uploads/{id}/complete``  传完了但入库失败（比如配额刚好不够）时重试入库
- ``DELETE /api/uploads/{id}``           放弃，释放预占的配额
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.database import get_db
from ..core.deps import AuthContext, check_csrf, require_user
from ..core.security import client_ip, upload_limiter
from ..models import UploadSession, User
from ..services import settings_service
from ..services import uploads as svc
from ..services.activity import Action, log_activity
from ..services.files import FOREVER_LABEL
from ..services.upload_slots import UploadBusy, receive_slot
from .files import _serialize

router = APIRouter(prefix="/api/uploads", tags=["uploads"])


class UploadIn(BaseModel):
    name: str = Field(min_length=1, max_length=1024)
    size: int = Field(gt=0)
    #: 浏览器里文件的修改时间（毫秒），和文件名、大小一起用来认出「同一个文件」
    last_modified: int | None = Field(default=None, ge=0)
    expires_hours: int = Field(default=72, ge=0, le=24 * 3650)
    is_public: bool = True


def _fail(exc: svc.UploadError) -> HTTPException:
    return HTTPException(exc.status_code, exc.message)


async def _owned(db: AsyncSession, upload_id: str, auth: AuthContext) -> UploadSession:
    try:
        return await svc.get_owned(db, upload_id, auth.user.id)
    except svc.UploadError as exc:
        raise _fail(exc) from exc


async def _log_upload(request: Request, db: AsyncSession, user_id: int, row: UploadSession, item) -> None:
    # 处理过程中 rollback 过，auth.user 可能已过期，重新读一次
    user = await db.get(User, user_id, populate_existing=True)
    await log_activity(
        action=Action.UPLOAD, user=user, request=request, target_type="file", target_id=item.id,
        detail={"filename": item.original_name, "size": item.size, "resumable": True,
                "expires_hours": FOREVER_LABEL if item.expires_at is None else row.expires_hours,
                "is_public": item.is_public},
    )


@router.get("")
async def list_uploads(db: AsyncSession = Depends(get_db), auth: AuthContext = Depends(require_user)):
    return {"ok": True, "items": [svc.payload(row) for row in await svc.list_pending(db, auth.user.id)]}


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(check_csrf)])
async def create_upload(body: UploadIn, db: AsyncSession = Depends(get_db),
                        auth: AuthContext = Depends(require_user)):
    client_key = None
    if body.last_modified is not None:
        client_key = f"{body.size}|{body.last_modified}|{body.name}"[:320]
    cfg = await settings_service.template_settings(db)
    try:
        if client_key is None or not await _has_pending(db, auth.user.id, client_key):
            if not upload_limiter.check(str(auth.user.id)):
                raise svc.UploadError(429, "上传过于频繁，请稍后再试")
        row, resumed = await svc.create(
            db, auth.user, name=body.name, size=body.size, client_key=client_key,
            expires_hours=body.expires_hours, is_public=body.is_public,
            site_limit=int(cfg["max_upload_bytes"]),
        )
    except svc.UploadError as exc:
        await db.rollback()
        raise _fail(exc) from exc
    return JSONResponse({"ok": True, "upload": svc.payload(row), "resumed": resumed},
                        status_code=200 if resumed else 201)


async def _has_pending(db: AsyncSession, user_id: int, client_key: str) -> bool:
    return any(row.client_key == client_key for row in await svc.list_pending(db, user_id))


@router.get("/{upload_id}")
async def upload_status(upload_id: str, db: AsyncSession = Depends(get_db),
                        auth: AuthContext = Depends(require_user)):
    row = await _owned(db, upload_id, auth)
    result: dict[str, object] = {"ok": True, "upload": svc.payload(row)}
    if row.state == "completed":
        try:
            result["file"] = _serialize(await svc.completed_file(db, row))
        except svc.UploadError as exc:
            raise _fail(exc) from exc
    elif row.state != svc.PENDING or row.expires_at <= svc.utcnow():
        raise HTTPException(410, "上传任务已结束或过期，请重新选择文件上传")
    return result


@router.patch("/{upload_id}", dependencies=[Depends(check_csrf)])
async def append_chunk(upload_id: str, request: Request,
                       upload_offset: int = Header(ge=0),
                       db: AsyncSession = Depends(get_db), auth: AuthContext = Depends(require_user)):
    # 下面接收请求体前会 rollback，auth.user 随之过期；先把用户 id 取出来
    uid = auth.user.id
    try:
        with receive_slot(uid, 0), svc.session_lock(upload_id):
            row = await svc.get_owned(db, upload_id, uid)
            if row.state == "completed":
                # 最后一块其实已经写完入库，只是响应丢了
                return {"ok": True, "upload": svc.payload(row),
                        "file": _serialize(await svc.completed_file(db, row))}
            svc.ensure_pending(row)
            if upload_offset != row.offset:
                raise svc.UploadError(409, f"分片位置不对：服务器已收到 {row.offset} 字节，请从那里继续")
            if row.offset >= row.size:
                raise svc.UploadError(409, "文件已经传完，请重试完成上传")
            limit = min(svc.chunk_bytes(), row.size - row.offset)
            declared = request.headers.get("content-length")
            if declared is not None and (not declared.isdigit() or int(declared) > limit):
                raise svc.UploadError(413, "分片超过允许的大小")
            offset = row.offset
            # 接收请求体期间不占数据库连接
            await db.rollback()
            data = await svc.read_chunk(request.stream(), limit)
            if not data:
                raise svc.UploadError(400, "分片内容为空")
            await svc.write_part(svc.part_path(upload_id), offset, data)
            row = await svc.get_owned(db, upload_id, uid)
            svc.ensure_pending(row)
            row.offset = offset + len(data)
            row.updated_at = svc.utcnow()
            row.expires_at = svc.deadline()
            await db.commit()
            if row.offset < row.size:
                return {"ok": True, "upload": svc.payload(row)}
            item = await svc.finalize(db, row, uploaded_ip=client_ip(request))
            row = await svc.get_owned(db, upload_id, uid)
    except UploadBusy as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "3"}) from exc
    except svc.UploadError as exc:
        await db.rollback()
        raise _fail(exc) from exc
    await _log_upload(request, db, row.user_id, row, item)
    return {"ok": True, "upload": svc.payload(row), "file": _serialize(item)}


@router.post("/{upload_id}/complete", dependencies=[Depends(check_csrf)])
async def complete_upload(upload_id: str, request: Request, db: AsyncSession = Depends(get_db),
                          auth: AuthContext = Depends(require_user)):
    try:
        with svc.session_lock(upload_id):
            row = await svc.get_owned(db, upload_id, auth.user.id)
            if row.state == "completed":
                return {"ok": True, "upload": svc.payload(row),
                        "file": _serialize(await svc.completed_file(db, row))}
            svc.ensure_pending(row)
            item = await svc.finalize(db, row, uploaded_ip=client_ip(request))
            row = await svc.get_owned(db, upload_id, auth.user.id)
    except svc.UploadError as exc:
        await db.rollback()
        raise _fail(exc) from exc
    await _log_upload(request, db, row.user_id, row, item)
    return {"ok": True, "upload": svc.payload(row), "file": _serialize(item)}


@router.delete("/{upload_id}", dependencies=[Depends(check_csrf)])
async def cancel_upload(upload_id: str, db: AsyncSession = Depends(get_db),
                        auth: AuthContext = Depends(require_user)):
    try:
        with svc.session_lock(upload_id):
            row = await svc.get_owned(db, upload_id, auth.user.id)
            await svc.cancel(db, row)
    except svc.UploadError as exc:
        await db.rollback()
        raise _fail(exc) from exc
    return {"ok": True, "message": "已放弃这个上传"}
