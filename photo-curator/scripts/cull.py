# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pillow>=10.1",
#   "numpy>=1.24",
# ]
# ///
"""Technical culling: scenes → burst/near-duplicate groups → tech score → shortlist + contact sheets.

usage: uv run cull.py --work <workdir> [--target 120] [--sheet-cols 4 --sheet-rows 3]

Reads work/catalog.json (from scan.py). Writes:
  work/scenes.json, work/shortlist.json, work/cull_stats.json,
  work/sheets/sheet_NNN.jpg, work/sheets/videos_NNN.jpg, work/sheets/index.json
Nothing is deleted; culling only decides what Claude looks at.
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import get_font, load_json, save_json  # noqa: E402

CELL_W, CELL_H, LABEL_H = 480, 360, 52


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def haversine_km(a: dict, b: dict) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(min(1.0, h)))


def ts(it: dict) -> float:
    return datetime.fromisoformat(it["datetime"]).timestamp()


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


# --------------------------------------------------------------------------- scenes

def segment(items: list[dict], gap_min: float, jump_km: float) -> list[dict]:
    scenes: list[dict] = []
    cur: list[dict] = []
    last_t, last_gps = None, None
    for it in items:
        t = ts(it)
        new = False
        if last_t is not None and (t - last_t) > gap_min * 60:
            new = True
        if it.get("gps") and last_gps and haversine_km(it["gps"], last_gps) > jump_km:
            new = True
        if new and cur:
            scenes.append(_mk_scene(len(scenes) + 1, cur))
            cur, last_gps = [], None
        cur.append(it)
        last_t = t
        if it.get("gps"):
            last_gps = it["gps"]
    if cur:
        scenes.append(_mk_scene(len(scenes) + 1, cur))
    return scenes


def _mk_scene(n: int, members: list[dict]) -> dict:
    sid = f"S{n:03d}"
    for m in members:
        m["scene_id"] = sid
    gps = [m["gps"] for m in members if m.get("gps")]
    sc = {
        "id": sid,
        "start": members[0]["datetime"],
        "end": members[-1]["datetime"],
        "count": len(members),
        "photo_count": sum(1 for m in members if m["kind"] == "photo"),
        "video_count": sum(1 for m in members if m["kind"] == "video"),
        "gps": None,
    }
    if gps:
        sc["gps"] = {"lat": round(statistics.median(g["lat"] for g in gps), 6),
                     "lon": round(statistics.median(g["lon"] for g in gps), 6)}
    places = [m["place"] for m in members if m.get("place")]
    if places:
        sc["place"] = max(set(places), key=places.count)
    return sc


# --------------------------------------------------------------------------- scoring

def sharp_log(it: dict) -> float:
    m = it["metrics"]
    # Blend whole-frame and best-tile sharpness so shallow-DoF (bokeh) shots aren't punished.
    return 0.35 * math.log1p(m["sharpness"]) + 0.65 * math.log1p(m["sharpness_max_tile"])


def norm_log(it: dict) -> float | None:
    v = it["metrics"].get("sharpness_norm")
    return math.log(max(v, 0.05)) if v is not None else None


def _ref(vals: list[float], gmed: float) -> float:
    n = len(vals)
    smed = statistics.median(vals) if vals else gmed
    return (n * smed + 8 * gmed) / (n + 8)  # small scenes lean on the global median


def tech_scores(photos: list[dict], scene_photos: dict[str, list[dict]]) -> None:
    gmed = statistics.median([sharp_log(p) for p in photos]) if photos else 0.0
    gn = [x for x in (norm_log(p) for p in photos) if x is not None]
    gnmed = statistics.median(gn) if gn else 0.0
    for sid, ps in scene_photos.items():
        ref = _ref([sharp_log(p) for p in ps], gmed)
        nref = _ref([x for x in (norm_log(p) for p in ps) if x is not None], gnmed)
        for p in ps:
            m = p["metrics"]
            d = sharp_log(p) - ref  # log-ratio vs. scene norm (raw Laplacian energy)
            nl = norm_log(p)
            dn = (nl - nref) if nl is not None else None  # contrast-normalised edge sharpness
            z = d if dn is None else 0.4 * d + 0.6 * 2.5 * dn
            sharp = 1 / (1 + math.exp(-1.8 * (z + 0.3)))
            expo = 1.0
            expo -= min(0.6, max(0.0, m["highlights_clipped"] - 0.02) * 4)
            expo -= min(0.6, max(0.0, m["shadows_clipped"] - 0.10) * 2)
            b = m["brightness"]
            if b < 45:
                expo -= (45 - b) / 90
            elif b > 215:
                expo -= (b - 215) / 80
            if m.get("contrast", 50) < 18:
                expo -= 0.2  # flat/foggy/featureless
            expo = max(0.0, expo)
            color = min(1.0, m["colorfulness"] / 90)
            score = 0.62 * sharp + 0.28 * expo + 0.10 * color
            p["tech"] = {"score": round(score, 3), "sharp_rel": round(z, 2), "exposure": round(expo, 2)}
            # Conservative: a false "blurry" hides a good shot, a missed one only costs a sheet cell.
            if m.get("sharpness_norm") is not None:
                blurry = (m["sharpness_norm"] < 0.42 and d < -1.0) or m["sharpness_max_tile"] < 40
            else:
                blurry = d < -1.8 or m["sharpness_max_tile"] < 40
            p["blurry"] = bool(blurry)
            p["reasons"] = []
            if p["blurry"]:
                p["reasons"].append("blurry")
            if expo < 0.6:
                p["reasons"].append("exposure-issue")


# --------------------------------------------------------------------------- groups

def group_scene(ps: list[dict], burst_s: float, h_burst: int, h_dup: int) -> list[list[dict]]:
    n = len(ps)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    t = [ts(p) for p in ps]
    h = [int(p["dhash"], 16) for p in ps]
    for i in range(n):
        for j in range(i + 1, n):
            d = (h[i] ^ h[j]).bit_count()
            if d <= h_dup or (t[j] - t[i] <= burst_s and j - i <= 6 and d <= h_burst):
                union(i, j)
    groups: dict[int, list[dict]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(ps[i])
    return list(groups.values())


# --------------------------------------------------------------------------- allocation

def allocate(target: int, cands: dict[str, list[dict]], weights: dict[str, float]) -> dict[str, int]:
    sids = [s for s in cands if cands[s]]
    total_c = sum(len(cands[s]) for s in sids)
    if total_c <= target:
        return {s: len(cands[s]) for s in sids}
    quota = {s: 1 for s in sids}  # every scene with a usable shot gets at least one
    left = target - len(sids)
    if left <= 0:  # more scenes than target: keep the best-scoring scenes' tops
        ranked = sorted(sids, key=lambda s: -max(p["tech"]["score"] for p in cands[s]))
        return {s: (1 if s in set(ranked[:target]) else 0) for s in sids}
    while left > 0:
        open_s = [s for s in sids if quota[s] < len(cands[s])]
        if not open_s:
            break
        wsum = sum(weights[s] for s in open_s)
        raw = {s: left * weights[s] / wsum for s in open_s}
        add = {s: min(int(raw[s]), len(cands[s]) - quota[s]) for s in open_s}
        if sum(add.values()) == 0:  # hand out remainders one by one
            for s in sorted(open_s, key=lambda s: -(raw[s] - int(raw[s]))):
                if left == 0:
                    break
                quota[s] += 1
                left -= 1
            continue
        for s, a in add.items():
            quota[s] += a
            left -= a
    return quota


# --------------------------------------------------------------------------- sheets

def fmt_dur(sec: float | None) -> str:
    if not sec:
        return "?"
    sec = int(round(sec))
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def make_sheets(entries: list[dict], out: Path, prefix: str, cols: int, rows: int, title: str) -> list[dict]:
    """entries: [{label, id, thumb, line}] → sheets; returns index list."""
    from PIL import Image, ImageDraw

    big, small, head = get_font(44), get_font(24), get_font(30)
    per = cols * rows
    index = []
    header_h = 50
    for si in range(0, len(entries), per):
        chunk = entries[si:si + per]
        n = si // per + 1
        r = math.ceil(len(chunk) / cols)
        sheet = Image.new("RGB", (cols * CELL_W, header_h + r * (CELL_H + LABEL_H)), (24, 24, 24))
        dr = ImageDraw.Draw(sheet)
        dr.text((12, 8), f"{title}  sheet {n}  ({chunk[0]['label']} - {chunk[-1]['label']})", font=head, fill=(230, 230, 230))
        for k, e in enumerate(chunk):
            x, y = (k % cols) * CELL_W, header_h + (k // cols) * (CELL_H + LABEL_H)
            try:
                im = Image.open(e["thumb"]).convert("RGB")
                im.thumbnail((CELL_W - 8, CELL_H - 8))
                sheet.paste(im, (x + (CELL_W - im.width) // 2, y + (CELL_H - im.height) // 2))
            except Exception:
                dr.text((x + 20, y + CELL_H // 2), "(no thumb)", font=small, fill=(200, 80, 80))
            # big index badge, legible after downscaling to ~1500px
            lb = e["label"]
            bb = dr.textbbox((0, 0), lb, font=big)
            bw, bh = bb[2] - bb[0] + 20, bb[3] - bb[1] + 16
            dr.rectangle([x + 4, y + 4, x + 4 + bw, y + 4 + bh], fill=(0, 0, 0))
            dr.text((x + 14 - bb[0], y + 12 - bb[1]), lb, font=big, fill=(255, 225, 60))
            dr.text((x + 10, y + CELL_H + 10), e["line"], font=small, fill=(210, 210, 210))
            dr.rectangle([x, y, x + CELL_W - 1, y + CELL_H + LABEL_H - 1], outline=(60, 60, 60))
        name = f"{prefix}_{n:03d}.jpg"
        sheet.save(out / name, "JPEG", quality=82)
        index.append({"sheet": name, "items": [{"label": e["label"], "id": e["id"]} for e in chunk]})
    return index


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--target", type=int, default=120, help="approx. shortlist size")
    ap.add_argument("--sheet-cols", type=int, default=4)
    ap.add_argument("--sheet-rows", type=int, default=3)
    ap.add_argument("--scene-gap-min", type=float, default=45.0)
    ap.add_argument("--scene-jump-km", type=float, default=2.0)
    ap.add_argument("--burst-sec", type=float, default=90.0)
    ap.add_argument("--burst-hamming", type=int, default=12)
    ap.add_argument("--dup-hamming", type=int, default=6)
    ap.add_argument("--include-non-photo", action="store_true", help="keep likely screenshots/graphics")
    args = ap.parse_args()

    work = args.work.absolute()
    cat = load_json(work / "catalog.json")
    if not cat:
        log("ERROR: work/catalog.json not found; run scan.py first")
        sys.exit(2)
    items = cat["items"]
    for i in items:  # drop results of a previous cull run
        for k in ("scene_id", "group_id", "group_size", "group_members", "label", "tech", "blurry", "reasons"):
            i.pop(k, None)
    errors = [i for i in items if i.get("error")]
    ok = [i for i in items if not i.get("error") and i.get("datetime")]
    nonp = [i for i in ok if i.get("likely_non_photo") and not args.include_non_photo]
    nonp_ids = {i["id"] for i in nonp}
    videos = [i for i in ok if i["kind"] == "video" and i["id"] not in nonp_ids]
    photos = [i for i in ok if i["kind"] == "photo" and i["id"] not in nonp_ids and i.get("metrics") and i.get("dhash")]

    seq = sorted(photos + videos, key=lambda i: (i["datetime"], i["path"]))
    scenes = segment(seq, args.scene_gap_min, args.scene_jump_km)
    scene_photos: dict[str, list[dict]] = {s["id"]: [] for s in scenes}
    for p in photos:
        scene_photos[p["scene_id"]].append(p)
    for v in scene_photos.values():
        v.sort(key=lambda i: (i["datetime"], i["path"]))
    tech_scores(photos, scene_photos)

    reps_by_scene: dict[str, list[dict]] = {}
    dup_collapsed = 0
    group_count = 0
    for sid, ps in scene_photos.items():
        reps = []
        for gi, g in enumerate(group_scene(ps, args.burst_sec, args.burst_hamming, args.dup_hamming)):
            g.sort(key=lambda p: -p["tech"]["score"])
            gid = f"{sid}-G{gi + 1:03d}"
            for p in g:
                p["group_id"] = gid
            rep = g[0]
            rep["group_size"] = len(g)
            rep["group_members"] = [p["id"] for p in g]
            if len(g) > 1:
                rep["reasons"].append(f"best of {len(g)} similar shots")
            dup_collapsed += len(g) - 1
            group_count += 1
            reps.append(rep)
        reps_by_scene[sid] = reps

    cands = {sid: sorted([r for r in reps if not r["blurry"]], key=lambda p: -p["tech"]["score"])
             for sid, reps in reps_by_scene.items()}
    # Fall back to the least-bad shot for scenes where everything looked blurry (night, etc.).
    for sid, reps in reps_by_scene.items():
        if not cands[sid] and reps:
            best = max(reps, key=lambda p: p["tech"]["score"])
            if best["tech"]["score"] >= 0.25:
                best["reasons"].append("scene fallback (all shots weak)")
                cands[sid] = [best]
    weights = {s["id"]: math.sqrt(max(1, s["photo_count"])) for s in scenes}
    quota = allocate(args.target, cands, weights)
    shortlist = []
    for sid, q in quota.items():
        for rank, p in enumerate(cands[sid][:q], 1):
            p["reasons"].append(f"scene rank {rank}/{len(cands[sid])}")
            shortlist.append(p)
    shortlist.sort(key=lambda p: (p["datetime"], p["path"]))

    # ---- write outputs
    sheets_dir = work / "sheets"
    sheets_dir.mkdir(exist_ok=True)
    for old in sheets_dir.glob("*.jpg"):
        old.unlink()
    for n, p in enumerate(shortlist, 1):
        p["label"] = f"#{n}"
    entries = [{"label": p["label"], "id": p["id"], "thumb": p["thumb"],
                "line": f"{p['scene_id']}  {p['datetime'][5:16].replace('T', ' ')}"
                        + (f"  x{p['group_size']}" if p.get("group_size", 1) > 1 else "")}
               for p in shortlist]
    idx = make_sheets(entries, sheets_dir, "sheet", args.sheet_cols, args.sheet_rows, "SHORTLIST")
    videos.sort(key=lambda v: (v["datetime"], v["path"]))
    for n, v in enumerate(videos, 1):
        v["label"] = f"V{n}"
    ventries = [{"label": v["label"], "id": v["id"], "thumb": v.get("thumb", ""),
                 "line": f"{v['scene_id']}  {v['datetime'][5:16].replace('T', ' ')}  {fmt_dur(v.get('duration'))}"}
                for v in videos]
    vidx = make_sheets(ventries, sheets_dir, "videos", args.sheet_cols, args.sheet_rows, "VIDEOS")
    # Shots auto-flagged as blurry (group reps only): optional sheet so Claude can rescue
    # intentional motion blur / silhouettes / night shots the metric misjudged.
    rejects = sorted([r for reps in reps_by_scene.values() for r in reps if r["blurry"] and r not in shortlist],
                     key=lambda p: (p["datetime"], p["path"]))
    for n, p in enumerate(rejects, 1):
        p["label"] = f"R{n}"
    rentries = [{"label": p["label"], "id": p["id"], "thumb": p["thumb"],
                 "line": f"{p['scene_id']}  {p['datetime'][5:16].replace('T', ' ')}  blur?"} for p in rejects]
    ridx = make_sheets(rentries, sheets_dir, "rejects", args.sheet_cols, args.sheet_rows, "AUTO-REJECTED (blurry?)")
    labels = {e["label"]: e["id"] for e in entries + ventries + rentries}
    save_json(sheets_dir / "index.json", {"sheets": idx, "video_sheets": vidx, "reject_sheets": ridx, "labels": labels})

    def slim(p):
        return {"id": p["id"], "label": p["label"], "scene_id": p["scene_id"], "group_id": p.get("group_id"),
                "datetime": p["datetime"], "path": p["path"], "thumb": p["thumb"],
                "tech_score": p["tech"]["score"], "sharp_rel": p["tech"]["sharp_rel"],
                "exposure": p["tech"]["exposure"], "group_size": p.get("group_size", 1),
                "group_members": p.get("group_members", [p["id"]]), "reasons": p["reasons"],
                "orientation": "portrait" if (p.get("aspect") or 1) < 0.95 else ("square" if (p.get("aspect") or 1) <= 1.05 else "landscape")}

    save_json(work / "shortlist.json", {"generated_at": datetime.now().isoformat(timespec="seconds"),
                                        "target": args.target, "items": [slim(p) for p in shortlist],
                                        "videos": [{"id": v["id"], "label": v["label"], "scene_id": v["scene_id"],
                                                    "datetime": v["datetime"], "path": v["path"],
                                                    "duration": v.get("duration"), "thumb": v.get("thumb")} for v in videos]})
    for s in scenes:
        s["shortlisted"] = sum(1 for p in shortlist if p["scene_id"] == s["id"])
        s["groups"] = len(reps_by_scene.get(s["id"], []))
    save_json(work / "scenes.json", {"params": {"gap_min": args.scene_gap_min, "jump_km": args.scene_jump_km},
                                     "scenes": scenes})
    stats = {
        "total": len(items),
        "photos": len(photos),
        "videos": len(videos),
        "non_photo": len(nonp),
        "errors": len(errors),
        "blurry": sum(1 for p in photos if p["blurry"]),
        "duplicates_collapsed": dup_collapsed,
        "groups": group_count,
        "scenes": len(scenes),
        "shortlisted": len(shortlist),
        "sheets": len(idx),
        "video_sheets": len(vidx),
        "reject_sheets": len(ridx),
    }
    save_json(work / "cull_stats.json", stats)
    # cull results (scene/group/tech) back into the catalog so later steps can use them
    save_json(work / "catalog.json", cat)
    log("[cull] " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    log(f"[cull] sheets: {', '.join(e['sheet'] for e in idx + vidx + ridx)} in {sheets_dir}")


if __name__ == "__main__":
    main()
