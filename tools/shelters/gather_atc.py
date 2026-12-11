#!/usr/bin/env python3
"""Build a reviewable shelter dataset from the official ATC/NPS GIS layers.

Sources (public ArcGIS FeatureServer, (c) NPS Appalachian National Scenic Trail & ATC):
  shelters:   ANST_Facilities/FeatureServer/4
  centerline: ANST_Centerline/FeatureServer/0
  elevation:  USGS Elevation Point Query Service (3DEP), feet

Mileage is the shelter's position projected onto the chained centerline, measured
from the southern end and scaled so the full centerline equals --total-miles
(the ATC official length for the target year).

Nothing here touches a database. Output is a CSV for review plus a JSON report:
  python3 tools/shelters/gather_atc.py --out tools/shelters/out
Use --cache DIR to keep the raw downloads so reruns are offline.
"""
import argparse
import csv
import difflib
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np

BASE = "https://services1.arcgis.com/fBc8EJBxQRMcHlei/ArcGIS/rest/services"
SHELTERS = BASE + "/ANST_Facilities/FeatureServer/4"
CENTERLINE = BASE + "/ANST_Centerline/FeatureServer/0"
EPQS = "https://epqs.nationalmap.gov/v1/json"
SPRINGER = (34.62676, -84.19385)  # southern terminus (lat, lon)
EARTH_MI = 3958.7613
STATES = {
    "georgia": "GA", "north carolina": "NC", "tennessee": "TN", "virginia": "VA",
    "west virginia": "WV", "maryland": "MD", "pennsylvania": "PA", "new jersey": "NJ",
    "new york": "NY", "connecticut": "CT", "massachusetts": "MA", "vermont": "VT",
    "new hampshire": "NH", "maine": "ME",
}


def get_json(url, params=None, tries=4):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "at-forecast-shelter-gather"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.load(r)
            if isinstance(data, dict) and "error" in data:
                raise RuntimeError(f"{url}: {data['error']}")
            return data
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** attempt)


def cached(cache, name, fn):
    if cache:
        path = os.path.join(cache, name)
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
    data = fn()
    if cache:
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, name), "w") as f:
            json.dump(data, f)
    return data


def query_all(layer, out_fields, geometry):
    feats, offset = [], 0
    while True:
        page = get_json(layer + "/query", {
            "where": "1=1", "outFields": out_fields, "returnGeometry": str(geometry).lower(),
            "outSR": 4326, "f": "json", "resultOffset": offset, "resultRecordCount": 1000,
            "orderByFields": "OBJECTID",
        })
        feats += page.get("features", [])
        if not page.get("exceededTransferLimit"):
            return feats
        offset += len(page.get("features", []))


def domain_lookup(meta):
    out = {}
    for f in meta.get("fields", []):
        d = f.get("domain") or {}
        if d.get("type") == "codedValue":
            out[f["name"]] = {str(c["code"]): c["name"] for c in d["codedValues"]}
    return out


def decode(attrs, domains):
    return {k: domains.get(k, {}).get(str(v), v) for k, v in attrs.items()}


# ---------- geometry ----------

