"""Watermarked posting copy: original R2 image stays untouched."""

from __future__ import annotations

import io
import logging
import os
import urllib.request

logger = logging.getLogger(__name__)

WATERMARK_TEXT = "tw-meme.com"
R2_ENV_NAMES = (
    "R2_ENDPOINT",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "R2_PUBLIC_URL",
)
FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "arial.ttf",
)


def watermark_enabled(env=None) -> bool:
    e = os.environ if env is None else env
    return str(e.get("SOCIAL_WATERMARK", "on")).strip().lower() not in (
        "0", "off", "false", "no",
    )


def apply_watermark(data: bytes, content_type: str = "image/jpeg") -> bytes:
    """Draw semi-transparent tw-meme.com text at bottom-right; return JPEG bytes."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(io.BytesIO(data)).convert("RGBA")
    size = max(16, img.width // 28)
    font = None
    for font_path in FONT_CANDIDATES:
        try:
            font = ImageFont.truetype(font_path, size)
            break
        except Exception:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            font = ImageFont.load_default()
    try:
        bbox = font.getbbox(WATERMARK_TEXT)
    except Exception:
        bbox = (0, 0, len(WATERMARK_TEXT) * size // 2, size)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]
    margin = max(10, img.width // 75)
    x = max(0, img.width - text_width - margin - bbox[0])
    y = max(0, img.height - text_height - margin - bbox[1])

    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.text((x + 2, y + 2), WATERMARK_TEXT, font=font, fill=(0, 0, 0, 110))
    draw.text((x, y), WATERMARK_TEXT, font=font, fill=(255, 255, 255, 170))
    out = Image.alpha_composite(img, layer).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _download(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; TWmemeSocial/1.0)",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def prepare_posting_image(image_url: str, meme_id: str, env=None, *,
                          opener=None) -> tuple[str, bool]:
    """Return (url_to_post, watermarked_applied).

    Downloads original image, adds watermark, uploads to R2 under social/,
    and returns its public URL. On any error returns original URL unchanged.
    """
    original = (image_url or "").strip()
    if not original or not watermark_enabled(env):
        return original, False
    e = os.environ if env is None else env
    if not all(e.get(name) for name in R2_ENV_NAMES):
        logger.debug("R2 credentials missing; posting original image without watermark")
        return original, False
    try:
        raw = (opener or _download)(original)
        marked = apply_watermark(raw)
        import boto3

        s3 = boto3.client(
            "s3",
            endpoint_url=e["R2_ENDPOINT"],
            aws_access_key_id=e["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=e["R2_SECRET_ACCESS_KEY"],
        )
        key = f"social/{meme_id}.jpg"
        s3.put_object(
            Bucket=e["R2_BUCKET"], Key=key, Body=marked,
            ContentType="image/jpeg",
        )
        public_url = f"{e['R2_PUBLIC_URL'].rstrip('/')}/{key}"
        return public_url, True
    except Exception as exc:  # noqa: BLE001 - never block posting on watermark error
        logger.warning("Watermark prep failed for %s: %s", meme_id, exc)
        return original, False
