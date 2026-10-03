"""Shared helpers for photo-curator scripts (decoding, constants, JSON IO).

Imported by the uv single-file scripts in this directory. Python puts the
script's own directory on sys.path, so `import _common` works with `uv run`.
Third-party imports (Pillow etc.) are done lazily inside functions so that
scripts without those dependencies (geocode.py) can still import this module.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

IMAGE_EXTS = {".jpg", ".jpeg", ".jpe", ".heic", ".heif", ".hif", ".png", ".webp", ".tif", ".tiff", ".gif", ".bmp"}
RAW_EXTS = {".orf", ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".dng", ".rw2", ".raf", ".pef", ".srw", ".x3f", ".3fr", ".iiq", ".erf", ".kdc", ".mrw", ".rwl"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".mts", ".m2ts", ".avi", ".mkv", ".webm"}
# Preferred "developed" formats for RAW+X pairs (first wins as primary).
PAIR_PRIMARY_PREF = [".jpg", ".jpeg", ".jpe", ".heic", ".heif", ".hif", ".tif", ".tiff", ".png"]


def media_kind(path: str | Path) -> str | None:
    ext = Path(path).suffix.lower()
    if ext in RAW_EXTS:
        return "raw"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def load_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path: Path, data) -> None:
    """Atomic JSON write (tmp file + rename) so an interrupted run never leaves a broken file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _register_heif():
    try:
        import pillow_heif  # type: ignore

        pillow_heif.register_heif_opener()
    except Exception:  # pragma: no cover - optional
        pass


def _apply_orientation(img, orientation: int | None):
    from PIL import Image

    ops = {
        2: [Image.Transpose.FLIP_LEFT_RIGHT],
        3: [Image.Transpose.ROTATE_180],
        4: [Image.Transpose.FLIP_TOP_BOTTOM],
        5: [Image.Transpose.TRANSPOSE],
        6: [Image.Transpose.ROTATE_270],
        7: [Image.Transpose.TRANSVERSE],
        8: [Image.Transpose.ROTATE_90],
    }
    for op in ops.get(int(orientation or 1), []):
        img = img.transpose(op)
    return img


def _open_pil(data_or_path, target: int, fallback_orientation: int | None = None):
    """Open with Pillow, use JPEG draft mode for speed, apply EXIF orientation."""
    from PIL import Image, ImageOps

    img = Image.open(data_or_path)
    try:
        img.draft("RGB", (target, target))  # JPEG DCT scaling: decodes >= target, much faster
    except Exception:
        pass
    had_orientation = False
    try:
        had_orientation = int(img.getexif().get(0x0112, 0) or 0) > 1
    except Exception:
        pass
    img = ImageOps.exif_transpose(img)
    if not had_orientation and fallback_orientation and int(fallback_orientation) > 1:
        img = _apply_orientation(img, fallback_orientation)
    if img.mode not in ("RGB",):
        if img.mode in ("RGBA", "LA", "P", "PA"):
            img = img.convert("RGBA")
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1])
            img = bg
        else:
            img = img.convert("RGB")
    return img


def decode_raw(path: str, target: int, orientation: int | None = None):
    """RAW → PIL RGB. Prefer the embedded preview (fast); fall back to half-size demosaic."""
    import numpy as np
    import rawpy  # type: ignore
    from PIL import Image

    with rawpy.imread(path) as raw:
        try:
            thumb = raw.extract_thumb()
            if thumb.format == rawpy.ThumbFormat.JPEG:
                img = _open_pil(io.BytesIO(thumb.data), target, orientation)
            else:  # BITMAP
                img = _apply_orientation(Image.fromarray(np.asarray(thumb.data)).convert("RGB"), orientation)
            if max(img.size) >= min(target, 1600) * 0.75:
                return img
        except Exception:
            pass
        rgb = raw.postprocess(half_size=True, use_camera_wb=True, output_bps=8)  # rawpy applies flip itself
        return Image.fromarray(rgb)


def decode_video_frame(path: str, t: float, target: int):
    """Grab one frame with ffmpeg (autorotation applied by ffmpeg)."""
    from PIL import Image

    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", path, "-frames:v", "1",
        "-vf", f"scale='min({target},iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "-",
    ]
    out = subprocess.run(cmd, capture_output=True, timeout=120)
    if out.returncode != 0 or not out.stdout:
        if t > 0:  # very short clip: retry at 0
            return decode_video_frame(path, 0, target)
        raise RuntimeError("ffmpeg failed: " + out.stderr.decode("utf-8", "replace")[-300:])
    return Image.open(io.BytesIO(out.stdout)).convert("RGB")


def decode_image(path: str, kind: str, target: int, orientation: int | None = None, duration: float | None = None):
    """Decode any supported media to an RGB PIL image whose long side is >= ~target (not resized)."""
    if kind == "video":
        t = 1.0
        if duration:
            t = min(max(1.0, duration * 0.1), duration / 2)
        return decode_video_frame(path, t, target)
    if kind == "raw":
        return decode_raw(path, target, orientation)
    _register_heif()
    return _open_pil(path, target, None)


def fit(img, long_side: int):
    from PIL import Image

    w, h = img.size
    if max(w, h) <= long_side:
        return img
    s = long_side / max(w, h)
    return img.resize((max(1, round(w * s)), max(1, round(h * s))), Image.Resampling.LANCZOS)


def get_font(size: int):
    from PIL import ImageFont

    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    ):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    try:
        return ImageFont.load_default(size=size)  # Pillow >= 10.1 bundles a scalable font
    except TypeError:
        return ImageFont.load_default()


def win_path(p: str) -> str:
    """/mnt/c/Users/... → C:\\Users\\... (WSL); other paths unchanged."""
    parts = Path(p).parts
    if len(parts) > 2 and parts[0] == "/" and parts[1] == "mnt" and len(parts[2]) == 1:
        return parts[2].upper() + ":\\" + "\\".join(parts[3:])
    return p


def file_uri(p: str) -> str:
    from urllib.parse import quote

    wp = win_path(p)
    if wp != p:
        return "file:///" + quote(wp.replace("\\", "/"), safe="/:")
    return "file://" + quote(p, safe="/")
