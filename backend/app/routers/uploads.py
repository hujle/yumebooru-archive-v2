from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.auth import client_ip, rate_limit_hit, validate_csrf
from app.config import settings
from app.services.chunked_uploads import (
    CHUNK_SIZE_BYTES,
    complete_upload,
    create_upload,
    delete_upload,
    store_chunk,
)


router = APIRouter(prefix="/api/uploads", tags=["uploads"])


class UploadStartRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)


@router.post("")
def start_upload(
    request: Request,
    payload: UploadStartRequest,
    _csrf: None = Depends(validate_csrf),
):
    # Anonymous endpoint: limit how many upload sessions one IP can start.
    if not rate_limit_hit(
        f"upload-start:{client_ip(request)}",
        settings.upload_start_rate_limit,
        settings.upload_start_rate_window_seconds,
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many upload sessions started. Please try again later.",
        )
    upload_id, token, chunk_count = create_upload(payload.filename, payload.size)
    return {
        "upload_id": upload_id,
        "token": token,
        "chunk_size": CHUNK_SIZE_BYTES,
        "chunk_count": chunk_count,
    }


@router.put("/{upload_id}/chunks/{chunk_index}", status_code=status.HTTP_204_NO_CONTENT)
async def upload_chunk(
    upload_id: str,
    chunk_index: int,
    request: Request,
    token: str = Header(alias="X-Upload-Token"),
    _csrf: None = Depends(validate_csrf),
):
    await store_chunk(upload_id, token, chunk_index, request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{upload_id}/complete", status_code=status.HTTP_204_NO_CONTENT)
def finish_upload(
    upload_id: str,
    token: str = Header(alias="X-Upload-Token"),
    _csrf: None = Depends(validate_csrf),
):
    complete_upload(upload_id, token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{upload_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_upload(
    upload_id: str,
    token: str = Header(alias="X-Upload-Token"),
    _csrf: None = Depends(validate_csrf),
):
    delete_upload(upload_id, token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
