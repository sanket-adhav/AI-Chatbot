"""Validation, storage locations and public serving of user-uploaded files."""
import re
from pathlib import Path

from fastapi import HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

UPLOAD_DIR = Path(__file__).parent.parent.parent / "data" / "uploads"
DOCUMENT_DIR = UPLOAD_DIR / "documents"
DOCUMENT_DIR.mkdir(exist_ok=True, parents=True)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}

# A single path segment with an image extension: excludes documents/ and any non-image file.
_PUBLIC_IMAGE_NAME = re.compile(r"[\w-]+\.(?:jpe?g|png|webp|gif)", re.IGNORECASE)


def detect_image_type(content: bytes) -> str | None:
    """Return the image MIME type from the file signature, or None if it isn't a supported image."""
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


async def read_image_upload(file: UploadFile) -> tuple[bytes, str]:
    """Read and validate an image upload. The client's filename and content type are not trusted."""
    content = await file.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Image too large. Max 5 MB.")
    mime_type = detect_image_type(content)
    if mime_type is None:
        raise HTTPException(status_code=415, detail="Unsupported file type. Allowed: JPEG, PNG, WebP, GIF.")
    return content, mime_type


class PublicImageFiles(StaticFiles):
    """Serves images only. Uploaded documents share the parent directory and must stay private."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        if not _PUBLIC_IMAGE_NAME.fullmatch(path):
            raise HTTPException(status_code=404)
        response = await super().get_response(path, scope)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
