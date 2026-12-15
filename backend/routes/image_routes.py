"""
RESOLVIT - Image BLOB Storage Routes
Stores images in PostgreSQL as BYTEA for persistent storage on Render.

POST /api/images/upload     - Upload image → store as BLOB in DB → return URL
GET  /api/images/{image_id} - Serve image from DB BLOB
"""
import uuid
from fastapi import APIRouter, HTTPException, UploadFile, File, Request, Depends
from fastapi.responses import Response
from database import get_db
from auth import get_current_user
from core.security import limiter
import os

router = APIRouter()

# Max image size: 5MB
MAX_IMAGE_SIZE = 5 * 1024 * 1024


@router.post("/upload")
@limiter.limit("10/hour")
async def upload_image_blob(request: Request, file: UploadFile = File(...), current_user: dict = Depends(get_current_user)):
    """
    Upload an image file and store it as a BLOB in PostgreSQL.
    Returns a permanent URL that serves the image from the database.
    """
    # Validate actual file signatures; do not trust client MIME or SVG uploads.
    data = await file.read(MAX_IMAGE_SIZE + 1)
    if len(data) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=400, detail="Image too large. Maximum 5MB allowed.")
    if not data:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")

    signatures = (
        ("image/jpeg", data.startswith(bytes.fromhex("FFD8FF"))),
        ("image/png", data.startswith(bytes.fromhex("89504E470D0A1A0A"))),
        ("image/gif", data.startswith((b"GIF87a", b"GIF89a"))),
        ("image/webp", len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
    )
    detected_type = next((mime for mime, valid in signatures if valid), None)
    if not detected_type or (file.content_type and file.content_type not in (detected_type, "application/octet-stream")):
        raise HTTPException(status_code=400, detail="Unsupported or invalid image content. Upload JPEG, PNG, GIF or WebP.")
    content_type = detected_type

    # Generate ID and extract extension
    image_id = str(uuid.uuid4())
    original_name = os.path.basename(file.filename or "upload")[:180]

    # Store in PostgreSQL
    with get_db() as cursor:
        cursor.execute(
            """
            INSERT INTO image_store (id, data, mime_type, original_name, size_bytes)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
            """,
            (image_id, data, content_type, original_name, len(data))
        )

    # Build the permanent URL
    base_url = (os.getenv("PUBLIC_API_URL") or os.getenv("RENDER_EXTERNAL_URL") or str(request.base_url)).rstrip("/")
    # Force HTTPS on production
    if "render.com" in base_url or "vercel" in base_url:
        base_url = base_url.replace("http://", "https://")

    image_url = f"{base_url}/api/images/{image_id}"

    return {
        "url": image_url,
        "image_id": image_id,
        "size": len(data),
        "mime_type": content_type,
        "original_name": original_name
    }


@router.get("/{image_id}")
def serve_image(image_id: str):
    """
    Serve an image from the PostgreSQL BLOB store.
    Returns raw image bytes with proper Content-Type and caching headers.
    """
    with get_db() as cursor:
        cursor.execute(
            "SELECT data, mime_type, original_name FROM image_store WHERE id = %s",
            (image_id,)
        )
        row = cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Image not found")

    return Response(
        content=bytes(row["data"]),
        media_type=row["mime_type"] if row["mime_type"] != "image/svg+xml" else "application/octet-stream",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Disposition": f'attachment; filename="{image_id}.bin"' if row["mime_type"] == "image/svg+xml" else f'inline; filename="{image_id}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
    )
