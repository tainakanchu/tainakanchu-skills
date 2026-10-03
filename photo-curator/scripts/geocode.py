# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Reverse-geocode photo locations via OpenStreetMap Nominatim (OPT-IN: sends coordinates externally).

usage: uv run geocode.py --work <workdir> [--lang ja] [--precision 3] [--max-requests 300]

* Coordinates are rounded (default 3 decimals ≈ 100 m) and de-duplicated, scene centroids
  are added, then each unique point is looked up once (1 request/second, Nominatim policy).
* Results are cached in work/geocache.json, so re-runs cost nothing.
* Writes `place` (short label such as "京都府 京都市東山区") and `place_full` into
  catalog items and scenes.json. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import load_json, save_json  # noqa: E402

UA = "photo-curator-skill/1.0 (personal photo album tool; Claude Code skill)"
URL = "https://nominatim.openstreetmap.org/reverse"
# Nominatim sometimes omits the prefecture (notably Tokyo); recover it from ISO3166-2-lvl4.
JP_PREF = ("北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 "
           "新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 奈良県 "
           "和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 熊本県 "
           "大分県 宮崎県 鹿児島県 沖縄県").split()


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def key(lat: float, lon: float, prec: int) -> str:
    return f"{round(lat, prec):.{prec}f},{round(lon, prec):.{prec}f}"


def lookup(lat: float, lon: float, lang: str, zoom: int) -> dict | None:
    q = urllib.parse.urlencode({"format": "jsonv2", "lat": f"{lat:.5f}", "lon": f"{lon:.5f}",
                                "zoom": zoom, "addressdetails": 1, "accept-language": lang})
    req = urllib.request.Request(f"{URL}?{q}", headers={"User-Agent": UA, "Accept-Language": lang})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                time.sleep(5 * (attempt + 1))
                continue
            log(f"WARN: HTTP {e.code} for {lat},{lon}")
            return None
        except Exception as e:  # noqa: BLE001
            log(f"WARN: {type(e).__name__} for {lat},{lon}: {e}")
            time.sleep(2)
    return None


def short_label(res: dict | None) -> str | None:
    if not res or "address" not in res:
        return None
    a = res["address"]
    cc = (a.get("country_code") or "").lower()
    city = a.get("city") or a.get("town") or a.get("village") or a.get("municipality") or a.get("county")
    sub = a.get("city_district") or a.get("suburb") or a.get("borough") or a.get("quarter") or a.get("neighbourhood")
    state = a.get("province") or a.get("state") or a.get("region")
    if cc == "jp":
        iso = a.get("ISO3166-2-lvl4") or ""
        if not state and iso.startswith("JP-") and iso[3:].isdigit() and 1 <= int(iso[3:]) <= 47:
            state = JP_PREF[int(iso[3:]) - 1]
        # e.g. 京都府 / 京都市 / 東山区 → "京都府 京都市東山区"
        local = (city or "") + (sub if sub and sub not in (city or "") else "")
        return " ".join(p for p in (state, local) if p) or res.get("name") or None
    parts = [p for p in (sub, city, a.get("country")) if p]
    out = []
    for p in parts:
        if p not in out:
            out.append(p)
    return ", ".join(out) or res.get("display_name")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--lang", default="ja")
    ap.add_argument("--precision", type=int, default=3, help="decimal places used to cluster coordinates (3 ≈ 100 m, 2 ≈ 1 km)")
    ap.add_argument("--zoom", type=int, default=16, help="Nominatim detail level (10=city, 14=suburb, 16=street)")
    ap.add_argument("--max-requests", type=int, default=300)
    args = ap.parse_args()

    work = args.work.absolute()
    cat = load_json(work / "catalog.json")
    if not cat:
        log("ERROR: work/catalog.json not found; run scan.py first")
        sys.exit(2)
    scenes_doc = load_json(work / "scenes.json", {"scenes": []}) or {"scenes": []}
    cache_path = work / "geocache.json"
    cache: dict = load_json(cache_path, {}) or {}
    ck = lambda k: f"{args.lang}|z{args.zoom}|{k}"  # noqa: E731

    points: dict[str, tuple[float, float]] = {}
    for it in cat["items"]:
        if it.get("gps"):
            k = key(it["gps"]["lat"], it["gps"]["lon"], args.precision)
            points.setdefault(k, (round(it["gps"]["lat"], args.precision), round(it["gps"]["lon"], args.precision)))
    for s in scenes_doc["scenes"]:
        if s.get("gps"):
            k = key(s["gps"]["lat"], s["gps"]["lon"], args.precision)
            points.setdefault(k, (round(s["gps"]["lat"], args.precision), round(s["gps"]["lon"], args.precision)))

    todo = [k for k in points if ck(k) not in cache]
    log(f"[geocode] {len(points)} unique points, {len(todo)} to look up (~{len(todo)}s)")
    if len(todo) > args.max_requests:
        log(f"WARN: limiting to {args.max_requests} requests; raise --max-requests or lower --precision")
        todo = todo[:args.max_requests]
    last = 0.0
    for n, k in enumerate(todo, 1):
        wait = 1.05 - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        last = time.time()
        lat, lon = points[k]
        res = lookup(lat, lon, args.lang, args.zoom)
        cache[ck(k)] = {"place": short_label(res), "place_full": (res or {}).get("display_name"),
                        "country_code": ((res or {}).get("address") or {}).get("country_code")} if res else None
        if n % 10 == 0 or n == len(todo):
            save_json(cache_path, cache)
            log(f"[geocode] {n}/{len(todo)}")
    save_json(cache_path, cache)

    def apply(obj):
        if not obj.get("gps"):
            return False
        hit = cache.get(ck(key(obj["gps"]["lat"], obj["gps"]["lon"], args.precision)))
        if hit and hit.get("place"):
            obj["place"] = hit["place"]
            obj["place_full"] = hit.get("place_full")
            return True
        return False

    n_items = sum(apply(it) for it in cat["items"])
    for s in scenes_doc["scenes"]:
        apply(s)
    by_scene: dict[str, list[str]] = {}
    for it in cat["items"]:
        if it.get("scene_id") and it.get("place"):
            by_scene.setdefault(it["scene_id"], []).append(it["place"])
    for s in scenes_doc["scenes"]:
        ps = by_scene.get(s["id"])
        if ps:
            s["place"] = max(set(ps), key=ps.count)  # majority of members beats the centroid
    save_json(work / "catalog.json", cat)
    if scenes_doc["scenes"]:
        save_json(work / "scenes.json", scenes_doc)
    log(f"[geocode] place set on {n_items} items, {sum(1 for s in scenes_doc['scenes'] if s.get('place'))} scenes")


if __name__ == "__main__":
    main()
