# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pillow>=10.1",
#   "pillow-heif>=0.16",
#   "rawpy>=0.19",
#   "numpy>=1.24",
# ]
# ///
"""Build a self-contained HTML gallery from Claude's picks.

usage: uv run build_gallery.py --work <workdir> --picks <workdir>/picks.json --out <dir>
                               [--title ...] [--copy-originals] [--jobs N]

Output: <out>/index.html + <out>/img/<id>.jpg (2048px) + <out>/img/<id>_t.jpg (480px)
(+ <out>/originals/ with --copy-originals). Works when opened straight from disk.
"""

from __future__ import annotations

import argparse
import html
import json
import multiprocessing
import os
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import decode_image, file_uri, fit, load_json, media_kind  # noqa: E402

FULL, THUMB = 2048, 480


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def render_job(job: dict) -> dict:
    """Worker: original → img/<id>.jpg + img/<id>_t.jpg. Never raises."""
    from PIL import Image

    full, thumb = Path(job["full"]), Path(job["thumb_out"])
    try:
        src_m = os.path.getmtime(job["path"])
        if full.exists() and thumb.exists() and full.stat().st_mtime >= src_m:
            with Image.open(full) as im:
                return {"id": job["id"], "w": im.width, "h": im.height}
        if job["kind"] == "video":
            img = Image.open(job["poster"]).convert("RGB")  # scan's 1024px frame is plenty for a poster
        else:
            kind = "raw" if media_kind(job["path"]) == "raw" else "image"
            img = decode_image(job["path"], kind, FULL, job.get("orientation"))
        big = fit(img, FULL)
        big.save(full, "JPEG", quality=85, optimize=True, progressive=True)
        fit(big, THUMB).save(thumb, "JPEG", quality=80, optimize=True)
        return {"id": job["id"], "w": big.width, "h": big.height}
    except Exception as e:  # noqa: BLE001
        # fall back to the scan thumbnail so the gallery still renders
        try:
            img = Image.open(job["poster"]).convert("RGB")
            img.save(full, "JPEG", quality=85)
            fit(img, THUMB).save(thumb, "JPEG", quality=80)
            return {"id": job["id"], "w": img.width, "h": img.height, "warn": f"{type(e).__name__}: {e}"}
        except Exception as e2:  # noqa: BLE001
            return {"id": job["id"], "error": f"{type(e).__name__}: {e} / {e2}"}


def fmt_exposure(cam: dict) -> str:
    parts = []
    if cam.get("f_number"):
        parts.append(f"f/{cam['f_number']:g}")
    t = cam.get("exposure_time")
    if t:
        parts.append(f"1/{round(1 / t)}s" if t < 0.5 else f"{t:g}s")
    if cam.get("iso"):
        parts.append(f"ISO {int(cam['iso'])}")
    if cam.get("focal_length"):
        fl = f"{cam['focal_length']:g}mm"
        if cam.get("focal_length_35mm") and abs(cam["focal_length_35mm"] - cam["focal_length"]) > 1:
            fl += f"（35mm換算 {int(cam['focal_length_35mm'])}mm）"
        parts.append(fl)
    return " · ".join(parts)


def fmt_camera(cam: dict) -> str:
    make, model = (cam.get("make") or "").strip(), (cam.get("model") or "").strip()
    short_make = make.split()[0] if make else ""
    body = model if (short_make and model.lower().startswith(short_make.lower())) else " ".join(p for p in (short_make.title() if short_make.isupper() else short_make, model) if p)
    lens = (cam.get("lens") or "").strip()
    if model and lens.startswith(model):  # phones: "iPhone 15 Pro back camera 6.86mm f/1.78"
        lens = lens[len(model):].strip()
    return body + (f" + {lens}" if lens and lens not in body else "")


def maps_url(g: dict | None) -> str | None:
    if not g:
        return None
    return f"https://www.google.com/maps/search/?api=1&query={g['lat']:.6f},{g['lon']:.6f}"


