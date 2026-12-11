"""分片上传任务（断点续传）。未完成的任务预占配额，直到完成、取消或过期清理。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, utcnow


class UploadSession(Base):
    __tablename__ = "upload_sessions"

    #: 32 位十六进制随机串，也是临时文件名
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger)
    #: 浏览器给的「文件名|大小|修改时间」，重新选择同一个文件时据此找回任务
    client_key: Mapped[str | None] = mapped_column(String(320), nullable=True)
    #: 已确认写入磁盘的字节数，下一块必须从这里开始
    offset: Mapped[int] = mapped_column(BigInteger, default=0)
    expires_hours: Mapped[int] = mapped_column(Integer)
    is_public: Mapped[bool] = mapped_column(Boolean)
    #: 完成后文件在 storage_dir 下的相对路径（创建任务时就定好）
    stored_path: Mapped[str] = mapped_column(String(255))
    #: pending / completed / cancelled / expired
    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("files.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    #: 一直没有新分片就在这个时间后清理；每收到一块顺延
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
