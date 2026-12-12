from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from pydantic import ValidationError as PydanticValidationError


def _validate_http_url(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    lowered = value.casefold()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        raise ValueError("URL must use http:// or https://")
    return value

from app.models import PERMISSION_NAMES


class UserBase(BaseModel):
    username: str = Field(..., min_length=2, max_length=120)
    email: EmailStr
    is_active: bool = True


class UserCreate(UserBase):
    password: str = Field(..., min_length=8)
    permissions: list[str] = Field(default_factory=list)

    @field_validator("permissions", mode="before")
    @classmethod
    def validate_permissions(cls, v):
        allowed = set(PERMISSION_NAMES.values())
        if isinstance(v, str):
            v = [x.strip() for x in v.split(",") if x.strip()]
        return [p for p in v if p in allowed]


class UserUpdate(BaseModel):
    username: str | None = None
    email: EmailStr | None = None
    password: str | None = Field(None, min_length=8)
    is_active: bool | None = None
    permissions: list[str] | None = None


class UserOut(UserBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    permissions: list[str]
    created_at: datetime


class FangameBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    engine: str | None = Field(None, max_length=120)
    alt_titles: str | None = None
    author: str | None = None
    description: str | None = None
    release_year: int | None = Field(None, ge=1990, le=2100)
    status: Literal["ARCHIVED", "MISSING", "MIXED"] = "MISSING"

    @property
    def alt_titles_list(self) -> list[str]:
        if not self.alt_titles:
            return []
        return [t.strip() for t in self.alt_titles.split(",") if t.strip()]


class FangameCreate(FangameBase):
    pass


class FangameUpdate(BaseModel):
    title: str | None = None
    engine: str | None = Field(None, max_length=120)
    alt_titles: str | None = None
    author: str | None = None
    description: str | None = None
    release_year: int | None = Field(None, ge=1990, le=2100)
    status: Literal["ARCHIVED", "MISSING", "MIXED"] | None = None


class FangameVersionBase(BaseModel):
    engine: str | None = Field(None, max_length=120)
    version: str = Field(default="", max_length=120)
    language: str = Field(default="", max_length=120)
    is_translation: bool = False
    use_for_online_play: bool = False
    download_url: str | None = None
    release_year: int | None = Field(None, ge=1990, le=2100)
    status: Literal["ARCHIVED", "MISSING"] = "MISSING"

    @field_validator("download_url", mode="before")
    @classmethod
    def _validate_download_url(cls, v):
        return _validate_http_url(v)


class FangameVersionCreate(FangameVersionBase):
    pass


class FangameVersionUpdate(BaseModel):
    engine: str | None = Field(None, max_length=120)
    version: str | None = None
    language: str | None = None
    is_translation: bool | None = None
    use_for_online_play: bool | None = None
    download_url: str | None = None
    release_year: int | None = Field(None, ge=1990, le=2100)
    status: Literal["ARCHIVED", "MISSING"] | None = None


class FangameVersionFileInfo(BaseModel):
    file_path: str | None = None
    file_size: int | None = None
    md5: str | None = None
    sha256: str | None = None


class FangameVersionOut(FangameVersionBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    fangame_id: int
    file_path: str | None = None
    file_size: int | None = None
    md5: str | None = None
    sha256: str | None = None
    created_at: datetime
    updated_at: datetime
    is_translation: bool


class FangameOut(FangameBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    alt_titles: str | None = None
    created_at: datetime
    updated_at: datetime
    versions: list[FangameVersionOut]


class SubmissionBase(BaseModel):
    kind: Literal["NEW_GAME", "NEW_VERSION", "TRANSLATION", "METADATA"]
    title: str = Field(..., min_length=1, max_length=255)
    engine: str | None = Field(None, max_length=120)
    version: str | None = None
    language: str | None = None
    author: str | None = None
    description: str | None = None
    source_url: str | None = None
    external_url: str | None = None
    contributor_name: str | None = Field(None, max_length=255)
    contributor_contact: str | None = Field(None, max_length=255)
    anonymous: bool = False

    @field_validator("source_url", "external_url", mode="before")
    @classmethod
    def _validate_urls(cls, v):
        return _validate_http_url(v)


class SubmissionCreate(SubmissionBase):
    pass


class SubmissionReview(BaseModel):
    action: Literal["APPROVE", "REJECT"]
    admin_notes: str | None = None
    fangame_id: int | None = None  # Existing game to merge into, when applicable
    engine: str | None = Field(None, max_length=120)
    language: str | None = None
    version: str | None = None
    release_year: int | None = None


class SubmissionOut(SubmissionBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    file_path: str | None = None
    ip_address: str | None = None
    user_id: int | None = None
    status: Literal["PENDING", "APPROVED", "REJECTED"]
    admin_notes: str | None = None
    reviewed_by_id: int | None = None
    reviewed_at: datetime | None = None
    created_at: datetime


class ChangelogEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    action: Literal["ADDED", "UPDATED", "REMOVED", "FULFILLED"]
    fangame_id: int | None
    version_id: int | None
    title: str
    version_str: str | None
    summary: str
    staff_username: str | None
    created_at: datetime


class ArchiveMetricsOut(BaseModel):
    total_size_bytes: int
    total_size_gb: float
    total_games: int
    total_versions: int
    last_updated_at: datetime | None
    master_torrent_url: str | None
    master_magnet_uri: str | None


class Message(BaseModel):
    detail: str