def num(v, lo=0.0, hi=10.0):
    try:
        f = float(v)
        return max(lo, min(hi, f))
    except (TypeError, ValueError):
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--picks", type=Path, help="default: <work>/picks.json")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--title")
    ap.add_argument("--copy-originals", action="store_true")
    ap.add_argument("--jobs", type=int, default=max(1, min(8, os.cpu_count() or 2)))
    args = ap.parse_args()

    work = args.work.absolute()
    out = args.out.absolute()
    picks_doc = load_json(args.picks or work / "picks.json")
    cat = load_json(work / "catalog.json")
    if not picks_doc or not cat:
        log("ERROR: need picks.json and work/catalog.json")
        sys.exit(2)
    items = {i["id"]: i for i in cat["items"]}
    labels = (load_json(work / "sheets" / "index.json", {}) or {}).get("labels", {})
    scenes = {s["id"]: s for s in (load_json(work / "scenes.json", {}) or {}).get("scenes", [])}
    stats = load_json(work / "cull_stats.json", {}) or {}
    scene_meta = picks_doc.get("scenes") or {}

    def resolve(ref) -> dict | None:
        ref = str(ref or "").strip()
        if ref in items:
            return items[ref]
        if ref in labels and labels[ref] in items:  # tolerate "#12" / "V3" labels
            return items[labels[ref]]
        if ("#" + ref) in labels:
            return items.get(labels["#" + ref])
        log(f"WARN: unknown id/label in picks.json: {ref!r} (skipped)")
        return None

    (out / "img").mkdir(parents=True, exist_ok=True)
    raw_picks = [p for p in (picks_doc.get("picks") or []) if isinstance(p, dict)]
    raw_picks.sort(key=lambda p: (num(p.get("rank"), 0, 1e9) or 1e9))
    picks, seen = [], set()
    for p in raw_picks:
        it = resolve(p.get("id"))
        if not it or it["id"] in seen or it["kind"] != "photo":
            continue
        seen.add(it["id"])
        picks.append((len(picks) + 1, p, it))
    vids = []
    for v in picks_doc.get("videos") or []:
        if isinstance(v, str):
            v = {"id": v}
        it = resolve(v.get("id")) if isinstance(v, dict) else None
        if it and it["kind"] == "video" and it["id"] not in seen:
            seen.add(it["id"])
            vids.append((v, it))

    jobs = []
    for _n, _p, it in picks:
        jobs.append({"id": it["id"], "path": it["path"], "kind": it["kind"], "orientation": it.get("orientation"),
                     "poster": it.get("thumb"), "full": str(out / "img" / f"{it['id']}.jpg"),
                     "thumb_out": str(out / "img" / f"{it['id']}_t.jpg")})
    for _v, it in vids:
        jobs.append({"id": it["id"], "path": it["path"], "kind": "video", "poster": it.get("thumb"),
                     "full": str(out / "img" / f"{it['id']}.jpg"), "thumb_out": str(out / "img" / f"{it['id']}_t.jpg")})
    dims: dict[str, dict] = {}
    log(f"[gallery] rendering {len(jobs)} images ...")
    with ProcessPoolExecutor(max_workers=args.jobs, mp_context=multiprocessing.get_context("spawn")) as ex:
        for f in as_completed([ex.submit(render_job, j) for j in jobs]):
            r = f.result()
            dims[r["id"]] = r
            if r.get("warn"):
                log(f"WARN: {r['id']}: used scan thumbnail ({r['warn']})")
            if r.get("error"):
                log(f"WARN: {r['id']}: {r['error']}")

    orig_dir = out / "originals"
    if args.copy_originals:
        orig_dir.mkdir(exist_ok=True)

    def original_link(it: dict) -> tuple[str, str | None]:
        if args.copy_originals:
            name = f"{it['id']}_{Path(it['path']).name}"
            dst = orig_dir / name
            if not dst.exists():
                shutil.copy2(it["path"], dst)
            raw = None
            if it.get("raw_path") and os.path.exists(it["raw_path"]):
                rname = f"{it['id']}_{Path(it['raw_path']).name}"
                if not (orig_dir / rname).exists():
                    shutil.copy2(it["raw_path"], orig_dir / rname)
                raw = "originals/" + rname
            return "originals/" + name, raw
        return file_uri(it["path"]), (file_uri(it["raw_path"]) if it.get("raw_path") else None)

    def scene_info(sid: str | None) -> dict:
        s = scenes.get(sid or "", {})
        meta = scene_meta.get(sid or "", {}) if isinstance(scene_meta, dict) else {}
        meta = meta if isinstance(meta, dict) else {"title": str(meta)}
        return {"id": sid, "title": str(meta.get("title") or ""), "note": str(meta.get("note") or ""),
                "place": s.get("place") or "", "start": s.get("start"), "end": s.get("end")}

    used_scenes: dict[str, dict] = {}
    out_picks = []
    for n, p, it in picks:
        d = dims.get(it["id"], {})
        if d.get("error"):
            continue
        cam = it.get("camera") or {}
        orig, raw = original_link(it)
        scores = {k: num(v, 0, 10) for k, v in (p.get("scores") or {}).items() if num(v, 0, 10) is not None} \
            if isinstance(p.get("scores"), dict) else {}
        tags = [str(t) for t in (p.get("composition_tags") or p.get("tags") or []) if str(t).strip()]
        sid = it.get("scene_id")
        if sid:
            used_scenes[sid] = scene_info(sid)
        out_picks.append({
            "id": it["id"], "rank": n, "title": str(p.get("title") or ""), "comment": str(p.get("comment") or ""),
            "tags": tags, "scores": scores, "highlight": bool(p.get("highlight")),
            "datetime": it.get("datetime"), "tz": it.get("tz_offset"), "scene": sid,
            "place": it.get("place") or used_scenes.get(sid or "", {}).get("place") or "",
            "gps": it.get("gps"), "maps": maps_url(it.get("gps")),
            "camera": fmt_camera(cam), "exposure": fmt_exposure(cam),
            "img": f"img/{it['id']}.jpg", "thumb": f"img/{it['id']}_t.jpg", "w": d.get("w"), "h": d.get("h"),
            "file": Path(it["path"]).name, "orig": orig, "raw": raw,
            "raw_file": Path(it["raw_path"]).name if it.get("raw_path") else None,
        })
    out_videos = []
    for v, it in vids:
        orig, _ = original_link(it) if args.copy_originals else (file_uri(it["path"]), None)
        sid = it.get("scene_id")
        if sid:
            used_scenes.setdefault(sid, scene_info(sid))
        out_videos.append({
            "id": it["id"], "title": str(v.get("title") or ""), "comment": str(v.get("comment") or ""),
            "datetime": it.get("datetime"), "duration": it.get("duration"), "scene": sid,
            "place": it.get("place") or "", "gps": it.get("gps"), "maps": maps_url(it.get("gps")),
            "poster": f"img/{it['id']}.jpg", "thumb": f"img/{it['id']}_t.jpg", "file": Path(it["path"]).name,
            "orig": orig,
        })

    all_dt = sorted(x["datetime"] for x in out_picks + out_videos if x.get("datetime"))
    title = args.title or str(picks_doc.get("title") or "フォトギャラリー")
    data = {
        "title": title,
        "summary": str(picks_doc.get("summary") or ""),
        "generated_at": datetime.now().isoformat(timespec="minutes"),
        "range": [all_dt[0], all_dt[-1]] if all_dt else None,
        "stats": stats,
        "scenes": used_scenes,
        "picks": out_picks,
        "videos": out_videos,
    }
    blob = json.dumps(data, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    page = TEMPLATE.replace("__TITLE__", html.escape(title)).replace("__DATA__", blob)
    (out / "index.html").write_text(page, encoding="utf-8")
    log(f"[gallery] {len(out_picks)} photos, {len(out_videos)} videos → {out / 'index.html'}")


TEMPLATE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css" crossorigin="">
<style>
:root{
  --bg:#f6f4ef; --surface:#ffffff; --surface2:#efece5; --text:#1d1b18; --muted:#6b665d; --line:#dcd7cc;
  --accent:#b4532a; --accent-soft:#f3e2d8; --shadow:0 1px 2px rgba(0,0,0,.06),0 4px 16px rgba(0,0,0,.06);
  --overlay:rgba(12,11,10,.94);
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:#131211; --surface:#1d1b19; --surface2:#262320; --text:#ece8e1; --muted:#a39d92; --line:#36322d;
    --accent:#e8875a; --accent-soft:#3a2a21; --shadow:0 1px 2px rgba(0,0,0,.4),0 4px 16px rgba(0,0,0,.3);
  }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.7 system-ui,-apple-system,"Hiragino Sans","Noto Sans JP","Yu Gothic UI","Meiryo",sans-serif;overflow-x:hidden}
