from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiofiles
from fastapi import HTTPException, Request, status

from app.config import settings


logger = logging.getLogger(__name__)

CHUNK_SIZE_BYTES = 8 * 1024 * 1024
UPLOAD_TTL_SECONDS = 24 * 60 * 60
_UPLOAD_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class ChunkedUpload:
    upload_id: str
    filename: str
    size: int
    path: Path


def _uploads_root() -> Path:
    return settings.uploads_tmp_dir / ".chunked"


def _session_directory(upload_id: str) -> Path:
    if not _UPLOAD_ID_PATTERN.fullmatch(upload_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Upload session not found"
        )
    return _uploads_root() / upload_id


def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    temporary_path = directory / "manifest.tmp"
    with temporary_path.open("w", encoding="utf-8") as manifest_file:
        json.dump(manifest, manifest_file)
    os.replace(temporary_path, directory / "manifest.json")


def _read_session(upload_id: str, token: str) -> tuple[Path, dict[str, Any]]:
    directory = _session_directory(upload_id)
    try:
        with (directory / "manifest.json").open(encoding="utf-8") as manifest_file:
            manifest = json.load(manifest_file)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Upload session not found"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to read upload session",
        ) from exc

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(token_hash, manifest.get("token_hash", "")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid upload token"
        )
    return directory, manifest


def _remove_expired_sessions() -> None:
    root = _uploads_root()
    root.mkdir(parents=True, exist_ok=True)
    expiration_time = time.time() - UPLOAD_TTL_SECONDS
    for directory in root.iterdir():
        if (
            not directory.is_symlink()
            and directory.is_dir()
            and _UPLOAD_ID_PATTERN.fullmatch(directory.name)
            and directory.stat().st_mtime < expiration_time
        ):
            shutil.rmtree(directory)


def _total_pending_upload_bytes() -> int:
    """Sum sizes of all in-progress (non-completed) upload sessions."""
    root = _uploads_root()
    if not root.is_dir():
        return 0
    total = 0
    for directory in root.iterdir():
        if (
            not directory.is_symlink()
            and directory.is_dir()
            and _UPLOAD_ID_PATTERN.fullmatch(directory.name)
        ):
            try:
                with (directory / "manifest.json").open(encoding="utf-8") as manifest_file:
                    manifest = json.load(manifest_file)
                if not manifest.get("complete"):
                    total += int(manifest.get("size", 0))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
    return total


def create_upload(filename: str, size: int) -> tuple[str, str, int]:
    if size <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Upload must not be empty"
        )
    if size > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Upload exceeds the configured maximum size",
        )

    safe_filename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not safe_filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="A filename is required"
        )

    _remove_expired_sessions()
    if settings.uploads_global_quota_bytes > 0:
        pending = _total_pending_upload_bytes()
        if pending + size > settings.uploads_global_quota_bytes:
            raise HTTPException(
                status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
                detail="Upload quota exceeded. Wait for other uploads to complete.",
            )

    upload_id = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    directory = _session_directory(upload_id)
    directory.mkdir(mode=0o700)
    _write_manifest(
        directory,
        {
            "filename": safe_filename,
            "size": size,
            "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "complete": False,
        },
    )
    chunk_count = math.ceil(size / CHUNK_SIZE_BYTES)
    return upload_id, token, chunk_count


def _expected_chunk_size(size: int, chunk_index: int) -> int:
    chunk_count = math.ceil(size / CHUNK_SIZE_BYTES)
    if chunk_index < 0 or chunk_index >= chunk_count:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Upload chunk not found"
        )
    return min(CHUNK_SIZE_BYTES, size - chunk_index * CHUNK_SIZE_BYTES)


async def store_chunk(
    upload_id: str,
    token: str,
    chunk_index: int,
    request: Request,
) -> None:
    directory, manifest = _read_session(upload_id, token)
    if manifest.get("complete"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Upload is already complete"
        )

    expected_size = _expected_chunk_size(manifest["size"], chunk_index)
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length",
            ) from exc
        if declared_size != expected_size:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chunk size does not match the expected size",
            )

    chunk_path = directory / f"chunk-{chunk_index:08d}"
    if chunk_path.exists():
        if chunk_path.stat().st_size == expected_size:
            return
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A chunk with unexpected size already exists",
        )

    temporary_path = directory / f"chunk-{chunk_index:08d}.{secrets.token_hex(8)}.tmp"
    received_size = 0
    try:
        async with aiofiles.open(temporary_path, "wb") as output:
            async for data in request.stream():
                received_size += len(data)
                if received_size > expected_size:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="Chunk exceeds the expected size",
                    )
                await output.write(data)
        if received_size != expected_size:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chunk is incomplete",
            )
        os.replace(temporary_path, chunk_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def complete_upload(upload_id: str, token: str) -> ChunkedUpload:
    directory, manifest = _read_session(upload_id, token)
    payload_path = directory / "payload"
    size = manifest["size"]
    chunk_count = math.ceil(size / CHUNK_SIZE_BYTES)

    if manifest.get("complete"):
        if payload_path.is_file() and payload_path.stat().st_size == size:
            return ChunkedUpload(upload_id, manifest["filename"], size, payload_path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Completed upload data is missing or damaged",
        )

    temporary_path = directory / "payload.tmp"
    assembled_size = 0
    try:
        with temporary_path.open("wb") as output:
            for chunk_index in range(chunk_count):
                chunk_path = directory / f"chunk-{chunk_index:08d}"
                expected_size = _expected_chunk_size(size, chunk_index)
                if not chunk_path.is_file() or chunk_path.stat().st_size != expected_size:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Upload is missing one or more chunks",
                    )
                with chunk_path.open("rb") as chunk_file:
                    while data := chunk_file.read(1024 * 1024):
                        output.write(data)
                        assembled_size += len(data)
        if assembled_size != size:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Assembled upload size does not match",
            )
        os.replace(temporary_path, payload_path)
        manifest["complete"] = True
        _write_manifest(directory, manifest)
    finally:
        temporary_path.unlink(missing_ok=True)

    for chunk_index in range(chunk_count):
        (directory / f"chunk-{chunk_index:08d}").unlink(missing_ok=True)

    return ChunkedUpload(upload_id, manifest["filename"], size, payload_path)


def get_completed_upload(upload_id: str | None, token: str | None) -> ChunkedUpload | None:
    if upload_id is None and token is None:
        return None
    if not upload_id or not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Both chunked upload ID and token are required",
        )

    directory, manifest = _read_session(upload_id, token)
    payload_path = directory / "payload"
    if not manifest.get("complete"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Upload is not complete"
        )
    if not payload_path.is_file() or payload_path.stat().st_size != manifest["size"]:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Completed upload data is missing or damaged",
        )
    return ChunkedUpload(upload_id, manifest["filename"], manifest["size"], payload_path)


def delete_upload(upload_id: str, token: str) -> None:
    directory, _ = _read_session(upload_id, token)
    shutil.rmtree(directory)


def discard_upload(upload_id: str) -> None:
    directory = _session_directory(upload_id)
    if directory.exists():
        try:
            shutil.rmtree(directory)
        except OSError:
            logger.exception("Could not remove completed chunked upload session %s", upload_id)
