from __future__ import annotations

import enum
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

from app.config import settings


class Base(DeclarativeBase):
    pass


# Permission flags (bitmask)
PERM_ADD_ENTRIES = 1 << 0
PERM_EDIT_ENTRIES = 1 << 1
PERM_DELETE_ENTRIES = 1 << 2
PERM_REVIEW_CONTRIBUTIONS = 1 << 3
PERM_UPLOAD_FILES = 1 << 4
PERM_REGENERATE_TORRENT = 1 << 5
PERM_MANAGE_USERS = 1 << 6
PERM_ACCESS_ARCHIVE_DATA = 1 << 7

ALL_PERMISSIONS = (
    PERM_ADD_ENTRIES
    | PERM_EDIT_ENTRIES
    | PERM_DELETE_ENTRIES
    | PERM_REVIEW_CONTRIBUTIONS
    | PERM_UPLOAD_FILES
    | PERM_REGENERATE_TORRENT
    | PERM_MANAGE_USERS
    | PERM_ACCESS_ARCHIVE_DATA
)

PERMISSION_NAMES = {
    PERM_ADD_ENTRIES: "can_add_entries",
    PERM_EDIT_ENTRIES: "can_edit_entries",
    PERM_DELETE_ENTRIES: "can_delete_entries",
    PERM_REVIEW_CONTRIBUTIONS: "can_review_contributions",
    PERM_UPLOAD_FILES: "can_upload_files",
    PERM_REGENERATE_TORRENT: "can_regenerate_torrent",
    PERM_MANAGE_USERS: "can_manage_users",
    PERM_ACCESS_ARCHIVE_DATA: "can_access_archive_data",
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


class FangameStatus(str, enum.Enum):
    ARCHIVED = "ARCHIVED"
    MISSING = "MISSING"
    MIXED = "MIXED"


class VersionStatus(str, enum.Enum):
    ARCHIVED = "ARCHIVED"
    MISSING = "MISSING"


class SubmissionKind(str, enum.Enum):
    NEW_GAME = "NEW_GAME"
    NEW_VERSION = "NEW_VERSION"
    TRANSLATION = "TRANSLATION"
    METADATA = "METADATA"


class SubmissionStatus(str, enum.Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ChangelogAction(str, enum.Enum):
    ADDED = "ADDED"
    UPDATED = "UPDATED"
    REMOVED = "REMOVED"
    FULFILLED = "FULFILLED"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    permissions: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, onupdate=now_utc
    )
    reset_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reset_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    # Marks the account created by the initial seed so it is never reset afterwards.
    is_seed_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    @property
    def is_superadmin(self) -> bool:
        return (self.permissions & ALL_PERMISSIONS) == ALL_PERMISSIONS

    def has_permission(self, flag: int) -> bool:
        return self.is_superadmin or bool(self.permissions & flag)

    def has_permission_name(self, name: str) -> bool:
        from app.permissions import permission_from_name

        return self.has_permission(permission_from_name(name))

    def permission_list(self) -> list[str]:
        return [
            name
            for flag, name in PERMISSION_NAMES.items()
            if self.has_permission(flag)
        ]


class Fangame(Base):
    __tablename__ = "fangames"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255), index=True)
    engine: Mapped[str | None] = mapped_column(String(120), nullable=True)
    alt_titles: Mapped[str | None] = mapped_column(Text, nullable=True)
    author: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[FangameStatus] = mapped_column(
        Enum(FangameStatus), default=FangameStatus.MISSING
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, onupdate=now_utc
    )

    versions: Mapped[list["FangameVersion"]] = relationship(
        back_populates="fangame",
        cascade="all, delete-orphan",
        order_by="(FangameVersion.display_order, FangameVersion.id)",
    )

    @property
    def alt_titles_list(self) -> list[str]:
        if not self.alt_titles:
            return []
        return [t.strip() for t in self.alt_titles.split(",") if t.strip()]

    @property
    def original_title(self) -> str | None:
        """Back-compat alias: returns the first alternative title, if any."""
        return self.alt_titles_list[0] if self.alt_titles_list else None


class GameEngine(Base):
    __tablename__ = "game_engines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)


class FangameVersion(Base):
    __tablename__ = "fangame_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fangame_id: Mapped[int] = mapped_column(
        ForeignKey("fangames.id", ondelete="CASCADE"), index=True
    )
    engine: Mapped[str | None] = mapped_column(String(120), nullable=True)
    version: Mapped[str] = mapped_column(String(120), default="")
    language: Mapped[str] = mapped_column(String(120), default="")
    is_translation: Mapped[bool] = mapped_column(Boolean, default=False)
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    md5: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    download_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    release_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[VersionStatus] = mapped_column(
        Enum(VersionStatus), default=VersionStatus.MISSING
    )
    use_for_online_play: Mapped[bool] = mapped_column(Boolean, default=False)
    display_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc, onupdate=now_utc
    )

    fangame: Mapped["Fangame"] = relationship(back_populates="versions")


class OnlinePlayBuild(Base):
    __tablename__ = "online_play_builds"
    __table_args__ = (
        UniqueConstraint("fangame_id", name="uq_online_play_build_game"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    folder_name: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    fangame_id: Mapped[int | None] = mapped_column(
        ForeignKey("fangames.id", ondelete="SET NULL"), nullable=True, index=True
    )
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey("fangame_versions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        unique=True,
    )
    version_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    language: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)


class Submission(Base):
    __tablename__ = "submissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[SubmissionKind] = mapped_column(Enum(SubmissionKind))
    title: Mapped[str] = mapped_column(String(255))
    engine: Mapped[str | None] = mapped_column(String(120), nullable=True)
    version: Mapped[str | None] = mapped_column(String(120), nullable=True)
    language: Mapped[str | None] = mapped_column(String(120), nullable=True)
    author: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    external_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    contributor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contributor_contact: Mapped[str | None] = mapped_column(String(255), nullable=True)
    anonymous: Mapped[bool] = mapped_column(Boolean, default=False)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[SubmissionStatus] = mapped_column(
        Enum(SubmissionStatus), default=SubmissionStatus.PENDING
    )
    admin_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)


class ChangelogEntry(Base):
    __tablename__ = "changelog"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action: Mapped[ChangelogAction] = mapped_column(Enum(ChangelogAction))
    fangame_id: Mapped[int | None] = mapped_column(
        ForeignKey("fangames.id", ondelete="SET NULL"), nullable=True
    )
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey("fangame_versions.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(255))
    version_str: Mapped[str | None] = mapped_column(String(120), nullable=True)
    summary: Mapped[str] = mapped_column(Text)
    staff_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    staff_username: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)


class ArchiveMetric(Base):
    __tablename__ = "archive_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    total_size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    total_games: Mapped[int] = mapped_column(Integer, default=0)
    total_versions: Mapped[int] = mapped_column(Integer, default=0)
    last_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)


# SQLAlchemy setup
_db_url = settings.resolved_database_url
if _db_url.startswith("sqlite:///"):
    _db_file = _db_url.replace("sqlite:///", "")
    Path(_db_file).parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(
    _db_url,
    connect_args={"check_same_thread": False} if _db_url.startswith("sqlite") else {},
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
