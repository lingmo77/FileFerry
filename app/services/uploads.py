"""分片上传（断点续传）：任务、分片落盘、完成入库、后台摘要和过期清理。

流程：建任务（预占配额）→ 按顺序上传每一块（``Upload-Offset`` 必须等于已确认的字节数）→
最后一块写完自动入库。浏览器和服务端都不在上传过程中计算整体摘要：文件入库后由后台任务
读一遍算出 SHA-256 写回文件记录，用户不用等待。

多个 worker 可能同时收到同一个任务的请求：写分片、完成、取消、清理都先取这个任务的
OS 文件锁（非阻塞，进程退出自动释放），再以数据库里的 ``offset`` 为准。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from ..core.config import settings
from ..core.database import SessionLocal
from ..models import FileItem, UploadSession, User, utcnow
from . import files as files_service
from . import quota, storage
from .upload_slots import _lock

logger = logging.getLogger(__name__)

MB = 1024**2
PENDING = "pending"
#: 已结束的任务记录保留多久：最后一块的响应丢了，浏览器还能查到结果
KEEP_FINISHED = timedelta(days=7)


class UploadError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


def chunk_bytes() -> int:
    return max(1, min(settings.upload_chunk_mb, 64)) * MB


def deadline() -> datetime:
    return utcnow() + timedelta(hours=max(1, settings.upload_resume_hours))


def part_path(upload_id: str):
    if not re.fullmatch(r"[0-9a-f]{32}", upload_id or ""):
        raise UploadError(404, "上传任务不存在")
    return settings.uploads_dir / f"{upload_id}.part"


@contextmanager
def session_lock(upload_id: str):
    """同一个任务同时只处理一个请求；拿不到锁说明另一个请求正在写。"""
    part_path(upload_id)
    root = settings.uploads_dir / "locks"
    root.mkdir(parents=True, exist_ok=True)
    handle = _lock(root / f"{upload_id}.lock")
    if handle is None:
        raise UploadError(409, "这个文件的上一块还在处理，请稍后重试")
    try:
        yield
    finally:
        handle.close()


def payload(row: UploadSession) -> dict[str, object]:
    from ..core.templating import fmt_iso

    return {
        "id": row.id, "name": row.name, "size": row.size, "offset": row.offset, "state": row.state,
        "chunk_size": chunk_bytes(), "expires_hours": row.expires_hours, "is_public": row.is_public,
        "created_at": fmt_iso(row.created_at), "expires_at": fmt_iso(row.expires_at),
    }


async def get_owned(db: AsyncSession, upload_id: str, user_id: int) -> UploadSession:
    part_path(upload_id)
    row = await db.get(UploadSession, upload_id, populate_existing=True)
    if row is None or row.user_id != user_id:
        raise UploadError(404, "上传任务不存在")
    return row


def ensure_pending(row: UploadSession) -> None:
    if row.state != PENDING or row.expires_at <= utcnow():
        raise UploadError(410, "上传任务已结束或过期，请重新选择文件上传")


async def list_pending(db: AsyncSession, user_id: int) -> list[UploadSession]:
    rows = await db.execute(
        select(UploadSession)
        .where(UploadSession.user_id == user_id, UploadSession.state == PENDING,
               UploadSession.expires_at > utcnow())
        .order_by(UploadSession.created_at)
    )
    return list(rows.scalars())


# ------------------------------------------------------------------ 建任务


async def create(
    db: AsyncSession, user: User, *, name: str, size: int, client_key: str | None,
    expires_hours: int, is_public: bool, site_limit: int,
) -> tuple[UploadSession, bool]:
    """建任务并预占配额；同一个文件（client_key 相同）已有未完成的任务时直接返回它。"""
    name = storage.safe_filename(name)
    if client_key:
        existing = (await db.execute(
            select(UploadSession).where(
                UploadSession.user_id == user.id, UploadSession.state == PENDING,
                UploadSession.expires_at > utcnow(), UploadSession.client_key == client_key,
                UploadSession.size == size,
            ).limit(1)
        )).scalar_one_or_none()
        if existing is not None:
            return existing, True
    if size > site_limit:
        from ..core.templating import human_size

        raise UploadError(413, f"文件超过单文件上限 {human_size(site_limit)}")
    try:
        await files_service.resolve_expiry(db, expires_hours, allow_forever=user.can_save_forever)
    except files_service.ForeverNotAllowed:
        raise UploadError(400, "你还没有被授予永久保存的权限") from None

    # sync_usage 先取得写锁：预占和其他 worker 的上传、离线任务串行，配额不会被同时用超
    await quota.sync_usage(db, user.id)
    fresh = await db.get(User, user.id, populate_existing=True)
    if fresh is None or not fresh.is_active:
        raise UploadError(403, "账号已停用，无法上传")
    pending = (await db.execute(select(func.count(UploadSession.id)).where(
        UploadSession.user_id == user.id, UploadSession.state == PENDING))).scalar_one()
    if pending >= max(1, settings.upload_max_pending):
        raise UploadError(429, f"未完成的上传已有 {pending} 个，请先继续或放弃其中一些")
    try:
        await quota.ensure_can_upload(db, fresh, size)
    except quota.QuotaExceeded as exc:
        raise UploadError(403, exc.message) from exc
    remaining = (await db.execute(select(
        func.coalesce(func.sum(UploadSession.size - UploadSession.offset), 0)
    ).where(UploadSession.state == PENDING))).scalar_one()
    free = (await run_in_threadpool(shutil.disk_usage, settings.uploads_dir)).free
    if free < int(remaining) + size + max(0, settings.upload_disk_reserve_mb) * MB:
        raise UploadError(507, "服务器磁盘空间不足，暂时无法上传这么大的文件")

    row = UploadSession(
        id=uuid4().hex, user_id=user.id, name=name, size=size, client_key=client_key or None,
        offset=0, expires_hours=expires_hours, is_public=is_public,
        stored_path=storage.make_rel_path(), state=PENDING, expires_at=deadline(),
    )
    db.add(row)
    await db.commit()
    return row, False


# ------------------------------------------------------------------ 写分片


async def read_chunk(stream, limit: int) -> bytes:
    """读完这一块请求体；超过 limit 或长时间没有数据就报错。"""
    data = bytearray()
    iterator = stream.__aiter__()
    while True:
        try:
            piece = await asyncio.wait_for(anext(iterator), timeout=settings.upload_idle_timeout_seconds)
        except StopAsyncIteration:
            break
        except TimeoutError:
            raise UploadError(408, "分片接收超时，已传完的部分会保留") from None
        if len(data) + len(piece) > limit:
            raise UploadError(413, "分片超过允许的大小")
        data.extend(piece)
    return bytes(data)


def _write_part(path, offset: int, data: bytes) -> None:
    with open(path, "r+b" if path.exists() else "w+b") as handle:
        if handle.seek(0, os.SEEK_END) < offset:
            raise UploadError(409, "服务器上的临时文件不完整，请放弃这个上传后重新上传")
        # 截掉没被确认过的尾巴（上次写到一半断开留下的），再接着写
        handle.truncate(offset)
        handle.seek(offset)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


async def write_part(path, offset: int, data: bytes) -> None:
    # 请求被取消时也要等这次写盘真正结束再放锁，否则下一个请求会和它同时写
    task = asyncio.ensure_future(run_in_threadpool(_write_part, path, offset, data))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
    except OSError:
        raise UploadError(507, "服务器写入失败，已传完的部分会保留，请稍后重试") from None


# ------------------------------------------------------------------ 完成


async def finalize(db: AsyncSession, row: UploadSession, *, uploaded_ip: str | None) -> FileItem:
    """把传完的任务转成文件记录：配额从预占转为实际占用，和文件记录在同一个事务里提交。

    调用方持有任务锁。临时文件先移到正式位置再提交；提交失败就移回去，任务仍可再次完成。
    """
    source = part_path(row.id)
    dest = storage.resolve(row.stored_path)
    actual = source.stat().st_size if source.exists() else -1
    if row.offset != row.size or actual != row.size:
        raise UploadError(409, "文件还没有传完")
    upload_id, user_id, size = row.id, row.user_id, row.size
    try:
        await quota.consume(db, user_id, size, exclude_upload_id=upload_id)
        user = await db.get(User, user_id, populate_existing=True)
        expires_at = await files_service.resolve_expiry(
            db, row.expires_hours, allow_forever=bool(user and user.can_save_forever))
    except quota.QuotaExceeded as exc:
        await db.rollback()
        raise UploadError(403, exc.message) from exc
    except files_service.ForeverNotAllowed:
        await db.rollback()
        raise UploadError(400, "你已没有永久保存的权限，请放弃这个上传后重新选择保留时长") from None
    row = await get_owned(db, upload_id, user_id)
    ensure_pending(row)

    def _move() -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(source, dest)
        except OSError:
            shutil.move(source, dest)  # 数据目录跨了文件系统时退化为复制

    await run_in_threadpool(_move)
    try:
        item = FileItem(
            public_id=_public_id(), user_id=user_id, original_name=row.name, stored_path=row.stored_path,
            size=size, mime_type=storage.guess_mime(row.name), sha256=None, is_public=row.is_public,
            uploaded_ip=uploaded_ip, expires_at=expires_at,
        )
        db.add(item)
        await db.flush()
        row.state, row.file_id, row.updated_at = "completed", item.id, utcnow()
        await db.commit()
    except BaseException:
        await db.rollback()
        await run_in_threadpool(os.replace, dest, source)
        raise
    await db.refresh(item)
    schedule_hash(item.id, item.stored_path)
    return item


def _public_id() -> str:
    from ..core.security import new_token

    return new_token(8)


async def completed_file(db: AsyncSession, row: UploadSession) -> FileItem:
    item = await db.get(FileItem, row.file_id) if row.file_id else None
    if item is None or item.is_deleted:
        raise UploadError(410, "这个文件已经上传完成，但随后被删除了")
    return item


async def cancel(db: AsyncSession, row: UploadSession) -> None:
    """调用方持有任务锁。"""
    if row.state == "completed":
        raise UploadError(409, "文件已经上传完成，请在文件列表里删除")
    await run_in_threadpool(part_path(row.id).unlink, True)
    if row.state == PENDING:
        row.state, row.updated_at = "cancelled", utcnow()
        await db.commit()


# ------------------------------------------------------------------ 后台摘要

_hash_tasks: set[asyncio.Task] = set()


def _hash_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(4 * MB), b""):
            digest.update(block)
    return digest.hexdigest()


async def _hash_later(file_id: int, rel_path: str) -> None:
    try:
        digest = await run_in_threadpool(_hash_file, storage.resolve(rel_path))
    except (OSError, storage.StorageError):
        return  # 算完之前文件被删了
    try:
        async with SessionLocal() as db:
            await db.execute(update(FileItem).where(
                FileItem.id == file_id, FileItem.stored_path == rel_path, FileItem.sha256.is_(None)
            ).values(sha256=digest))
            await db.commit()
    except Exception:  # noqa: BLE001 - 摘要只是附加信息，失败不影响文件
        logger.exception("写回文件 %s 的 SHA-256 失败", file_id)


def schedule_hash(file_id: int, rel_path: str) -> None:
    task = asyncio.get_running_loop().create_task(_hash_later(file_id, rel_path))
    _hash_tasks.add(task)
    task.add_done_callback(_hash_tasks.discard)


async def wait_for_hashes() -> None:
    """测试和关停时用：等正在算的摘要写完。"""
    while _hash_tasks:
        await asyncio.gather(*list(_hash_tasks), return_exceptions=True)


# ------------------------------------------------------------------ 清理


async def purge_expired() -> int:
    """清理过期没动静的任务、早已结束的任务记录，以及没有任务对应的临时文件和锁。"""
    now = utcnow()
    removed = 0
    async with SessionLocal() as db:
        ids = list((await db.execute(select(UploadSession.id).where(
            UploadSession.state == PENDING, UploadSession.expires_at <= now))).scalars())
    for upload_id in ids:
        try:
            with session_lock(upload_id):
                async with SessionLocal() as db:
                    row = await db.get(UploadSession, upload_id)
                    if row is None or row.state != PENDING or row.expires_at > utcnow():
                        continue
                    await run_in_threadpool(part_path(upload_id).unlink, True)
                    row.state, row.updated_at = "expired", utcnow()
                    await db.commit()
                    removed += 1
        except UploadError:
            continue  # 正好有请求在写，下次再清
    async with SessionLocal() as db:
        await db.execute(delete(UploadSession).where(
            UploadSession.state != PENDING, UploadSession.updated_at < now - KEEP_FINISHED))
        await db.commit()
        live = set((await db.execute(
            select(UploadSession.id).where(UploadSession.state == PENDING))).scalars())
    # 用户被删除时任务记录随外键一起删掉，临时文件留在这里；只清一天以上没动过的
    cutoff = time.time() - 24 * 3600
    for path in [*settings.uploads_dir.glob("*.part"), *(settings.uploads_dir / "locks").glob("*.lock")]:
        if path.stem in live:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            continue
    return removed