def hav_mi(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = p2 - p1, np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * EARTH_MI * np.arcsin(np.sqrt(np.minimum(a, 1.0)))


def chain(parts):
    """Order and orient polyline parts into one south-to-north path.

    parts: list of (N,2) arrays of (lat, lon). Greedy nearest-endpoint walk from the
    part closest to Springer. Returns the path and a list of gaps (miles) bridged."""
    parts = [p for p in parts if len(p) >= 2]
    ends = np.array([[p[0][0], p[0][1], p[-1][0], p[-1][1]] for p in parts])
    used = np.zeros(len(parts), bool)
    d0 = hav_mi(SPRINGER[0], SPRINGER[1], ends[:, 0], ends[:, 1])
    d1 = hav_mi(SPRINGER[0], SPRINGER[1], ends[:, 2], ends[:, 3])
    i = int(np.argmin(np.minimum(d0, d1)))
    path = [parts[i] if d0[i] <= d1[i] else parts[i][::-1]]
    used[i] = True
    gaps = []
    while not used.all():
        lat, lon = path[-1][-1]
        a = hav_mi(lat, lon, ends[:, 0], ends[:, 1])
        b = hav_mi(lat, lon, ends[:, 2], ends[:, 3])
        a[used] = b[used] = np.inf
        j = int(np.argmin(np.minimum(a, b)))
        gap = float(min(a[j], b[j]))
        if gap > 5:  # remaining parts are disconnected spurs/side trails
            break
        if gap > 0.01:
            gaps.append(round(gap, 3))
        path.append(parts[j] if a[j] <= b[j] else parts[j][::-1])
        used[j] = True
    leftovers = int((~used).sum())
    return np.vstack(path), gaps, leftovers


def project(path, lat, lon):
    """Return (miles along path, offset miles) for one point."""
    lat0 = math.radians(lat)
    kx = EARTH_MI * math.cos(lat0) * math.pi / 180
    ky = EARTH_MI * math.pi / 180
    x = (path[:, 1] - lon) * kx
    y = (path[:, 0] - lat) * ky
    ax, ay, bx, by = x[:-1], y[:-1], x[1:], y[1:]
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    t = np.where(seg2 > 0, -(ax * dx + ay * dy) / np.where(seg2 > 0, seg2, 1), 0).clip(0, 1)
    px, py = ax + t * dx, ay + t * dy
    dist = np.hypot(px, py)
    k = int(np.argmin(dist))
    return k, float(t[k]), float(dist[k])


# ---------- matching ----------

def norm(name):
    n = name.lower()
    n = re.sub(r"\b(lean-?tos?|shelters?|hut|cabin|campsite|& campsite|mtn)\b", " ", n)
    n = n.replace("mountain", " ").replace("mt.", " ").replace("mt ", " ")
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


def match(new, old, max_km=1.0):
    """Greedy one-to-one match on distance, tie-broken by name similarity."""
    pairs = []
    for i, n in enumerate(new):
        for j, o in enumerate(old):
            km = float(hav_mi(n["lat"], n["lon"], o["lat"], o["lon"])) * 1.609344
            sim = difflib.SequenceMatcher(None, norm(n["name"]), norm(o["name"])).ratio()
            if km <= max_km or (sim >= 0.85 and km <= 5):
                pairs.append((km - sim, km, sim, i, j))
    pairs.sort()
    mi, mj, out = set(), set(), {}
    for _, km, sim, i, j in pairs:
        if i not in mi and j not in mj:
            mi.add(i); mj.add(j); out[i] = (j, km, sim)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--current", default="lib/import/shelters.csv", help="current Id-keyed shelter CSV")
    ap.add_argument("--total-miles", type=float, default=2198.6, help="ATC official length (2027: 2198.6)")
    ap.add_argument("--out", default="tools/shelters/out")
    ap.add_argument("--cache", default=None, help="directory for raw downloads (reruns offline)")
    ap.add_argument("--no-elevation", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    smeta = cached(args.cache, "shelters_meta.json", lambda: get_json(SHELTERS, {"f": "json"}))
    raw_s = cached(args.cache, "shelters.json", lambda: query_all(SHELTERS, "*", True))
    cmeta = cached(args.cache, "centerline_meta.json", lambda: get_json(CENTERLINE, {"f": "json"}))
    raw_c = cached(args.cache, "centerline.json", lambda: query_all(CENTERLINE, "OBJECTID,Status,Name,Shape__Length", True))
    sdom, cdom = domain_lookup(smeta), domain_lookup(cmeta)

    # centerline
    statuses = {}
    parts = []
    for f in raw_c:
        a = decode(f["attributes"], cdom)
        statuses[str(a.get("Status"))] = statuses.get(str(a.get("Status")), 0) + 1
        for p in f.get("geometry", {}).get("paths", []):
            parts.append(np.array([[pt[1], pt[0]] for pt in p], float))
    path, gaps, leftovers = chain(parts)
    seglen = hav_mi(path[:-1, 0], path[:-1, 1], path[1:, 0], path[1:, 1])
    cum = np.concatenate([[0.0], np.cumsum(seglen)])
    raw_total = float(cum[-1])
    scale = args.total_miles / raw_total

    # shelters
    shelters = []
    for f in raw_s:
        a = decode(f["attributes"], sdom)
        g = f.get("geometry") or {}
        lat, lon = g.get("y"), g.get("x")
        if lat is None:
            lat, lon = float(a["Latitude"]), float(a["Longitude"])
        k, t, off = project(path, lat, lon)
        raw_mi = cum[k] + t * seglen[k]
        state = STATES.get(str(a.get("State", "")).strip().lower(), a.get("State"))
        shelters.append({
            "name": (a.get("Name") or "").strip(), "lat": round(lat, 6), "lon": round(lon, 6),
            "state": state, "status": a.get("Status"), "club": a.get("Trail_Club"),
            "mileage": round(raw_mi * scale, 1), "offset_mi": round(off, 3),
            "global_id": a.get("GlobalID"), "edit_date": a.get("Edit_Date"),
        })
    shelters.sort(key=lambda s: s["mileage"])

    # elevation
    if not args.no_elevation:
        elev_cache = cached(args.cache, "elevation.json", lambda: {})
        todo = sorted({f"{s['lat']},{s['lon']}" for s in shelters} - set(elev_cache))

        def fetch(key):
            lat, lon = key.split(",")
            try:
                return key, get_json(EPQS, {"x": lon, "y": lat, "units": "Feet", "wkid": 4326}).get("value")
            except Exception as e:  # leave blank for review rather than abort
                print("elevation failed", key, e, file=sys.stderr)
                return key, None

        # EPQS takes several seconds per point, so query in parallel.
        with ThreadPoolExecutor(max_workers=8) as pool:
            for key, v in pool.map(fetch, todo):
                if v is not None:
                    elev_cache[key] = v
        for s in shelters:
            v = elev_cache.get(f"{s['lat']},{s['lon']}")
            try:
                s["elevation"] = round(float(v)) if float(v) > -1000 else None
            except (TypeError, ValueError):
                s["elevation"] = None
        if args.cache:
            with open(os.path.join(args.cache, "elevation.json"), "w") as f:
                json.dump(elev_cache, f)

    # match against current data
    with open(args.current) as f:
        old = [{"id": int(r["Id"]), "name": r["Name"], "mileage": float(r["Mileage"]),
                "elevation": r["Elevation"], "lat": float(r["Latt"]), "lon": float(r["Long"]),
                "state": r["State"]} for r in csv.DictReader(f)]
    m = match(shelters, old)
    matched_old = {j for j, _, _ in m.values()}

    rows = []
    for i, s in enumerate(shelters):
        o = old[m[i][0]] if i in m else None
        rows.append({
            "Id": o["id"] if o else "", "Name": s["name"], "Mileage": s["mileage"],
            "Elevation": s.get("elevation", ""), "Latt": s["lat"], "Long": s["lon"], "State": s["state"],
            "change": "matched" if o else "added",
            "old_name": o["name"] if o else "", "old_mileage": o["mileage"] if o else "",
            "mileage_delta": round(s["mileage"] - o["mileage"], 1) if o else "",
            "old_elevation": o["elevation"] if o else "",
            "moved_m": round(m[i][1] * 1000) if o else "",
            "name_similarity": round(m[i][2], 2) if o else "",
            "trail_offset_m": round(s["offset_mi"] * 1609.344),
            "atc_status": s["status"], "trail_club": s["club"], "atc_global_id": s["global_id"],
        })
    for j, o in enumerate(old):
        if j not in matched_old:
            rows.append({"Id": o["id"], "Name": "", "Mileage": "", "Elevation": "", "Latt": "",
                         "Long": "", "State": o["state"], "change": "removed", "old_name": o["name"],
                         "old_mileage": o["mileage"], "old_elevation": o["elevation"]})

    fields = ["Id", "Name", "Mileage", "Elevation", "Latt", "Long", "State", "change", "old_name",
              "old_mileage", "mileage_delta", "old_elevation", "moved_m", "name_similarity",
              "trail_offset_m", "atc_status", "trail_club", "atc_global_id"]
    out_csv = os.path.join(args.out, "shelters_review.csv")
    with open(out_csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    report = {
        "atc_shelters": len(shelters), "current_shelters": len(old),
        "matched": len(m), "added": len(shelters) - len(m), "removed": len(old) - len(matched_old),
        "centerline_features": len(raw_c), "centerline_statuses": statuses,
        "centerline_raw_miles": round(raw_total, 2), "scale_to_official": round(scale, 5),
        "official_miles": args.total_miles, "chain_gaps_mi": gaps, "unchained_parts": leftovers,
        "far_from_trail_over_400m": [r["Name"] for r in rows if r.get("trail_offset_m", 0) and r["trail_offset_m"] > 400],
    }
    with open(os.path.join(args.out, "report.json"), "w") as f:
        json.dump(report, f, indent=2)
    print(json.dumps(report, indent=2))
    print("wrote", out_csv)


if __name__ == "__main__":
    sys.exit(main())