img{max-width:100%;display:block}
a{color:var(--accent)}
.wrap{max-width:1240px;margin:0 auto;padding:0 16px}
header.top{padding:48px 0 28px}
header.top h1{font-size:clamp(26px,5vw,44px);line-height:1.25;margin:0 0 12px;letter-spacing:.02em;font-weight:700}
.summary{color:var(--text);max-width:820px;white-space:pre-wrap;margin:0 0 16px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:0;padding:0;list-style:none}
.chip{background:var(--surface2);color:var(--muted);border-radius:999px;padding:3px 12px;font-size:13px}
nav.toc{position:sticky;top:0;z-index:20;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
nav.toc .wrap{display:flex;gap:4px;overflow-x:auto;scrollbar-width:none}
nav.toc a{color:var(--muted);text-decoration:none;padding:10px 12px;font-size:14px;white-space:nowrap}
nav.toc a:hover{color:var(--text)}
section{padding:36px 0 8px}
section>.wrap>h2{font-size:22px;margin:0 0 18px;display:flex;align-items:baseline;gap:10px}
h2 small{font-size:13px;color:var(--muted);font-weight:400}
/* hero */
.hero{display:grid;gap:10px;grid-template-columns:2fr 1fr;grid-auto-rows:minmax(160px,auto)}
.hero figure{margin:0;position:relative;border-radius:10px;overflow:hidden;cursor:zoom-in;background:var(--surface2);box-shadow:var(--shadow)}
.hero figure:first-child{grid-row:span 2}
.hero img{width:100%;height:100%;object-fit:cover;min-height:160px;max-height:min(72vh,640px)}
.hero figure:not(:first-child) img{max-height:min(36vh,315px)}
.hero figcaption{position:absolute;left:0;right:0;bottom:0;padding:28px 14px 10px;color:#fff;background:linear-gradient(transparent,rgba(0,0,0,.72));font-size:14px}
.hero figcaption b{display:block;font-size:17px}
.hero.n1{grid-template-columns:1fr}.hero.n1 figure:first-child{grid-row:auto}
@media (max-width:720px){.hero{grid-template-columns:1fr}.hero figure:first-child{grid-row:auto}}
/* grid */
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{background:var(--surface);border-radius:10px;overflow:hidden;box-shadow:var(--shadow);display:flex;flex-direction:column;min-width:0}
.card .ph{position:relative;display:block;aspect-ratio:4/3;overflow:hidden;background:var(--surface2);cursor:zoom-in;border:0;padding:0;width:100%}
.card .ph img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.rank{position:absolute;top:8px;left:8px;background:rgba(0,0,0,.65);color:#fff;font-weight:700;font-size:13px;border-radius:6px;padding:1px 8px}
.star{position:absolute;top:8px;right:8px;background:var(--accent);color:#fff;font-size:12px;border-radius:6px;padding:1px 8px}
.card .body{padding:12px 14px 14px;display:flex;flex-direction:column;gap:6px;min-width:0}
.card h3{font-size:16px;margin:0;line-height:1.4}
.card p{margin:0;font-size:14px;color:var(--text);overflow-wrap:anywhere}
.meta{font-size:12.5px;color:var(--muted);overflow-wrap:anywhere}
.tags{display:flex;flex-wrap:wrap;gap:5px}
.tag{font-size:12px;background:var(--accent-soft);color:var(--accent);border-radius:4px;padding:0 7px}
/* timeline */
.day{margin:0 0 26px}
.day>h3{font-size:18px;margin:0 0 10px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.scene{margin:0 0 16px 0;padding-left:14px;border-left:3px solid var(--accent-soft)}
.scene h4{margin:0;font-size:15px}
.scene .note{font-size:13.5px;color:var(--muted);margin:2px 0 8px;white-space:pre-wrap}
.strip{display:flex;gap:8px;overflow-x:auto;padding-bottom:6px;scrollbar-width:thin}
.strip button{flex:0 0 auto;border:0;padding:0;background:var(--surface2);border-radius:6px;overflow:hidden;cursor:zoom-in;height:120px;position:relative}
.strip img{height:120px;width:auto}
.strip .dur{position:absolute;right:4px;bottom:4px;background:rgba(0,0,0,.7);color:#fff;font-size:11px;border-radius:4px;padding:0 5px}
/* map */
#map{height:min(520px,70vh);border-radius:10px;box-shadow:var(--shadow);background:var(--surface2);z-index:0}
.map-msg{color:var(--muted);font-size:14px;padding:20px;text-align:center}
.leaflet-popup-content{margin:10px;color:#222}
.leaflet-popup-content img{width:180px;height:auto;border-radius:4px;cursor:zoom-in}
/* videos */
.vgrid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(240px,1fr))}
.vcard .ph{aspect-ratio:16/9}
.play{position:absolute;inset:0;display:grid;place-items:center;color:#fff;font-size:42px;text-shadow:0 2px 10px rgba(0,0,0,.6);pointer-events:none}
.dur-b{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.7);color:#fff;font-size:12px;border-radius:4px;padding:0 6px}
/* footer */
footer{margin-top:48px;padding:28px 0 48px;border-top:1px solid var(--line);color:var(--muted);font-size:13px}
.stats{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:10px;margin:0 0 16px;padding:0;list-style:none}
.stats li{background:var(--surface);border-radius:8px;padding:10px 12px}
.stats b{display:block;font-size:20px;color:var(--text);font-variant-numeric:tabular-nums}
/* lightbox */
.lb{position:fixed;inset:0;z-index:1000;background:var(--overlay);display:none;color:#eee}
.lb.open{display:grid;grid-template-columns:1fr 340px}
.lb .stage{position:relative;display:grid;place-items:center;min-height:0;min-width:0;padding:16px}
.lb .stage img{max-width:100%;max-height:calc(100vh - 32px);object-fit:contain;box-shadow:0 8px 40px rgba(0,0,0,.5)}
.lb aside{background:#1b1a18;overflow-y:auto;padding:22px 20px;font-size:14px;line-height:1.7}
.lb aside h3{margin:0 0 4px;font-size:19px;color:#fff}
.lb aside p{margin:8px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.lb aside dl{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;margin:14px 0;font-size:13px}
.lb aside dt{color:#999}.lb aside dd{margin:0;overflow-wrap:anywhere}
.lb aside a{color:#f0a37c}
.lb .tag{background:#3a2a21;color:#f0a37c}
.bars{display:grid;grid-template-columns:auto 1fr auto;gap:4px 8px;align-items:center;font-size:12.5px;margin:12px 0}
.bar{height:6px;background:#333;border-radius:3px;overflow:hidden}.bar i{display:block;height:100%;background:#e8875a}
.lb .btn{position:absolute;border:0;background:rgba(0,0,0,.45);color:#fff;width:44px;height:44px;border-radius:50%;font-size:22px;cursor:pointer;line-height:44px;padding:0}
.lb .btn:hover{background:rgba(0,0,0,.75)}
.lb .prev{left:12px;top:50%;transform:translateY(-50%)}.lb .next{right:12px;top:50%;transform:translateY(-50%)}
.lb .close{right:12px;top:12px}
.lb .count{position:absolute;left:16px;top:14px;font-size:13px;color:#bbb}
@media (max-width:860px){
  .lb.open{grid-template-columns:1fr;grid-template-rows:minmax(0,62vh) 1fr}
  .lb .stage img{max-height:calc(62vh - 24px)}
}
.empty{color:var(--muted)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
</style>
</head>
<body>
<header class="top"><div class="wrap">
  <h1 id="title"></h1>
  <p class="summary" id="summary"></p>
  <ul class="chips" id="chips"></ul>
</div></header>
<nav class="toc"><div class="wrap" id="toc"></div></nav>
<main>
  <section id="highlights"><div class="wrap"><h2>ハイライト</h2><div class="hero" id="hero"></div></div></section>
  <section id="best"><div class="wrap"><h2>ベストショット <small id="best-n"></small></h2><div class="grid" id="grid"></div></div></section>
  <section id="timeline"><div class="wrap"><h2>タイムライン</h2><div id="tl"></div></div></section>
  <section id="mapsec"><div class="wrap"><h2>地図 <small id="map-n"></small></h2><div id="map"></div></div></section>
  <section id="videos"><div class="wrap"><h2>動画 <small id="vid-n"></small></h2><div class="vgrid" id="vgrid"></div></div></section>
</main>
<footer><div class="wrap">
  <h2 style="font-size:16px;color:var(--text);margin:0 0 12px">選定の内訳</h2>
  <ul class="stats" id="stats"></ul>
  <p id="foot"></p>
  <p>※ このページには撮影位置（GPS）の情報が含まれます。共有する際はご注意ください。</p>
</div></footer>

<div class="lb" id="lb" role="dialog" aria-modal="true" aria-label="写真ビューア">
  <div class="stage">
    <span class="count" id="lb-count"></span>
    <img id="lb-img" alt="">
    <button class="btn prev" id="lb-prev" aria-label="前へ">‹</button>
    <button class="btn next" id="lb-next" aria-label="次へ">›</button>
    <button class="btn close" id="lb-close" aria-label="閉じる">×</button>
  </div>
  <aside id="lb-info"></aside>
</div>

<script type="application/json" id="data">__DATA__</script>
<script>
(function(){
"use strict";
var D = JSON.parse(document.getElementById("data").textContent);
var WD = ["日","月","火","水","木","金","土"];
function $(id){return document.getElementById(id);}
function el(tag, attrs, kids){
  var e = document.createElement(tag);
  if (attrs) for (var k in attrs){
    if (attrs[k] == null || attrs[k] === false) continue;
    if (k === "text") e.textContent = attrs[k];
    else if (k === "cls") e.className = attrs[k];
    else if (k.slice(0,2) === "on") e.addEventListener(k.slice(2), attrs[k]);
    else e.setAttribute(k, attrs[k]);
  }
  (kids||[]).forEach(function(c){ if (c != null) e.appendChild(typeof c === "string" ? document.createTextNode(c) : c); });
  return e;
}
function parts(dt){ var m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(dt||""); return m ? m.slice(1).map(Number) : null; }
function dayKey(dt){ return (dt||"").slice(0,10); }
function dayLabel(dt){ var p = parts(dt); if(!p) return "日時不明"; var w = new Date(Date.UTC(p[0],p[1]-1,p[2])).getUTCDay(); return p[0]+"年"+p[1]+"月"+p[2]+"日（"+WD[w]+"）"; }
function timeLabel(dt){ var p = parts(dt); return p ? (p[3]+":"+String(p[4]).padStart(2,"0")) : ""; }
function dtLabel(dt){ var p = parts(dt); return p ? p[0]+"/"+p[1]+"/"+p[2]+" "+timeLabel(dt) : "日時不明"; }
function dur(s){ if(!s) return ""; s = Math.round(s); var h = Math.floor(s/3600), m = Math.floor(s/60)%60, x = s%60; return (h? h+":"+String(m).padStart(2,"0") : m)+":"+String(x).padStart(2,"0"); }
function safeHref(u){ return (typeof u === "string" && /^(https?:|file:|originals\/)/.test(u)) ? u : null; }

/* ---------- header ---------- */
document.title = D.title;
$("title").textContent = D.title;
if (D.summary) $("summary").textContent = D.summary; else $("summary").remove();
var S = D.stats || {};
var chips = [];
if (D.range){ var a = dayLabel(D.range[0]), b = dayLabel(D.range[1]); chips.push(a === b ? a : a+" 〜 "+b); }
if (S.photos != null) chips.push("写真 "+S.photos+" 枚から "+D.picks.length+" 枚を選定");
if (D.videos.length) chips.push("動画 "+D.videos.length+" 本");
var nScenes = Object.keys(D.scenes).length; if (nScenes) chips.push(nScenes+" シーン");
chips.forEach(function(c){ $("chips").appendChild(el("li",{cls:"chip",text:c})); });

/* ---------- lightbox model ---------- */
var ENTRIES = D.picks.map(function(p){ return {kind:"photo", d:p}; }).concat(D.videos.map(function(v){ return {kind:"video", d:v}; }));
var IDX = {}; ENTRIES.forEach(function(e,i){ IDX[e.d.id] = i; });
var cur = -1, lastFocus = null;

function info(e){
  var d = e.d, box = $("lb-info"); box.textContent = "";
  box.appendChild(el("h3",{text: d.title || (e.kind==="video" ? "動画" : "#"+d.rank)}));
  if (d.comment) box.appendChild(el("p",{text:d.comment}));
  if (d.tags && d.tags.length) box.appendChild(el("div",{cls:"tags"}, d.tags.map(function(t){return el("span",{cls:"tag",text:t});})));
  var sc = d.scores || {}, names = {composition:"構図",light:"光",moment:"瞬間",overall:"総合"}, keys = Object.keys(sc);
  if (keys.length){
    var bars = el("div",{cls:"bars"});
    keys.forEach(function(k){ var v = sc[k]; bars.appendChild(el("span",{text:names[k]||k})); var b = el("span",{cls:"bar"},[el("i")]); b.firstChild.style.width = (v*10)+"%"; bars.appendChild(b); bars.appendChild(el("span",{text:String(v)})); });
    box.appendChild(bars);
  }
  var dl = el("dl");
  function row(k, v){ if (v) { dl.appendChild(el("dt",{text:k})); dl.appendChild(v.nodeType ? el("dd",null,[v]) : el("dd",{text:v})); } }
  row("日時", dtLabel(d.datetime) + (d.tz ? " (UTC"+d.tz+")" : ""));
  if (e.kind === "video") row("長さ", dur(d.duration));
  var sc2 = D.scenes[d.scene]; if (sc2 && sc2.title) row("シーン", sc2.title);
  row("場所", d.place);
  if (d.gps) row("位置", el("a",{href:d.maps, target:"_blank", rel:"noopener noreferrer", text: d.gps.lat.toFixed(5)+", "+d.gps.lon.toFixed(5)+" (Google マップ)"}));
  row("カメラ", d.camera); row("設定", d.exposure);
  var oh = safeHref(d.orig); row("ファイル", oh ? el("a",{href:oh, target:"_blank", rel:"noopener", text:d.file}) : d.file);
  var rh = safeHref(d.raw); if (rh) row("RAW", el("a",{href:rh, target:"_blank", rel:"noopener", text:d.raw_file || "RAW"}));
  box.appendChild(dl);
}
function show(i){
  if (!ENTRIES.length) return;
  cur = (i + ENTRIES.length) % ENTRIES.length;
  var e = ENTRIES[cur];
  var img = $("lb-img"); img.src = e.kind === "video" ? e.d.poster : e.d.img; img.alt = e.d.title || e.d.file || "";
  $("lb-count").textContent = (cur+1)+" / "+ENTRIES.length;
  info(e);
  var nx = ENTRIES[(cur+1)%ENTRIES.length]; if (nx && nx.kind==="photo"){ var pre = new Image(); pre.src = nx.d.img; }
}
function open(id){ var i = IDX[id]; if (i == null) return; lastFocus = document.activeElement; $("lb").classList.add("open"); document.body.style.overflow = "hidden"; show(i); $("lb-close").focus(); }
function close(){ $("lb").classList.remove("open"); document.body.style.overflow = ""; cur = -1; if (lastFocus) lastFocus.focus(); }
$("lb-prev").onclick = function(){ show(cur-1); };
$("lb-next").onclick = function(){ show(cur+1); };
$("lb-close").onclick = close;
$("lb").addEventListener("click", function(ev){ if (ev.target.classList.contains("stage")) close(); });
document.addEventListener("keydown", function(ev){
  if (cur < 0) return;
  if (ev.key === "Escape") close();
  else if (ev.key === "ArrowLeft") show(cur-1);
  else if (ev.key === "ArrowRight" || ev.key === " ") { ev.preventDefault(); show(cur+1); }
});
var tx = null;
$("lb").addEventListener("touchstart", function(ev){ tx = ev.touches[0].clientX; }, {passive:true});
$("lb").addEventListener("touchend", function(ev){ if (tx == null) return; var dx = ev.changedTouches[0].clientX - tx; if (Math.abs(dx) > 50) show(cur + (dx < 0 ? 1 : -1)); tx = null; });

function imgEl(src, alt, lazy){ return el("img",{src:src, alt:alt||"", loading: lazy===false ? null : "lazy", decoding:"async"}); }

/* ---------- highlights ---------- */
var hl = D.picks.filter(function(p){ return p.highlight; });
if (!hl.length) hl = D.picks.slice(0,3);
hl = hl.slice(0,5);
if (!hl.length) $("highlights").remove();
else {
  var hero = $("hero"); if (hl.length === 1) hero.classList.add("n1");
  hl.forEach(function(p,i){
    hero.appendChild(el("figure",{tabindex:"0", role:"button", "aria-label":p.title||p.file, onclick:function(){open(p.id);}, onkeydown:function(ev){ if(ev.key==="Enter") open(p.id); }},[
      imgEl(i===0 ? p.img : p.thumb, p.title, false),
      el("figcaption",null,[el("b",{text:p.title||""}), el("span",{text:[dtLabel(p.datetime), p.place].filter(Boolean).join("　")})])
    ]));
  });
}

/* ---------- best grid ---------- */
$("best-n").textContent = D.picks.length + " 枚";
D.picks.forEach(function(p){
  $("grid").appendChild(el("article",{cls:"card"},[
    el("button",{cls:"ph", "aria-label":"拡大: "+(p.title||p.file), onclick:function(){open(p.id);}},[imgEl(p.thumb,p.title), el("span",{cls:"rank",text:"#"+p.rank}), p.highlight ? el("span",{cls:"star",text:"★ ハイライト"}) : null]),
    el("div",{cls:"body"},[
      p.title ? el("h3",{text:p.title}) : null,
      p.comment ? el("p",{text:p.comment}) : null,
      p.tags.length ? el("div",{cls:"tags"}, p.tags.map(function(t){return el("span",{cls:"tag",text:t});})) : null,
      el("div",{cls:"meta",text:[dtLabel(p.datetime), p.place].filter(Boolean).join(" · ")}),
      (p.camera||p.exposure) ? el("div",{cls:"meta",text:[p.camera,p.exposure].filter(Boolean).join(" — ")}) : null
    ])
  ]));
});
if (!D.picks.length) $("grid").appendChild(el("p",{cls:"empty",text:"選定された写真がありません。"}));

/* ---------- timeline: day → scene ---------- */
var tlItems = D.picks.map(function(p){return {k:"photo",d:p};}).concat(D.videos.map(function(v){return {k:"video",d:v};}))
  .sort(function(a,b){ return (a.d.datetime||"") < (b.d.datetime||"") ? -1 : 1; });
var days = [], dmap = {};
tlItems.forEach(function(t){
  var dk = dayKey(t.d.datetime);
  if (!dmap[dk]) { dmap[dk] = {key:dk, dt:t.d.datetime, scenes:[], smap:{}}; days.push(dmap[dk]); }
  var day = dmap[dk], sk = t.d.scene || "_";
  if (!day.smap[sk]) { day.smap[sk] = {id:sk, items:[]}; day.scenes.push(day.smap[sk]); }
  day.smap[sk].items.push(t);
});
days.forEach(function(day){
  var box = el("div",{cls:"day"},[el("h3",{text:dayLabel(day.dt)})]);
  day.scenes.forEach(function(s){
    var m = D.scenes[s.id] || {};
    var first = s.items[0].d.datetime, last = s.items[s.items.length-1].d.datetime;
    var when = timeLabel(first) + (timeLabel(last) !== timeLabel(first) ? "〜"+timeLabel(last) : "");
    var head = [m.title, m.place].filter(Boolean).join(" — ") || "シーン";
    var strip = el("div",{cls:"strip"});
    s.items.forEach(function(t){
      strip.appendChild(el("button",{"aria-label":t.d.title||t.d.file, title:t.d.title||"", onclick:function(){open(t.d.id);}},[imgEl(t.d.thumb, t.d.title), t.k==="video" ? el("span",{cls:"dur",text:"▶ "+dur(t.d.duration)}) : null]));
    });
    box.appendChild(el("div",{cls:"scene"},[el("h4",null,[head+"　", el("small",{cls:"meta",text:when})]), m.note ? el("div",{cls:"note",text:m.note}) : null, strip]));
  });
  $("tl").appendChild(box);
});
if (!days.length) $("timeline").remove();

/* ---------- map ---------- */
var geo = ENTRIES.filter(function(e){ return e.d.gps && isFinite(e.d.gps.lat) && isFinite(e.d.gps.lon); });
$("map-n").textContent = geo.length ? geo.length+" 地点" : "";
function mapMsg(t){ var m = $("map"); m.textContent = ""; m.style.height = "auto"; m.appendChild(el("div",{cls:"map-msg",text:t})); }
function initMap(){
  if (!geo.length) return mapMsg("位置情報（GPS）付きの写真がないため、地図は表示されません。");
  if (typeof L === "undefined") return mapMsg("地図ライブラリを読み込めませんでした（オフラインの可能性があります）。");
  var map = L.map("map",{scrollWheelZoom:false});
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:19, attribution:'&copy; OpenStreetMap contributors'}).addTo(map);
  var pts = [];
  geo.forEach(function(e){
    var ll = [e.d.gps.lat, e.d.gps.lon]; pts.push(ll);
    var pop = el("div",null,[imgEl(e.d.thumb, e.d.title, false), el("div",{style:"font-weight:600;margin-top:6px",text:e.d.title || (e.kind==="video"?"動画":"#"+e.d.rank)}), el("div",{style:"font-size:12px;color:#666",text:dtLabel(e.d.datetime)})]);
    pop.querySelector("img").addEventListener("click", function(){ open(e.d.id); });
    var mk = e.kind === "video" ? L.circleMarker(ll,{radius:7,color:"#2a6fb4",fillOpacity:.8}) : L.marker(ll);
    mk.bindPopup(pop).addTo(map);
  });
  if (pts.length === 1) map.setView(pts[0], 14); else map.fitBounds(pts,{padding:[30,30], maxZoom:15});
}
function loadLeaflet(){
  var s = document.createElement("script");
  s.src = "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"; s.crossOrigin = "";
  s.onload = initMap; s.onerror = initMap; document.head.appendChild(s);
}
if (geo.length) loadLeaflet(); else initMap();

/* ---------- videos ---------- */
$("vid-n").textContent = D.videos.length ? D.videos.length+" 本" : "";
D.videos.forEach(function(v){
  var oh = safeHref(v.orig);
  $("vgrid").appendChild(el("article",{cls:"card vcard"},[
    el("button",{cls:"ph","aria-label":"拡大: "+(v.title||v.file), onclick:function(){open(v.id);}},[imgEl(v.thumb, v.title), el("span",{cls:"play",text:"▶"}), el("span",{cls:"dur-b",text:dur(v.duration)})]),
    el("div",{cls:"body"},[
      v.title ? el("h3",{text:v.title}) : null,
      v.comment ? el("p",{text:v.comment}) : null,
      el("div",{cls:"meta",text:[dtLabel(v.datetime), v.place].filter(Boolean).join(" · ")}),
      oh ? el("a",{href:oh, target:"_blank", rel:"noopener", cls:"meta", text:"元の動画を開く（"+v.file+"）"}) : null
    ])
  ]));
});
if (!D.videos.length) $("videos").remove();

/* ---------- toc + footer ---------- */
[["highlights","ハイライト"],["best","ベストショット"],["timeline","タイムライン"],["mapsec","地図"],["videos","動画"]].forEach(function(t){
  if ($(t[0])) $("toc").appendChild(el("a",{href:"#"+t[0], text:t[1]}));
});
var st = [["total","総ファイル数"],["photos","写真"],["videos","動画"],["non_photo","スクショ等を除外"],["errors","読込エラー"],["blurry","ブレ・ピンボケ判定"],["duplicates_collapsed","連写・類似を集約"],["scenes","シーン"],["shortlisted","候補（目視審査）"]];
st.forEach(function(s){ if (S[s[0]] != null) $("stats").appendChild(el("li",null,[el("b",{text:String(S[s[0]])}), s[1]])); });
$("stats").appendChild(el("li",null,[el("b",{text:String(D.picks.length)}), "採用"]));
$("foot").textContent = "photo-curator で生成（" + D.generated_at.replace("T"," ") + "）。技術的な一次選別はスクリプト、構図・光・瞬間の評価は Claude による目視審査です。";
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
