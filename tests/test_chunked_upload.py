"""分片上传（断点续传）：建任务、按块上传、断点继续、配额预占、取消、过期清理。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import FileItem, UploadSession, User, utcnow
from app.services import uploads as svc

MB = 1024**2


@pytest.fixture(autouse=True)
def small_chunks(monkeypatch):
    # 测试里用 1 MB 一块，几 MB 的文件就能覆盖多块的情况
    monkeypatch.setattr(settings, "upload_chunk_mb", 1)


def blob(size: int, seed: int = 7) -> bytes:
    block = hashlib.sha256(str(seed).encode()).digest()
    return (block * (size // len(block) + 1))[:size]


async def create(api, data: bytes, *, name: str = "big.bin", last_modified: int | None = 1700000000000,
                 expires_hours: int = 24, is_public: bool = True):
    return await api.post("/api/uploads", json={
        "name": name, "size": len(data), "last_modified": last_modified,
        "expires_hours": expires_hours, "is_public": is_public,
    })


async def put(api, upload_id: str, offset: int, chunk: bytes):
    return await api.client.patch(
        f"/api/uploads/{upload_id}", content=chunk,
        headers={**api.headers(), "Upload-Offset": str(offset), "Content-Type": "application/octet-stream"},
    )


async def send_all(api, upload_id: str, data: bytes, offset: int = 0):
    response = None
    while offset < len(data):
        response = await put(api, upload_id, offset, data[offset:offset + MB])
        assert response.status_code == 200, response.text
        offset = response.json()["upload"]["offset"]
    return response


async def test_chunked_upload_creates_file_and_hashes_in_background(api, user):
    data = blob(2 * MB + 12345)
    response = await create(api, data)
    assert response.status_code == 201, response.text
    upload = response.json()["upload"]
    assert upload["offset"] == 0 and upload["chunk_size"] == MB and upload["state"] == "pending"

    final = await send_all(api, upload["id"], data)
    body = final.json()
    assert body["upload"]["state"] == "completed"
    assert body["file"]["size"] == len(data) and body["file"]["name"] == "big.bin"

    download = await api.get(body["file"]["download_url"])
    assert download.status_code == 200 and download.content == data

    # 摘要在后台算，不让用户等；算完写回文件记录
    await svc.wait_for_hashes()
    async with SessionLocal() as db:
        item = await db.get(FileItem, body["file"]["id"])
        assert item.sha256 == hashlib.sha256(data).hexdigest()
        owner = await db.get(User, user["id"])
        assert owner.used_files == 1 and owner.used_bytes == len(data)
    assert not svc.part_path(upload["id"]).exists()


async def test_reselecting_same_file_resumes_from_offset(api, user):
    data = blob(3 * MB, seed=1)
    first = (await create(api, data)).json()["upload"]
    assert (await put(api, first["id"], 0, data[:MB])).status_code == 200

    # 刷新页面后重新选择同一个文件：返回原来的任务和进度
    again = await create(api, data)
    assert again.status_code == 200
    assert again.json()["resumed"] is True
    assert again.json()["upload"]["id"] == first["id"] and again.json()["upload"]["offset"] == MB

    # 「我的文件」页列出没传完的上传
    page = await api.get("/dashboard")
    assert "未完成的上传" in page.text and f'data-upload-id="{first["id"]}"' in page.text

    final = await send_all(api, first["id"], data, offset=MB)
    assert (await api.get(final.json()["file"]["download_url"])).content == data
    page = await api.get("/dashboard")
    assert f'data-upload-id="{first["id"]}"' not in page.text


async def test_different_file_with_same_name_gets_new_task(api, user):
    data = blob(2 * MB, seed=2)
    first = (await create(api, data, last_modified=1)).json()["upload"]
    second = await create(api, data, last_modified=2)
    assert second.status_code == 201 and second.json()["upload"]["id"] != first["id"]


async def test_wrong_offset_and_oversized_chunk_are_rejected(api, user):
    data = blob(2 * MB + 10, seed=3)
    upload = (await create(api, data)).json()["upload"]
    response = await put(api, upload["id"], MB, data[MB:2 * MB])
    assert response.status_code == 409 and "0 字节" in response.json()["error"]
    response = await put(api, upload["id"], 0, data[:MB + 1])
    assert response.status_code == 413
    status = await api.get(f"/api/uploads/{upload['id']}")
    assert status.json()["upload"]["offset"] == 0


async def test_unacknowledged_tail_is_overwritten(api, user):
    """上次写到一半断开，临时文件里多出没确认的字节：下一块从确认的位置覆盖写。"""
    data = blob(2 * MB + 7, seed=4)
    upload = (await create(api, data)).json()["upload"]
    assert (await put(api, upload["id"], 0, data[:MB])).status_code == 200
    with open(svc.part_path(upload["id"]), "ab") as handle:
        handle.write(b"garbage" * 1000)
    final = await send_all(api, upload["id"], data, offset=MB)
    assert (await api.get(final.json()["file"]["download_url"])).content == data


async def test_lost_response_of_last_chunk_is_idempotent(api, user):
    data = blob(MB + 100, seed=5)
    upload = (await create(api, data)).json()["upload"]
    await send_all(api, upload["id"], data)
    # 最后一块的响应丢了，浏览器重发同一块：直接拿到已经入库的文件，不会多出一份
    again = await put(api, upload["id"], MB, data[MB:])
    assert again.status_code == 200 and again.json()["file"]["size"] == len(data)
    status = await api.get(f"/api/uploads/{upload['id']}")
    assert status.json()["file"]["id"] == again.json()["file"]["id"]
    async with SessionLocal() as db:
        count = len((await db.execute(select(FileItem).where(FileItem.user_id == user["id"]))).scalars().all())
    assert count == 1


async def test_pending_upload_reserves_quota_until_cancelled(api, user):
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.id == user["id"]).values(quota_max_bytes=4 * MB))
        await db.commit()
    data = blob(3 * MB, seed=6)
    upload = (await create(api, data)).json()["upload"]

    # 剩余 1 MB：另一个 2 MB 的任务和普通上传都放不下
    assert (await create(api, blob(2 * MB, seed=8), name="other.bin")).status_code == 403
    # 普通上传按剩余空间截断，超出时报 413
    assert (await api.upload("small.bin", b"x" * (2 * MB))).status_code in (403, 413)
    quota = (await api.get("/api/me/quota")).json()
    assert quota["remaining_bytes"] == MB

    response = await api.delete(f"/api/uploads/{upload['id']}")
    assert response.status_code == 200
    assert (await api.get(f"/api/uploads/{upload['id']}")).status_code == 410
    assert (await create(api, blob(2 * MB, seed=8), name="other.bin")).status_code == 201


async def test_file_count_quota_counts_pending_uploads(api, user):
    async with SessionLocal() as db:
        await db.execute(update(User).where(User.id == user["id"]).values(quota_max_files=1))
        await db.commit()
    assert (await create(api, blob(2 * MB, seed=9))).status_code == 201
    assert (await api.upload("one-more.bin", b"x" * 10)).status_code == 403


async def test_site_limit_applies_to_chunked_uploads(api, admin, user):
    original = (await admin.get("/admin/api/settings")).json()["settings"]["quota.max_upload_mb"]
    try:
        await admin.post("/admin/api/settings", json={"quota.max_upload_mb": 1})
        response = await create(api, blob(2 * MB, seed=10))
        assert response.status_code == 413 and "单文件上限" in response.json()["error"]
    finally:
        await admin.post("/admin/api/settings", json={"quota.max_upload_mb": original})


async def test_default_single_file_limit_is_one_terabyte():
    from app.services.settings_service import DEFAULTS

    assert DEFAULTS["quota.max_upload_mb"] == 1024 * 1024


async def test_other_users_cannot_touch_the_task(api, user, new_client):
    from tests.conftest import create_verified_user

    data = blob(2 * MB, seed=11)
    upload = (await create(api, data)).json()["upload"]
    other = await new_client()
    await create_verified_user(other, "other_")
    assert (await other.get(f"/api/uploads/{upload['id']}")).status_code == 404
    assert (await put(other, upload["id"], 0, data[:MB])).status_code == 404
    assert (await other.delete(f"/api/uploads/{upload['id']}")).status_code == 404
    assert (await other.get("/api/uploads")).json()["items"] == []


async def test_concurrent_request_for_same_task_is_refused(api, user):
    data = blob(2 * MB, seed=12)
    upload = (await create(api, data)).json()["upload"]
    with svc.session_lock(upload["id"]):
        response = await put(api, upload["id"], 0, data[:MB])
    assert response.status_code == 409
    assert (await put(api, upload["id"], 0, data[:MB])).status_code == 200


async def test_expired_tasks_are_purged_and_release_quota(api, user):
    data = blob(2 * MB, seed=13)
    upload = (await create(api, data)).json()["upload"]
    assert (await put(api, upload["id"], 0, data[:MB])).status_code == 200
    async with SessionLocal() as db:
        await db.execute(update(UploadSession).where(UploadSession.id == upload["id"])
                         .values(expires_at=utcnow() - timedelta(minutes=1)))
        await db.commit()
    assert await svc.purge_expired() >= 1
    assert not svc.part_path(upload["id"]).exists()
    async with SessionLocal() as db:
        assert (await db.get(UploadSession, upload["id"])).state == "expired"
    assert (await api.get(f"/api/uploads/{upload['id']}")).status_code == 410
    assert (await api.get("/api/me/quota")).json()["reserved_bytes"] == 0


async def test_forever_requires_permission(api, user):
    response = await create(api, blob(2 * MB, seed=14), expires_hours=0)
    assert response.status_code == 400


async def test_chunked_upload_is_logged(api, admin, user):
    data = blob(MB + 1, seed=15)
    upload = (await create(api, data, name="logged.bin")).json()["upload"]
    await send_all(api, upload["id"], data)
    logs = (await admin.get("/admin/api/logs", params={"action": "upload", "user_id": user["id"]})).json()
    details = [json.loads(d) if isinstance(d, str) else d for d in (item["detail"] for item in logs["items"])]
    entry = next(d for d in details if d and d.get("filename") == "logged.bin")
    assert entry["resumable"] is True and entry["size"] == len(data)


async def test_dashboard_ships_chunk_settings(api, user):
    page = await api.get("/dashboard")
    assert 'data-chunk-endpoint="/api/uploads"' in page.text
    assert f'data-chunk-bytes="{MB}"' in page.text
    assert 'id="pending-uploads" hidden' in page.text


def test_anonymous_page_has_no_chunked_upload():
    # 匿名上传上限本来就小，仍然一次请求传完
    template = Path(__file__).resolve().parents[1] / "app" / "templates" / "upload.html"
    assert "data-chunk-endpoint" not in template.read_text(encoding="utf-8")
