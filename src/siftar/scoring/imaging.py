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


def naflex_grid(width: int, height: int, patch: int, max_patches: int) -> tuple[int, int]:
    """The (rows, cols) patch grid for a picture, at most ``max_patches`` patches.

    The same rule as the SigLIP2 NaFlex reference code: a picture that fits
    is used at its own size, rounded down to whole patches; a larger one is
    scaled down by the largest ratio whose grid (rounded up) still fits. The
    aspect ratio is kept to within one patch, and nothing is ever enlarged.
    """
    import math

    if width < 1 or height < 1 or patch < 1 or max_patches < 1:
        raise AssetFault(ErrorCode.DECODE)
    max_r = max(height // patch, 1)
    max_c = max(width // patch, 1)
    if max_r * max_c <= max_patches:
        return max_r, max_c

    def grid(ratio: float) -> tuple[int, int]:
        return (
            min(math.ceil(height * ratio / patch), max_r),
            min(math.ceil(width * ratio / patch), max_c),
        )

    eps = 1e-5
    lo, hi = eps, 1.0
    rows, cols = grid(lo)
    if rows * cols > max_patches:
        # Only for absurd shapes (thousands of patches along one side).
        raise AssetFault(ErrorCode.DECODE)
    while hi - lo >= eps:
        mid = (lo + hi) / 2.0
        r, c = grid(mid)
        if r * c > max_patches:
            hi = mid
            continue
        lo, rows, cols = mid, r, c
        if r * c == max_patches:
            break
    return rows, cols


def _resize_linear(img: Any, size: tuple[int, int]) -> Any:
    """Lanczos resize in linear light, back to 8-bit sRGB."""
    import numpy as np
    from PIL import Image

    a = np.asarray(img, dtype=np.float32) / 255.0
    lin = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4).astype(np.float32)
    chans = [
        np.asarray(Image.fromarray(lin[:, :, i], "F").resize(size, Image.Resampling.LANCZOS))
        for i in range(3)
    ]
    out = np.clip(np.stack(chans, axis=-1), 0.0, 1.0)
    srgb = np.where(out <= 0.0031308, out * 12.92, 1.055 * out ** (1 / 2.4) - 0.055)
    return Image.fromarray(np.clip(np.round(srgb * 255.0), 0, 255).astype(np.uint8), "RGB")


def prepare_naflex(img: Any, spec: InputSpec) -> Any:
    """RGB image -> float32 patch grid [1, rows, cols, patch * patch * 3].

    Each patch holds its pixels row by row, three channels per pixel, after the
    manifest's scale, mean and std. One picture per run, so nothing is padded
    and no mask is needed: the grid's shape tells the model its layout.
    """
    import numpy as np
    from PIL import Image

    assert spec.patch is not None and spec.max_patches is not None
    p = spec.patch
    w, h = img.size
    rows, cols = naflex_grid(w, h, p, spec.max_patches)
    if (w, h) != (cols * p, rows * p):
        if spec.linear_resize:
            img = _resize_linear(img, (cols * p, rows * p))
        else:
            img = img.resize((cols * p, rows * p), Image.Resampling.LANCZOS)
    arr = np.asarray(img, dtype=np.float32)  # H, W, C in RGB
    if spec.channels == "bgr":
        arr = arr[:, :, ::-1]
    arr = arr * spec.scale
    arr = (arr - np.asarray(spec.mean, dtype=np.float32)) / np.asarray(spec.std, dtype=np.float32)
    grid = arr.reshape(rows, p, cols, p, 3).transpose(0, 2, 1, 3, 4).reshape(rows, cols, p * p * 3)
    return np.ascontiguousarray(grid[None, ...], dtype=np.float32)


def prepare(img: Any, spec: InputSpec) -> Any:
    """RGB image -> float32 tensor of shape [1, ...] as the manifest describes."""
    import numpy as np
    from PIL import Image

    if spec.resize is Resize.NAFLEX:
        return prepare_naflex(img, spec)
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
