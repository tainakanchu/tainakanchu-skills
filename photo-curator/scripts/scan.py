# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pillow>=10.1",
#   "pillow-heif>=0.16",
#   "rawpy>=0.19",
#   "numpy>=1.24",
# ]
# ///
"""Scan photo/video folders → work/catalog.json + work/thumbs/<id>.jpg.

usage: uv run scan.py <input_dir> [more dirs] --work <workdir> [--exclude GLOB ...] [--jobs N]

* Metadata via exiftool (batched with -@ argfile), thumbnails + technical metrics
  via Pillow / pillow-heif / rawpy / ffmpeg in a process pool.
* Incremental: unchanged files (same size + mtime) reuse the previous entry & thumb.
* One broken file never aborts the run: it gets an "error" field instead.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PAIR_PRIMARY_PREF, decode_image, fit, load_json, media_kind, save_json  # noqa: E402

THUMB_LONG = 1024
METRIC_LONG = 512
EXIF_TAGS = [
    "DateTimeOriginal", "CreateDate", "CreationDate", "OffsetTimeOriginal", "OffsetTime", "SubSecTimeOriginal",
    "GPSLatitude", "GPSLongitude", "GPSAltitude", "GPSCoordinates",
    "Make", "Model", "LensModel", "LensID", "FocalLength", "FocalLengthIn35mmFormat", "FNumber",
    "ExposureTime", "ISO", "ImageWidth", "ImageHeight", "Orientation", "Rotation", "Duration", "Software",
]
SCREENSHOT_RE = re.compile(r"(screen ?shot|screenshot|スクリーンショット|スクショ|screen_?record|画面収録)", re.I)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- discovery

def discover(roots: list[Path], excludes: list[str]) -> list[dict]:
    """Walk roots and build items; RAW+JPEG (same dir & stem) collapse into one item."""
    groups: dict[tuple[str, str], list[tuple[Path, Path, str]]] = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.lower().startswith(".tmp"))
            for fn in sorted(filenames):
                if fn.startswith(".") or fn.lower().startswith(".tmp"):
                    continue
                p = Path(dirpath) / fn
                kind = media_kind(p)
                if not kind:
                    continue
                rel = p.relative_to(root).as_posix()
                if any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(fn, g) for g in excludes):
                    continue
                groups.setdefault((dirpath, p.stem.lower()), []).append((p, root, kind))

    items = []
    for (_d, _stem), members in groups.items():
        raws = [m for m in members if m[2] == "raw"]
        imgs = [m for m in members if m[2] == "image"]
        vids = [m for m in members if m[2] == "video"]
        imgs.sort(key=lambda m: PAIR_PRIMARY_PREF.index(m[0].suffix.lower()) if m[0].suffix.lower() in PAIR_PRIMARY_PREF else 99)
        if imgs or raws:
            primary = imgs[0] if imgs else raws[0]
            extra_imgs = imgs[1:] if imgs else []
            extra_raws = raws if imgs else raws[1:]
            raw_path = str(extra_raws[0][0].absolute()) if extra_raws else None
            # Short same-stem video next to a still = Live Photo / Motion Photo companion.
            live = vids[0] if (vids and len(vids) == 1) else None
            items.append(_mk_item(primary, raw_path=raw_path, live_path=str(live[0].absolute()) if live else None))
            for m in extra_imgs + extra_raws[1:]:
                items.append(_mk_item(m))
            if not live:
                for m in vids:
                    items.append(_mk_item(m))
        else:
            for m in vids:
                items.append(_mk_item(m))
    return items


def _mk_item(m, raw_path=None, live_path=None) -> dict:
    p, root, kind = m
    rel = f"{root.absolute().name}/{p.relative_to(root).as_posix()}"
    st = p.stat()
    it = {
        "id": hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12],
        "path": str(p.absolute()),
        "rel": rel,
        "kind": "video" if kind == "video" else "photo",
        "format": p.suffix.lower().lstrip("."),
        "raw_path": raw_path,
        "size": st.st_size,
        "mtime": st.st_mtime,
    }
    if live_path:
        it["live_video_path"] = live_path
    return it


# --------------------------------------------------------------------------- exiftool

def run_exiftool(paths: list[str], jobs: int) -> dict[str, dict]:
    if not paths:
        return {}
    if not shutil.which("exiftool"):
        log("ERROR: exiftool not found. Run via: nix shell nixpkgs#uv nixpkgs#exiftool nixpkgs#ffmpeg -c uv run scan.py ...")
        sys.exit(2)
    chunk = 400
    chunks = [paths[i:i + chunk] for i in range(0, len(paths), chunk)]
    out: dict[str, dict] = {}
    done = 0

    def one(ch: list[str]) -> list[dict]:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".args", delete=False) as af:
            af.write("\n".join(ch) + "\n")
            argfile = af.name
        try:
            cmd = ["exiftool", "-json", "-n", "-G0", "-fast", "-charset", "filename=utf8", "-api", "LargeFileSupport=1",
                   *[f"-{t}" for t in EXIF_TAGS], "-@", argfile]
            r = subprocess.run(cmd, capture_output=True, timeout=3600)
            try:
                return json.loads(r.stdout.decode("utf-8", "replace") or "[]")
            except json.JSONDecodeError:
                return []
        finally:
            os.unlink(argfile)

    with ThreadPoolExecutor(max_workers=max(1, min(4, jobs))) as ex:
        futs = [ex.submit(one, ch) for ch in chunks]
        for f in as_completed(futs):
            for rec in f.result():
                out[rec.get("SourceFile", "")] = rec
            done += 1
            log(f"[exiftool] chunk {done}/{len(chunks)}")
    return out


def pick(rec: dict, tag: str, prefer=("Composite", "EXIF", "QuickTime", "File", "PNG", "XMP", "MakerNotes"), strict=False):
    for g in prefer:
        v = rec.get(f"{g}:{tag}")
        if v not in (None, ""):
            return v
    if strict:
        return None
    for k, v in rec.items():
        if k.split(":", 1)[-1] == tag and v not in (None, ""):
            return v
    return None


def _parse_dt(s) -> datetime | None:
    if not s or not isinstance(s, str) or s.startswith("0000"):
        return None
    m = re.match(r"(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(\.\d+)?\s*(Z|[+\-]\d{2}:?\d{2})?", s.strip())
    if not m:
        return None
    y, mo, d, h, mi, se = (int(x) for x in m.groups()[:6])
    try:
        dt = datetime(y, mo, d, h, mi, se)
    except ValueError:
        return None
    if m.group(7):
        dt = dt.replace(microsecond=int(float(m.group(7)) * 1e6))
    tz = m.group(8)
    if tz:
        if tz == "Z":
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            sign = 1 if tz[0] == "+" else -1
            tz = tz[1:].replace(":", "")
            dt = dt.replace(tzinfo=timezone(sign * timedelta(hours=int(tz[:2]), minutes=int(tz[2:]))))
    return dt


def _parse_offset(s) -> timezone | None:
    if not s or not isinstance(s, str):
        return None
    m = re.match(r"^([+\-])(\d{2}):?(\d{2})$", s.strip())
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return timezone(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))


def extract_meta(rec: dict) -> dict:
    """Normalise one exiftool record. Datetime resolution happens later (needs scan-wide tz guess)."""
    meta: dict = {}
    lat, lon = pick(rec, "GPSLatitude"), pick(rec, "GPSLongitude")
    if lat is None and pick(rec, "GPSCoordinates"):
        parts = str(pick(rec, "GPSCoordinates")).replace(",", " ").split()
        if len(parts) >= 2:
            lat, lon = parts[0], parts[1]
    try:
        lat, lon = float(lat), float(lon)
        if abs(lat) > 1e-6 or abs(lon) > 1e-6:
            meta["gps"] = {"lat": round(lat, 6), "lon": round(lon, 6)}
            alt = pick(rec, "GPSAltitude")
            if isinstance(alt, (int, float)):
                meta["gps"]["alt"] = round(float(alt), 1)
    except (TypeError, ValueError):
        pass
    cam = {}
    for k, tag in (("make", "Make"), ("model", "Model"), ("software", "Software")):
        v = pick(rec, tag)
        if v not in (None, ""):
            cam[k] = str(v).strip()
    lens = pick(rec, "LensModel") or pick(rec, "LensID")
    if lens and not re.fullmatch(r"[\d\s.]+", str(lens)) and "unknown" not in str(lens).lower():
        cam["lens"] = str(lens).strip()
    for k, tag in (("focal_length", "FocalLength"), ("focal_length_35mm", "FocalLengthIn35mmFormat"),
                   ("f_number", "FNumber"), ("exposure_time", "ExposureTime"), ("iso", "ISO")):
        v = pick(rec, tag)
        if isinstance(v, (int, float)) and v > 0:
            cam[k] = v
    if cam:
        meta["camera"] = cam
    w = pick(rec, "ImageWidth", prefer=("File", "QuickTime", "PNG", "EXIF", "Composite"))
    h = pick(rec, "ImageHeight", prefer=("File", "QuickTime", "PNG", "EXIF", "Composite"))
    if isinstance(w, (int, float)) and isinstance(h, (int, float)):
        meta["width"], meta["height"] = int(w), int(h)
    o = pick(rec, "Orientation", prefer=("EXIF", "XMP", "MakerNotes"))
    if isinstance(o, (int, float)):
        meta["orientation"] = int(o)
    rot = pick(rec, "Rotation", prefer=("Composite", "QuickTime"))
    if isinstance(rot, (int, float)) and int(rot) in (90, 270):
        meta["rotation"] = int(rot)
        if meta.get("width") and rec.get("QuickTime:Duration") is not None:  # video: report displayed dims
            meta["width"], meta["height"] = meta["height"], meta["width"]
    d = pick(rec, "Duration", prefer=("QuickTime", "Composite", "File"))
    if isinstance(d, (int, float)):
        meta["duration"] = round(float(d), 2)
    meta["_dt"] = {
        "dto": pick(rec, "DateTimeOriginal", prefer=("EXIF", "XMP", "MakerNotes", "Composite"), strict=True),
        "cd": pick(rec, "CreateDate", prefer=("EXIF", "XMP"), strict=True),
        "qt_creation": rec.get("QuickTime:CreationDate"),
        "qt_create": rec.get("QuickTime:CreateDate"),
        "offset": pick(rec, "OffsetTimeOriginal", prefer=("EXIF",), strict=True) or pick(rec, "OffsetTime", prefer=("EXIF",), strict=True),
        "subsec": pick(rec, "SubSecTimeOriginal", prefer=("EXIF",), strict=True),
    }
    return meta


def resolve_datetime(it: dict, default_tz: timezone) -> None:
    """Set datetime (local wall clock, ISO, naive), tz_offset and datetime_source."""
    d = it.pop("_dt", None) or {}
    dt, src = None, None
    for key in ("dto", "cd"):
        dt = _parse_dt(d.get(key))
        if dt:
            src = "exif"
            break
    if dt and dt.tzinfo is None and d.get("offset"):
        tz = _parse_offset(d["offset"])
        if tz:
            dt = dt.replace(tzinfo=tz)
    if dt and d.get("subsec") is not None and dt.microsecond == 0:
        try:
            dt = dt.replace(microsecond=int(float("0." + str(d["subsec"]).strip()) * 1e6))
        except ValueError:
            pass
    if not dt:
        dt = _parse_dt(d.get("qt_creation"))  # Apple Keys:CreationDate carries the local offset
        if dt:
            src = "quicktime"
    if not dt:
        utc = _parse_dt(d.get("qt_create"))  # QuickTime CreateDate is UTC by spec
        if utc:
            dt = utc.replace(tzinfo=timezone.utc).astimezone(default_tz)
            src = "quicktime_utc"
    if not dt:
        dt = datetime.fromtimestamp(it["mtime"]).astimezone()
        src = "mtime"
    if dt.tzinfo is not None:
        off = dt.utcoffset()
        it["tz_offset"] = _fmt_offset(off) if off is not None else None
        it["datetime_utc"] = dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        dt = dt.replace(tzinfo=None)
    it["datetime"] = dt.isoformat(timespec="seconds")
    it["datetime_source"] = src


def _fmt_offset(td: timedelta) -> str:
    mins = int(td.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    mins = abs(mins)
    return f"{sign}{mins // 60:02d}:{mins % 60:02d}"


def guess_default_tz(metas: list[dict], override: str | None) -> timezone:
    """Timezone used to convert UTC-only video timestamps: --video-tz, else the most common
    OffsetTimeOriginal among the photos being scanned (works abroad), else the system tz."""
    if override:
        tz = _parse_offset(override)
        if tz:
            return tz
        try:
            from zoneinfo import ZoneInfo

            return timezone(datetime.now(ZoneInfo(override)).utcoffset())  # type: ignore[arg-type]
        except Exception:
            log(f"WARN: bad --video-tz {override!r}; ignoring")
    offs = Counter(m.get("_dt", {}).get("offset") for m in metas if m.get("_dt", {}).get("offset"))
    if offs:
        tz = _parse_offset(offs.most_common(1)[0][0])
        if tz:
            return tz
    return datetime.now().astimezone().tzinfo  # type: ignore[return-value]


# --------------------------------------------------------------------------- per-file worker

def analyze(job: dict) -> dict:
    """Runs in a worker process: decode → thumb → metrics. Never raises."""
    import numpy as np
    from PIL import Image

    res: dict = {"id": job["id"]}
    try:
        kind = "video" if job["kind"] == "video" else ("raw" if media_kind(job["path"]) == "raw" else "image")
        img = decode_image(job["path"], kind, THUMB_LONG, job.get("orientation"), job.get("duration"))
        res["decoded_size"] = list(img.size)
        thumb = fit(img, THUMB_LONG)
        thumb.save(job["thumb"], "JPEG", quality=85, optimize=True)
        res["thumb"] = job["thumb"]
        g = np.asarray(fit(thumb, METRIC_LONG).convert("L"), dtype=np.float32)
        res["metrics"] = metrics(g, np.asarray(fit(thumb, METRIC_LONG), dtype=np.float32))
        res["dhash"] = dhash(thumb)
        if job["kind"] == "photo" and (not job.get("width") or not job.get("height")):
            res["width"], res["height"] = img.size
        res["aspect"] = round(img.size[0] / img.size[1], 3) if img.size[1] else None
    except Exception as e:  # noqa: BLE001
        res["error"] = f"{type(e).__name__}: {e}"[:300]
    return res


def metrics(g, rgb) -> dict:
    import numpy as np

    lap = -4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    h, w = lap.shape
    tiles = []
    for i in range(4):
        for j in range(4):
            t = lap[i * h // 4:(i + 1) * h // 4, j * w // 4:(j + 1) * w // 4]
            if t.size:
                tiles.append(float(t.var()))
    # Contrast-normalised sharpness: per 6x6 tile, RMS Laplacian / (tile std + 4); 2nd best tile.
    # Less fooled by dark / low-contrast / misty scenes than raw Laplacian variance.
    gi = g[1:-1, 1:-1]
    ratios = []
    for i in range(6):
        for j in range(6):
            sl = (slice(i * h // 6, (i + 1) * h // 6), slice(j * w // 6, (j + 1) * w // 6))
            sd = float(gi[sl].std()) if gi[sl].size else 0.0
            if sd > 6:
                ratios.append(float(np.sqrt(lap[sl].var())) / (sd + 4))
    ratios.sort()
    norm = ratios[-2] if len(ratios) > 1 else (ratios[0] if ratios else 0.0)
    r, gg, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    rg = r - gg
    yb = 0.5 * (r + gg) - b
    colorful = float(np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2))
    n = g.size
    return {
        "sharpness": round(float(lap.var()), 2),
        "sharpness_max_tile": round(max(tiles) if tiles else 0.0, 2),
        "sharpness_norm": round(norm, 3),
        "brightness": round(float(g.mean()), 1),
        "contrast": round(float(g.std()), 1),
        "highlights_clipped": round(float((g >= 250).sum()) / n, 4),
        "shadows_clipped": round(float((g <= 5).sum()) / n, 4),
        "colorfulness": round(colorful, 1),
    }


def dhash(img) -> str:
    import numpy as np
    from PIL import Image

    a = np.asarray(img.convert("L").resize((9, 8), Image.Resampling.LANCZOS), dtype=np.int16)
    bits = (a[:, 1:] > a[:, :-1]).flatten()
    v = 0
    for bit in bits:
        v = (v << 1) | int(bit)
    return f"{v:016x}"


# --------------------------------------------------------------------------- heuristics

def non_photo_flag(it: dict) -> list[str]:
    """Simple, documented heuristic for screenshots / graphics (not camera photos)."""
    reasons = []
    name = Path(it["path"]).name
    if SCREENSHOT_RE.search(it["path"]):
        reasons.append("screenshot-name")
    cam = it.get("camera") or {}
    if it["kind"] == "photo" and not cam.get("make") and not cam.get("model"):
        if it["format"] in ("png", "gif", "webp", "bmp"):
            reasons.append("no-camera+graphic-format")
        a = it.get("aspect")
        if a and (a >= 1.95 or a <= 1 / 1.95):
            reasons.append("no-camera+screen-aspect")
        if re.match(r"^(line_|lineal|received_|fb_img|img-\d{8}-wa)", name, re.I):
            reasons.append("messenger-download")
    return reasons


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", type=Path)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--exclude", action="append", default=[], help="glob on relative path or filename (repeatable)")
    ap.add_argument("--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 2))))
    ap.add_argument("--video-tz", default=None, help="tz for UTC-only video timestamps, e.g. +09:00 or Asia/Tokyo")
    ap.add_argument("--rescan", action="store_true", help="ignore the previous catalog")
    args = ap.parse_args()

    t0 = time.time()
    roots = []
    for r in args.inputs:
        if not r.is_dir():
            log(f"ERROR: not a directory: {r}")
            sys.exit(2)
        roots.append(r.absolute())
    work = args.work.absolute()
    thumbs = work / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    cat_path = work / "catalog.json"

    items = discover(roots, args.exclude)
    log(f"[scan] {len(items)} items found under {len(roots)} root(s) ({time.time() - t0:.1f}s)")

    old = {} if args.rescan else {i["path"]: i for i in (load_json(cat_path, {}) or {}).get("items", [])}
    reuse, todo = [], []
    for it in items:
        o = old.get(it["path"])
        if (o and o.get("size") == it["size"] and abs(o.get("mtime", 0) - it["mtime"]) < 1e-3
                and not o.get("error") and o.get("thumb") and Path(o["thumb"]).exists()):
            o.update({k: it[k] for k in ("raw_path", "rel", "id")})
            if it.get("live_video_path"):
                o["live_video_path"] = it["live_video_path"]
            reuse.append(o)
        else:
            todo.append(it)
    log(f"[scan] reuse {len(reuse)}, analyze {len(todo)}")

    recs = run_exiftool([it["path"] for it in todo], args.jobs)
    for it in todo:
        it.update(extract_meta(recs.get(it["path"], {})))
    default_tz = guess_default_tz(todo, args.video_tz)
    for it in todo:
        resolve_datetime(it, default_tz)

    def checkpoint(done_items):
        save_json(cat_path, {"generated_at": datetime.now().isoformat(timespec="seconds"),
                             "roots": [str(r) for r in roots], "partial": True, "items": done_items})

    finished = list(reuse)
    by_id = {it["id"]: it for it in todo}
    jobs = [{"id": it["id"], "path": it["path"], "kind": it["kind"], "orientation": it.get("orientation"),
             "duration": it.get("duration"), "width": it.get("width"), "height": it.get("height"),
             "thumb": str(thumbs / f"{it['id']}.jpg")} for it in todo]
    last_log = time.time()
    if jobs:
        # spawn, not fork: rawpy (OpenMP) can deadlock in forked workers
        with ProcessPoolExecutor(max_workers=args.jobs, mp_context=multiprocessing.get_context("spawn")) as ex:
            futs = [ex.submit(analyze, j) for j in jobs]
            for n, f in enumerate(as_completed(futs), 1):
                try:
                    res = f.result()
                except Exception as e:  # worker crashed hard
                    log(f"WARN: worker failure: {e}")
                    continue
                it = by_id[res.pop("id")]
                for k in ("width", "height"):
                    if k in res and it.get(k):
                        res.pop(k)
                it.update(res)
                finished.append(it)
                if time.time() - last_log > 5 or n == len(jobs):
                    el = time.time() - t0
                    log(f"[scan] {n}/{len(jobs)} analyzed ({el:.0f}s, {n / max(el, 1e-6):.1f}/s)")
                    last_log = time.time()
                if n % 200 == 0:
                    checkpoint(finished)

    for it in finished:
        flags = non_photo_flag(it)
        it["likely_non_photo"] = bool(flags)
        it["non_photo_reasons"] = flags
    finished.sort(key=lambda i: (i.get("datetime") or "", i["path"]))
    save_json(cat_path, {"generated_at": datetime.now().isoformat(timespec="seconds"),
                         "roots": [str(r) for r in roots], "video_tz": _fmt_offset(default_tz.utcoffset(None)),
                         "items": finished})
    errs = sum(1 for i in finished if i.get("error"))
    vids = sum(1 for i in finished if i["kind"] == "video")
    gps = sum(1 for i in finished if i.get("gps"))
    nonp = sum(1 for i in finished if i.get("likely_non_photo"))
    log(f"[scan] done: {len(finished)} items ({vids} videos, {gps} with GPS, {nonp} likely non-photo, "
        f"{errs} errors) in {time.time() - t0:.1f}s → {cat_path}")


if __name__ == "__main__":
    main()
