"""Decode a preview in memory and turn it into a model input tensor.

Guards: a byte limit, a pixel limit checked before the pixels are decoded,
and every decoder error turned into an asset fault with a code. The image is
never written to disk and its metadata (EXIF, comments) is never read.
"""

from __future__ import annotations

import io
from typing import Any

from ..failures import AssetFault, ErrorCode
from ..models.manifest import InputSpec, Layout, Resize

MAX_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 60_000_000


def decode(data: bytes, *, target: int = 1024) -> Any:
    """Bytes -> an RGB Pillow image. Raises AssetFault(DECODE) on anything odd."""
    from PIL import Image

    if not data or len(data) > MAX_BYTES:
        raise AssetFault(ErrorCode.DECODE)
    Image.MAX_IMAGE_PIXELS = None  # checked below instead, without a warning
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w < 1 or h < 1 or w * h > MAX_PIXELS:
            raise AssetFault(ErrorCode.DECODE)
        if img.format == "JPEG":
            img.draft("RGB", (target, target))
        img.load()
        if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            return bg
        return img.convert("RGB")
    except AssetFault:
        raise
    except Exception:  # noqa: BLE001 - any decoder error is the asset's fault
        raise AssetFault(ErrorCode.DECODE) from None


def prepare(img: Any, spec: InputSpec) -> Any:
    """RGB image -> float32 tensor of shape [1, ...] as the manifest describes."""
    import numpy as np
    from PIL import Image

    n = spec.size
    w, h = img.size
    if spec.resize is Resize.SQUASH:
        sq = img.resize((n, n), Image.Resampling.BICUBIC)
    elif spec.resize is Resize.CROP:
        s = min(w, h)
        left, top = (w - s) // 2, (h - s) // 2
        sq = img.crop((left, top, left + s, top + s)).resize((n, n), Image.Resampling.BICUBIC)
    else:
        s = max(w, h)
        canvas = Image.new("RGB", (s, s), tuple(spec.pad))
        canvas.paste(img, ((s - w) // 2, (s - h) // 2))
        sq = canvas.resize((n, n), Image.Resampling.BICUBIC)
    arr = np.asarray(sq, dtype=np.float32)  # H, W, C in RGB
    if spec.channels == "bgr":
        arr = arr[:, :, ::-1]
    arr = arr * spec.scale
    arr = (arr - np.asarray(spec.mean, dtype=np.float32)) / np.asarray(spec.std, dtype=np.float32)
    if spec.layout is Layout.NCHW:
        arr = arr.transpose(2, 0, 1)
    return np.ascontiguousarray(arr[None, ...], dtype=np.float32)
