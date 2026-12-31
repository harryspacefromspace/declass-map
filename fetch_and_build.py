#!/usr/bin/env python3
"""
fetch_and_build.py — queries USGS M2M for all downloadable declassified scenes
and builds a self-contained index.html map with dataset, satellite type, and
date range filters. Filters start OFF (additive model — click to show).
"""

import os
import re
import json
import time
import sqlite3
import requests
from datetime import datetime

M2M_URL = "https://m2m.cr.usgs.gov/api/api/json/stable/"

DATASETS = {
    "corona2":    "5e839feb64cee663",
    "declassii":  "5e839ff8ba6eead0",
    "declassiii": "5e7c41f38f5a8fa1",
}

DATASET_LABELS = {
    "corona2":    "Declass I — CORONA/ARGON/LANYARD",
    "declassii":  "Declass II — GAMBIT/HEXAGON",
    "declassiii": "Declass III — HEXAGON",
}

DATASET_COLORS = {
    "corona2":    "#00ff88",
    "declassii":  "#00aaff",
    "declassiii": "#ff9900",
}

# Hash IDs needed for EarthExplorer metadata URLs
DATASET_IDS = {
    "corona2":    "5e839febdccb64b3",
    "declassii":  "5e839ff7d71d4811",
    "declassiii": "5e7c41f3ffaaf662",
}

# KH-6 (LANYARD) flew three missions; get_satellite_type maps 8001–8003 to KH-6.
# Used to pull unscanned LANYARD frames out of the large corona2 dataset.
LANYARD_MISSIONS = ["8001", "8002", "8003"]

# Mission numbers per satellite, mirroring the ranges in get_satellite_type().
# A whole dataset is too big to pull inside one run with full metadata, but a
# single satellite is a bounded, meaningful chunk — and one that maps onto a
# server-side mission filter, so USGS does the narrowing rather than us.
# Ranges are enumerated in full; missions that never flew simply return nothing.
SATELLITE_MISSIONS = {
    "KH-1":           ("corona2", ["9009"]),
    "KH-2":           ("corona2", ["9013", "9017", "9019"]),
    "KH-3":           ("corona2", ["9022", "9023", "9025", "9028", "9029"]),
    "KH-4":           ("corona2", [str(n) for n in range(9031, 9063)]),
    "KH-4A":          ("corona2", [str(n) for n in range(1001, 1053)]),
    "KH-4B":          ("corona2", [str(n) for n in range(1101, 1118)]),
    "KH-6 (LANYARD)": ("corona2", LANYARD_MISSIONS),
    # Asking USGS for the whole of Declass III in one search times out (a single
    # request exceeds the per-request cap), so HEXAGON is pulled mission by mission.
    "KH-9 (HEXAGON)": ("declassiii", [str(n) for n in range(1201, 1221)]),
}
PER_MISSION_DATASETS = {"declassiii"}

# Satellite display order
SAT_ORDER = [
    "KH-1", "KH-2", "KH-3", "KH-4", "KH-4A", "KH-4B",
    "KH-5 (ARGON)", "KH-6 (LANYARD)",
    "KH-7 (GAMBIT)",
    "KH-9 Mapping Camera",   # declassii panoramic mapping missions
    "KH-9 (HEXAGON)",        # declassiii panoramic
    "Unknown",
]


# ---------------------------------------------------------------------------
# Satellite type logic
# ---------------------------------------------------------------------------

def get_satellite_type(mission, dataset):
    if not mission:
        return "Unknown"

    mission_str = mission.split("-")[0] if "-" in mission else mission
    is_argon = mission_str.endswith("A")
    if is_argon:
        mission_str = mission_str[:-1]

    try:
        n = int(mission_str)
    except ValueError:
        return "Unknown"

    if dataset == "corona2":
        if is_argon:             return "KH-5 (ARGON)"
        if 8001 <= n <= 8003:    return "KH-6 (LANYARD)"
        if n == 9009:            return "KH-1"
        if n in (9013, 9017, 9019):                      return "KH-2"
        if n in (9022, 9023, 9025, 9028, 9029):          return "KH-3"
        if 9031 <= n <= 9062:    return "KH-4"   # 9031-9032,9035,9037-9062 etc
        if 1001 <= n <= 1052:    return "KH-4A"
        if 1101 <= n <= 1117:    return "KH-4B"

    elif dataset == "declassii":
        if 1200 <= n <= 1299:    return "KH-9 Mapping Camera"
        return "KH-7 (GAMBIT)"   # default for declassii

    elif dataset == "declassiii":
        return "KH-9 (HEXAGON)"

    return "Unknown"


def mission_sort_key(m):
    """Sort key for mission numbers, which may carry a letter suffix (e.g. ARGON '9066A')."""
    match = re.match(r'(\d+)', m)
    return (int(match.group(1)) if match else 0, m)


# Properties the map can rebuild client-side, so they are not worth storing
# 107k times in the served file (~26% of it). See slim_features().
DERIVED_PROPS = ("datasetLabel", "color", "earthExplorerUrl", "year")


def feat_year(props):
    """Acquisition year, derived from acquisitionDate."""
    y = (props.get("acquisitionDate") or "")[:4]
    return int(y) if y.isdigit() else None


def slim_features(features):
    """Strip derivable properties from features (idempotent; handles legacy data)."""
    removed = 0
    for f in features:
        p = f.get("properties")
        if not p:
            continue
        for k in DERIVED_PROPS:
            if k in p:
                del p[k]
                removed += 1
    if removed:
        print(f"  Slimmed {removed:,} derivable properties from {len(features):,} features")


def get_mission_from_scene(scene):
    for item in scene.get("metadata", []):
        if item.get("fieldName") == "Mission":
            return item.get("value")
    return None


# ---------------------------------------------------------------------------
# M2M helpers
# ---------------------------------------------------------------------------

def login(username, token):
    resp = requests.post(
        M2M_URL + "login-token",
        json={"username": username, "token": token},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("errorCode"):
        raise RuntimeError(f"Login failed: {data['errorMessage']}")
    print("  Logged in to M2M API")
    return data["data"]


def logout(api_key):
    try:
        requests.post(M2M_URL + "logout", headers={"X-Auth-Token": api_key}, timeout=10)
    except Exception:
        pass
    print("  Logged out")


# 10000 is allowed but unreliable — USGS truncates responses that large
# ("Response ended prematurely"). Smaller batches complete far more often.
SCENE_BATCH = 2000
# Per-request hard wall-clock cap. requests' `timeout` is only a per-read gap,
# so a trickling response never trips it (a single call once ran 56 minutes).
REQUEST_HARD_CAP = 150


class SceneSearchError(Exception):
    """Raised when a scene-search can't be completed within its retries/deadline."""


def _post_json_bounded(url, payload, headers, hard_timeout):
    """POST and return parsed JSON, enforcing a hard total-time cap on the whole
    request. Streams the body so a slow/trickling response is abandoned instead
    of hanging until the CI job is killed."""
    deadline = time.time() + hard_timeout
    resp = requests.post(url, json=payload, headers=headers,
                         timeout=(30, 60), stream=True)
    try:
        resp.raise_for_status()
        chunks = []
        for chunk in resp.iter_content(chunk_size=65536):
            if time.time() > deadline:
                raise SceneSearchError(f"request exceeded {hard_timeout}s hard cap")
            chunks.append(chunk)
    finally:
        resp.close()
    return json.loads(b"".join(chunks))


def _m2m(api_key, endpoint, payload, deadline, retries=4):
    """One M2M API call with retries and an overall fetch deadline (epoch
    seconds). Raises SceneSearchError on deadline or repeated transient failure;
    a genuine API errorCode is raised immediately (not retried). Returns the
    endpoint's `data` payload (a dict for scene-search, a list for
    dataset-filters, etc.)."""
    headers = {"X-Auth-Token": api_key}
    for attempt in range(retries):
        remaining = deadline - time.time()
        if remaining <= 0:
            raise SceneSearchError("fetch deadline reached")
        try:
            data = _post_json_bounded(
                M2M_URL + endpoint, payload, headers,
                hard_timeout=min(remaining, REQUEST_HARD_CAP))
        except (requests.exceptions.RequestException, SceneSearchError, ValueError) as e:
            if attempt == retries - 1 or time.time() >= deadline:
                raise SceneSearchError(f"{endpoint} failed after {attempt+1} tr{'y' if attempt==0 else 'ies'}: {e}")
            wait = min(2 ** attempt, 10)
            print(f"    transient {endpoint} error (attempt {attempt+1}/{retries}), retry in {wait}s: {e}")
            time.sleep(wait)
            continue
        if data.get("errorCode"):
            raise SceneSearchError(f"API error: {data['errorMessage']}")
        return data.get("data")
    raise SceneSearchError(f"{endpoint}: retries exhausted")


def _scene_search(api_key, payload, deadline, retries=4):
    """scene-search wrapper returning the results dict ({} if absent)."""
    return _m2m(api_key, "scene-search", payload, deadline, retries) or {}


def get_metadata_filter_id(api_key, dataset, field_terms, deadline):
    """Discover the metadata filterId whose field label contains any of
    field_terms (case-insensitive substring), so we can filter a scene-search
    server-side. Logs the available labels and returns None if nothing matches,
    so the run log tells us what the field is actually called."""
    data = _m2m(api_key, "dataset-filters", {"datasetName": dataset}, deadline)
    filters = data or []
    terms = [t.lower() for t in field_terms]
    labels = []
    for filt in filters:
        label = (filt.get("fieldLabel") or "").strip()
        labels.append(label)
        if any(t in label.lower() for t in terms):
            print(f"    matched {dataset} filter '{label}' (id {filt.get('id')})")
            return filt.get("id")
    print(f"    no {field_terms} filter for {dataset}; available fields: {labels}")
    return None


def search_available(api_key, dataset, filter_id, deadline):
    all_scenes = []
    starting   = 1
    while True:
        data = _scene_search(api_key, {
            "datasetName":    dataset,
            "maxResults":     SCENE_BATCH,
            "startingNumber": starting,
            "metadataType":   "full",
            "sceneFilter": {
                "metadataFilter": {
                    "filterType": "value",
                    "filterId":   filter_id,
                    "value":      "Y",
                }
            },
        }, deadline)

        scenes = data.get("results", [])
        if not scenes:
            break
        all_scenes.extend(scenes)
        print(f"    {len(all_scenes):,} scenes retrieved...")
        if len(scenes) < SCENE_BATCH:
            break
        starting += SCENE_BATCH
        time.sleep(0.3)

    return all_scenes


def search_all(api_key, dataset, deadline):
    """Fetch ALL scenes for a dataset regardless of scan/availability status."""
    all_scenes = []
    starting   = 1
    while True:
        data = _scene_search(api_key, {
            "datasetName":    dataset,
            "maxResults":     SCENE_BATCH,
            "startingNumber": starting,
            "metadataType":   "full",
        }, deadline)

        scenes = data.get("results", [])
        if not scenes:
            break
        all_scenes.extend(scenes)
        print(f"    {len(all_scenes):,} scenes retrieved...")
        if len(scenes) < SCENE_BATCH:
            break
        starting += SCENE_BATCH
        time.sleep(0.3)

    return all_scenes


def search_by_missions(api_key, dataset, mission_filter_id, missions, deadline):
    """Fetch all scenes for the given mission values (server-side metadata
    filter), regardless of scan/availability status. Used to pull a small
    subset out of a large dataset — e.g. KH-6 (LANYARD) from corona2."""
    child = [{"filterType": "value", "filterId": mission_filter_id, "value": m}
             for m in missions]
    metadata_filter = (child[0] if len(child) == 1
                       else {"filterType": "or", "childFilters": child})

    all_scenes = []
    starting   = 1
    while True:
        data = _scene_search(api_key, {
            "datasetName":    dataset,
            "maxResults":     SCENE_BATCH,
            "startingNumber": starting,
            "metadataType":   "full",
            "sceneFilter":    {"metadataFilter": metadata_filter},
        }, deadline)

        scenes = data.get("results", [])
        if not scenes:
            break
        all_scenes.extend(scenes)
        print(f"    {len(all_scenes):,} scenes retrieved...")
        if len(scenes) < SCENE_BATCH:
            break
        starting += SCENE_BATCH
        time.sleep(0.3)

    return all_scenes


# ---------------------------------------------------------------------------
# GeoJSON conversion
# ---------------------------------------------------------------------------

CORONA_CAMERA_LABELS = {
    'DF': 'Forward', 'DA': 'Aft', 'DV': 'Vertical',
    'AF': 'Forward', 'AA': 'Aft', 'AV': 'Vertical',
    'MF': 'Forward', 'MA': 'Aft',
    'MC': 'Mapping',
}
HEXAGON_CAMERA_LABELS = {'F': 'Forward', 'A': 'Aft'}
DECLASSII_CAMERA_LABELS = {'H': 'GAMBIT', 'L': 'Mapping'}

def get_camera_from_entity(entity_id, dataset):
    import re
    if dataset == "corona2":
        # ARGON format: DS09066A001MC037 (KH-5)
        m = re.match(r'DS\d{5}A\d{3}([A-Z]{2})', entity_id)
        if not m:
            # Zero-padded format: DS009031001DF... (KH-1/2/3/4/6)
            m = re.match(r'DS\d{6}\d{3}([A-Z]{2})', entity_id)
        if not m:
            # Short format: DS1052-2231DA... (KH-4A/KH-4B)
            m = re.match(r'DS\d{4}-\d{4}([A-Z]{2})', entity_id)
        if m:
            return CORONA_CAMERA_LABELS.get(m.group(1), m.group(1))
    elif dataset == "declassii":
        # Hyphenated Mapping Camera format: DZB1216-500523L001001
        # (DZC is the same layout — ~263 scenes went unlabelled while this
        #  only matched DZB, leaving them with no camera or mission)
        m = re.match(r'DZ[BC]\d{4}-\d{6}([A-Z])\d{6}', entity_id)
        if not m:
            # Non-hyphenated GAMBIT format: DZB00403800118H006001
            m = re.match(r'DZ[BC]\d{11}([A-Z])\d{6}', entity_id)
        if m:
            return DECLASSII_CAMERA_LABELS.get(m.group(1), m.group(1))
    elif dataset == "declassiii":
        m = re.match(r'D3C\d+-\d+([AF])', entity_id)
        if m:
            return HEXAGON_CAMERA_LABELS.get(m.group(1), m.group(1))
    return None

def get_mission_from_entity(entity_id, dataset):
    import re
    if dataset == "corona2":
        # ARGON format: DS09066A001MC037 → "9066A" (KH-5)
        m = re.match(r'DS(\d{5})A\d{3}', entity_id)
        if m:
            return str(int(m.group(1))) + "A"
        # Zero-padded format: DS009031... → "9031" (KH-1/2/3/4/6)
        m = re.match(r'DS(\d{6})', entity_id)
        if m:
            return str(int(m.group(1)))
        # Short format: DS1052-... → "1052" (KH-4A/KH-4B)
        m = re.match(r'DS(\d{4})-', entity_id)
        if m:
            return str(int(m.group(1)))
    elif dataset == "declassii":
        # Hyphenated: DZB1216-500523L001001 -> 1216
        m = re.match(r'DZ[BC](\d+)-', entity_id)
        if m: return m.group(1)
        # Non-hyphenated GAMBIT: DZB00403800118H006001 -> 4038. Without this
        # 17,609 scenes had no mission at all, and dropping full metadata would
        # have cost them their satellite type too.
        m = re.match(r'DZ[BC](\d{6})\d{5}[A-Z]\d{6}$', entity_id)
        if m: return str(int(m.group(1)))
    elif dataset == "declassiii":
        m = re.match(r'D3C(\d+)-', entity_id)
        if m: return m.group(1)
    return None


def scene_to_feature(scene, dataset):
    # Prefer spatialCoverage (actual footprint polygon) over spatialBounds (bbox)
    geom = scene.get("spatialCoverage") or scene.get("spatialFootprint") or scene.get("spatialBounds")
    if not geom or not isinstance(geom, dict) or "type" not in geom:
        return None

    entity_id = scene.get("entityId", "")

    acq = ""
    tc = scene.get("temporalCoverage")
    if isinstance(tc, dict):
        acq = tc.get("startDate", "")
    if not acq:
        acq = scene.get("acquisitionDate", "")

    # Prefer full-resolution browsePath over thumbnailPath
    browse_url = ""
    browse = scene.get("browse")
    if browse and isinstance(browse, list):
        browse_url = browse[0].get("browsePath") or browse[0].get("thumbnailPath", "")

    mission  = get_mission_from_scene(scene) or get_mission_from_entity(entity_id, dataset)
    sat_type = get_satellite_type(mission, dataset)
    camera   = get_camera_from_entity(entity_id, dataset)
    mission_num = get_mission_from_entity(entity_id, dataset)

    # NB: datasetLabel / color / earthExplorerUrl / year are intentionally NOT
    # stored — the map rebuilds them from `dataset`, `entityId` and
    # `acquisitionDate`. See DERIVED_PROPS / slim_features().
    return {
        "type": "Feature",
        "geometry": geom,
        "properties": {
            "entityId":        entity_id,
            "dataset":         dataset,
            "displayId":       scene.get("displayId", ""),
            "acquisitionDate": acq,
            "satellite":       sat_type,
            "mission":         mission_num,
            "camera":          camera,
            "browse":          browse_url,
            "scanned":         True,
            "publishDate":     (scene.get("publishDate", "").split(" ")[0]
                                if scene.get("publishDate") else ""),
            "firstSeenAvailable": "",
        },
    }


def scene_to_feature_unscanned(scene, dataset, scanned_ids):
    """Convert a scene to a GeoJSON feature, marking it as unscanned if not in scanned_ids."""
    f = scene_to_feature(scene, dataset)
    if f is None:
        return None
    entity_id = f["properties"]["entityId"]
    if entity_id in scanned_ids:
        return None  # Already included as a scanned feature
    f["properties"]["scanned"] = False
    return f


# ---------------------------------------------------------------------------
# Download-cart script template
# ---------------------------------------------------------------------------
# Emitted by the in-page cart. Kept as a plain string (NOT run through the
# build_html f-string) so its many braces need no escaping; the browser fills
# __SCENES__ / __GENERATED__ by simple text replacement. Stdlib-only so users
# don't need to pip-install anything.
DOWNLOAD_SCRIPT = r'''#!/usr/bin/env python3
"""
Download declassified satellite scenes from USGS EarthExplorer (M2M API).
Generated by the Declassified Satellite Map on __GENERATED__.

Setup:
  1. Create a free USGS account and request M2M access:
       https://ers.cr.usgs.gov/
  2. Generate an Application Token (Profile > Application Tokens).
  3. Run this script:
       python download_declass_scenes.py
     Credentials are read from the M2M_USERNAME / M2M_TOKEN environment
     variables if set, otherwise you'll be prompted.

Each scene gets its own folder under ./declass_downloads/ holding the image
(unzipped) and, unless switched off below, metadata.json/.txt, a preview image
and a footprint overlay (KML/KMZ) you can open in Google Earth.

Safe to stop and re-run: finished scenes are skipped, and scenes USGS is still
preparing are listed in still_queued_ids.txt. Uses only the Python standard
library.
"""
import os, re, sys, json, time, getpass, zipfile, urllib.parse, urllib.request, urllib.error

API    = "https://m2m.cr.usgs.gov/api/api/json/stable/"
OUTDIR = "declass_downloads"
LABEL  = "declass_map_queue"

EXTRAS           = __EXTRAS__    # metadata.json/.txt, preview image, footprint overlay per scene
EXTRACT          = __EXTRACT__   # unzip each downloaded product in place
WAIT_FOR_STAGING = True          # keep checking for scenes USGS is still preparing
RETRY_INTERVAL   = 120           # seconds between those checks
MAX_RETRIES      = 15

# Scenes in the download queue:
SCENES = __SCENES__


def api(endpoint, payload, token=None):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(API + endpoint, data=data)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-Auth-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        sys.exit("HTTP %s calling %s: %s" % (e.code, endpoint, e.read().decode(errors="replace")[:300]))
    if body.get("errorCode"):
        sys.exit("API error on %s: %s" % (endpoint, body.get("errorMessage")))
    return body.get("data")


def batches(items, n=250):
    for i in range(0, len(items), n):
        yield items[i:i + n]


# -- files ------------------------------------------------------------------

CD_NAME = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', re.IGNORECASE)


def filename_for(headers, url, eid):
    """Prefer the server's filename: signed URLs often have no real extension."""
    m = CD_NAME.search(headers.get("Content-Disposition", "") or "")
    if m:
        name = urllib.parse.unquote(m.group(1).strip())
        if name:
            return os.path.basename(name)
    tail = os.path.basename(url.split("?")[0])
    return tail if "." in tail else eid + ".zip"


def fetch(url, folder, eid=None, name=None, retries=4):
    """Download url into folder with retries. Returns the saved path or None."""
    os.makedirs(folder, exist_ok=True)
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                fname = name or filename_for(r.headers, url, eid or "scene")
                out = os.path.join(folder, fname)
                if os.path.exists(out) and os.path.getsize(out) > 0:
                    return out
                tmp = out + ".part"
                with open(tmp, "wb") as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                os.replace(tmp, out)
                return out
        except Exception as e:
            if attempt == retries:
                print("    failed (%s): %s" % (eid or name, e))
            else:
                time.sleep(3 * attempt)
    return None


def unzip(path, dest):
    try:
        with zipfile.ZipFile(path) as zf:
            zf.extractall(dest)
            return len(zf.namelist())
    except zipfile.BadZipFile:
        return 0


def kml_for(eid, browse_url, geometry):
    """Fallback overlay: drape the preview over the footprint with gx:LatLonQuad,
    which copes with the skewed strips a plain LatLonBox would distort."""
    ring = None
    if geometry and geometry.get("type") == "Polygon":
        ring = geometry["coordinates"][0]
    quad = ""
    if ring and len(ring) >= 4:
        quad = "<gx:LatLonQuad><coordinates>%s</coordinates></gx:LatLonQuad>" % " ".join(
            "%s,%s,0" % (lon, lat) for lon, lat in ring[:4])
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">\n'
            '  <GroundOverlay>\n    <name>%s</name>\n    <Icon><href>%s</href></Icon>\n    %s\n'
            '  </GroundOverlay>\n</kml>\n' % (eid, browse_url, quad))


def save_extras(folder, rec):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "metadata.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=2, default=str)
    fields = [(m.get("fieldName"), m.get("value")) for m in (rec.get("metadata") or [])]
    lines = ["Entity ID: %s" % rec.get("entityId", ""), "Display ID: %s" % rec.get("displayId", ""),
             "Publish Date: %s" % rec.get("publishDate", ""), ""] + ["%s: %s" % kv for kv in fields]
    with open(os.path.join(folder, "metadata.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    browse = overlay = None
    for b in rec.get("browse") or []:
        browse, overlay = b.get("browsePath"), b.get("overlayPath")
        if browse or overlay:
            break
    if browse:
        ext = os.path.splitext(browse.split("?")[0])[1] or ".jpg"
        fetch(browse, folder, name="preview" + ext, retries=3)
    if overlay:
        ext = os.path.splitext(overlay.split("?")[0])[1] or ".kmz"
        fetch(overlay, folder, name="overlay" + ext, retries=3)
    elif browse:
        with open(os.path.join(folder, "overlay.kml"), "w", encoding="utf-8") as f:
            f.write(kml_for(rec.get("entityId", ""), browse, rec.get("spatialCoverage")))


# -- main -------------------------------------------------------------------

def main():
    if not SCENES:
        print("Queue is empty - nothing to download.")
        return
    user  = os.environ.get("M2M_USERNAME") or input("USGS username: ").strip()
    token = os.environ.get("M2M_TOKEN") or getpass.getpass("M2M application token: ").strip()

    todo = [s for s in SCENES
            if not os.path.exists(os.path.join(OUTDIR, s["entityId"], ".done"))]
    skipped = len(SCENES) - len(todo)
    if skipped:
        print("%d scene(s) already downloaded - skipping." % skipped)
    if not todo:
        print("Nothing left to do.")
        return

    print("Logging in as %s ..." % user)
    api_key = api("login-token", {"username": user, "token": token})
    try:
        by_ds = {}
        for s in todo:
            by_ds.setdefault(s["dataset"], []).append(s["entityId"])

        downloads, unavailable, ds_of = [], [], {}
        for ds, eids in by_ds.items():
            print("Checking %d scene(s) in %s ..." % (len(eids), ds))
            best = {}
            for chunk in batches(eids):
                for o in api("download-options", {"datasetName": ds, "entityIds": chunk}, api_key) or []:
                    eid = o.get("entityId")
                    if not o.get("available"):
                        continue
                    is_bundle = "bundle" in (o.get("productName", "").lower())
                    if eid not in best or (is_bundle and not best[eid][1]):
                        best[eid] = (o, is_bundle)
                time.sleep(0.2)
            for eid in eids:
                ds_of[eid] = ds
                if eid in best:
                    downloads.append({"entityId": eid, "productId": best[eid][0]["id"]})
                else:
                    unavailable.append(eid)
        if unavailable:
            print("  %d scene(s) have no downloadable product (not scanned yet, or needs "
                  "ordering on EarthExplorer): %s" % (len(unavailable), ", ".join(unavailable[:20])
                                                      + (" ..." if len(unavailable) > 20 else "")))
        if not downloads:
            print("None of the queued scenes have a downloadable product right now.")
            return

        records = {}
        if EXTRAS:
            print("Fetching metadata, previews and footprints ...")
            for ds in by_ds:
                ok_ids = [d["entityId"] for d in downloads if ds_of.get(d["entityId"]) == ds]
                for chunk in batches(ok_ids):
                    try:
                        for rec in api("scene-metadata-list", {"datasetName": ds, "entityIds": chunk,
                                                              "metadataType": "full"}, api_key) or []:
                            records[rec.get("entityId")] = rec
                    except SystemExit:
                        print("  metadata unavailable for a batch - continuing without it")
                    time.sleep(0.2)

        print("Requesting %d download(s) ..." % len(downloads))
        ready, pending = {}, []
        for chunk in batches(downloads):
            req = api("download-request", {"downloads": chunk, "label": LABEL}, api_key) or {}
            for d in req.get("availableDownloads") or []:
                if d.get("url"):
                    ready[d["entityId"]] = d["url"]
            for d in (req.get("preparingDownloads") or []) + (req.get("queuedDownloads") or []):
                pending.append(d["entityId"])
            time.sleep(0.2)
        pending = [e for e in dict.fromkeys(pending) if e not in ready]

        tries = 0
        while pending and WAIT_FOR_STAGING and tries < MAX_RETRIES:
            tries += 1
            print("%d scene(s) still being prepared by USGS. Checking again in %ds (%d/%d) ..."
                  % (len(pending), RETRY_INTERVAL, tries, MAX_RETRIES))
            time.sleep(RETRY_INTERVAL)
            ret = api("download-retrieve", {"label": LABEL}, api_key) or {}
            for d in ret.get("available") or []:
                if d.get("url") and d.get("entityId") in pending:
                    ready[d["entityId"]] = d["url"]
            pending = [e for e in pending if e not in ready]

        os.makedirs(OUTDIR, exist_ok=True)
        if pending:
            with open(os.path.join(OUTDIR, "still_queued_ids.txt"), "w") as f:
                f.write("\n".join(pending))
            print("%d scene(s) not ready yet - saved to %s/still_queued_ids.txt. Re-run later."
                  % (len(pending), OUTDIR))

        print("Downloading %d scene(s) to ./%s/ (one folder each) ..." % (len(ready), OUTDIR))
        ok = failed = 0
        for i, (eid, url) in enumerate(ready.items(), 1):
            folder = os.path.join(OUTDIR, eid)
            print("  [%d/%d] %s" % (i, len(ready), eid))
            path = fetch(url, folder, eid)
            if not path:
                failed += 1
                continue
            if EXTRACT and path.lower().endswith(".zip"):
                unzip(path, folder)
            if EXTRAS and eid in records:
                save_extras(folder, records[eid])
            open(os.path.join(folder, ".done"), "w").close()
            ok += 1

        print("Done. %d downloaded, %d failed, %d unavailable, %d still being prepared."
              % (ok, failed, len(unavailable), len(pending)))
    finally:
        try:
            api("logout", {}, api_key)
        except Exception:
            pass


if __name__ == "__main__":
    main()
'''


# ---------------------------------------------------------------------------
# HTML builder
# ---------------------------------------------------------------------------

def build_html(geojson):
    import re as _re, collections as _col
    # Scene features are served from an external file (DATA_URL) so index.html
    # stays small; only lightweight derived data is embedded below.
    generated      = geojson["metadata"]["generated"]
    total          = geojson["metadata"]["total"]
    counts         = geojson["metadata"]["counts"]
    year_min       = geojson["metadata"]["year_min"]
    year_max       = geojson["metadata"]["year_max"]
    sat_types      = geojson["metadata"]["sat_types"]
    ds_colors_json = json.dumps(DATASET_COLORS)
    ds_labels_json = json.dumps(DATASET_LABELS)
    ds_ee_json     = json.dumps(DATASET_IDS)
    dl_script_json = json.dumps(DOWNLOAD_SCRIPT)

    # Build mission lists, camera sets, and year counts from features
    missions_by_ds = _col.defaultdict(dict)   # {dataset: {mission: count}}
    cameras_by_ds  = _col.defaultdict(set)    # {dataset: {camera_label}}
    year_counts     = _col.defaultdict(int)   # {year: count}
    date_min = date_max = ""
    avail_seed = ""   # earliest firstSeenAvailable = the monitoring backfill date
    for feat in geojson["features"]:
        p = feat["properties"]
        ds  = p.get("dataset", "")
        m   = p.get("mission")
        cam = p.get("camera")
        acq = p.get("acquisitionDate", "")[:10]
        yr  = feat_year(p)
        fsa = p.get("firstSeenAvailable", "")
        if m:
            missions_by_ds[ds][m] = missions_by_ds[ds].get(m, 0) + 1
        if cam:
            cameras_by_ds[ds].add(cam)
        if yr:
            year_counts[yr] += 1
        if acq:
            if not date_min or acq < date_min: date_min = acq
            if not date_max or acq > date_max: date_max = acq
        if fsa and (not avail_seed or fsa < avail_seed):
            avail_seed = fsa

    year_counts_json = json.dumps({str(y): year_counts[y]
                                   for y in range(year_min, year_max + 1)})

    # Build mission checklist HTML per dataset
    DS_ORDER = ["corona2", "declassii", "declassiii"]
    DS_SHORT = {"corona2": "CORONA", "declassii": "GAMBIT", "declassiii": "HEXAGON"}
    mission_sections_html = ""
    missions_json = {}
    for ds in DS_ORDER:
        ms = missions_by_ds.get(ds, {})
        if not ms:
            continue
        missions_json[ds] = sorted(ms.keys(), key=mission_sort_key)
        items = "".join(
            f'<label class="ms-item"><input type="checkbox" class="ms-chk" data-ds="{ds}" value="{m}" checked>'
            f'<span class="ms-num">{m}</span><span class="ms-count">{c:,}</span></label>'
            for m, c in sorted(ms.items(), key=lambda x: mission_sort_key(x[0]))
        )
        mission_sections_html += (
            f'<div class="ms-group" data-ds="{ds}">'
            f'<div class="ms-header" data-ds="{ds}">'
            f'<span class="ms-ds-label">{DS_SHORT[ds]}</span>'
            f'<button class="ms-all" data-ds="{ds}" data-action="all">All</button>'
            f'<button class="ms-all" data-ds="{ds}" data-action="none">None</button>'
            f'</div>'
            f'<div class="ms-items">{items}</div>'
            f'</div>'
        )

    # Camera filter chips — per dataset, only if >1 camera
    camera_chips_html = ""
    all_cameras = set()
    for ds in DS_ORDER:
        cams = sorted(cameras_by_ds.get(ds, set()))
        if len(cams) <= 1:
            continue
        all_cameras.update(cams)
        for cam in cams:
            camera_chips_html += (
                f'<button class="cam-btn on" data-cam="{cam}" data-ds="{ds}">'
                f'<span class="cam-ds">{DS_SHORT[ds]}</span>{cam}</button>'
            )

    # Build sat→missions map and mission→date range for smart linking (feature 4)
    sat_mission_map = _col.defaultdict(list)   # {sat_type: [mission_num, ...]}
    mission_dates   = {}                        # {mission_num: {ds, lo, hi}}
    for feat in geojson["features"]:
        p = feat["properties"]
        sat = p.get("satellite")
        m   = p.get("mission")
        ds  = p.get("dataset", "")
        acq = p.get("acquisitionDate", "")[:10]
        if sat and m and m not in sat_mission_map[sat]:
            sat_mission_map[sat].append(m)
        if m and acq:
            if m not in mission_dates:
                mission_dates[m] = {"ds": ds, "lo": acq, "hi": acq}
            else:
                if acq < mission_dates[m]["lo"]: mission_dates[m]["lo"] = acq
                if acq > mission_dates[m]["hi"]: mission_dates[m]["hi"] = acq

    sat_mission_map_str = json.dumps({k: sorted(v, key=mission_sort_key)
                                       for k, v in sat_mission_map.items()})
    mission_dates_str   = json.dumps(mission_dates)

    missions_json_str = json.dumps(missions_json)

    counts_html = " &nbsp;|&nbsp; ".join(
        f'<span class="dot" style="background:{DATASET_COLORS[ds]}"></span>'
        f'{DATASET_LABELS[ds].split("—")[0].strip()}: '
        f'<strong>{counts.get(ds,0):,}</strong>'
        for ds in DATASET_LABELS if ds in counts
    )

    # Colour-code sat buttons by family
    SAT_COLORS = {
        "KH-1":               "#4dff8a",
        "KH-2":               "#4dff8a",
        "KH-3":               "#4dff8a",
        "KH-4":               "#4dff8a",
        "KH-4A":              "#4dff8a",
        "KH-4B":              "#4dff8a",
        "KH-5 (ARGON)":       "#a3ffcc",
        "KH-6 (LANYARD)":     "#a3ffcc",
        "KH-7 (GAMBIT)":      "#4db8ff",
        "KH-9 Mapping Camera": "#ffa64d",
        "KH-9 (HEXAGON)":     "#ffa64d",
        "Unknown":            "#777777",
    }
    sat_buttons = "\n      ".join(
        f'<button class="sat-btn" data-sat="{s}" style="--sat-c:{SAT_COLORS.get(s, "#888")}">{s}</button>'
        for s in sat_types
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>Declassified Satellite — Available Downloads</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="vendor/pmtiles.js"></script>
<script src="vendor/mvt.js"></script>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
html{{height:100%}}
body{{
  background:#121212;color:#e0e0e0;
  font-family:'Roboto',system-ui,-apple-system,sans-serif;
  height:100%;display:flex;flex-direction:column;overflow:hidden;margin:0;
  font-size:13px;
}}

/* ── Header ── */
#header{{
  background:#1e1e1e;border-bottom:1px solid #2c2c2c;
  padding:10px 20px;display:flex;align-items:center;gap:16px;flex-wrap:wrap;
  z-index:1000;box-shadow:0 2px 4px rgba(0,0,0,.4);
}}
#header h1{{font-size:15px;font-weight:500;color:#fff;white-space:nowrap;letter-spacing:.01em}}
#header h1 span{{color:#888;font-weight:400;margin-left:8px;font-size:12px}}
#stats{{font-size:12px;color:#888;display:flex;align-items:center;gap:6px;flex-wrap:wrap}}
.dot{{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:3px;opacity:.85}}
#search-wrap{{margin-left:auto;position:relative;display:flex;align-items:center}}
#search-wrap svg{{position:absolute;left:10px;opacity:.5;pointer-events:none}}
#search{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;
  padding:7px 12px 7px 32px;border-radius:8px;font-size:13px;
  width:250px;outline:none;transition:border-color .15s,background .15s;
}}
#search:focus{{border-color:#90caf9;background:#2e2e2e}}
#search::placeholder{{color:#555}}
#search-results{{display:none;position:absolute;top:100%;right:0;width:340px;max-width:92vw;margin-top:6px;
  background:#1f1f1f;border:1px solid #333;border-radius:8px;z-index:2000;max-height:270px;overflow-y:auto;
  box-shadow:0 6px 18px rgba(0,0,0,.5)}}
.sr-item{{padding:8px 11px;font-size:12px;color:#ccc;cursor:pointer;line-height:1.4;border-bottom:1px solid #2a2a2a}}
.sr-item:last-child{{border-bottom:none}}
.sr-item:hover,.sr-item.on{{background:#1a3a5c;color:#fff}}
.sr-note{{padding:9px 11px;font-size:12px;color:#888}}

/* ── Toolbar ── */
#filters{{
  background:#1e1e1e;border-bottom:1px solid #2c2c2c;
  padding:8px 20px;display:flex;align-items:center;gap:8px;
  flex-wrap:nowrap;position:relative;z-index:800;
}}
.tb-btn{{
  display:flex;align-items:center;gap:6px;
  background:#2a2a2a;border:1px solid #3a3a3a;color:#bbb;
  padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px;
  transition:all .15s;white-space:nowrap;flex-shrink:0;font-weight:500;
  letter-spacing:.01em;
}}
.tb-btn:hover{{background:#333;border-color:#555;color:#fff}}
.tb-btn.active{{background:#1565c0;border-color:#1976d2;color:#fff}}
.tb-btn.has-filter{{background:#1a3a5c;border-color:#1976d2;color:#90caf9}}
.tb-caret{{font-size:10px;opacity:.6;transition:transform .15s}}
.tb-btn.active .tb-caret{{transform:rotate(180deg)}}
#reset-btn{{
  background:transparent;border:1px solid #3a3a3a;color:#888;
  padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px;
  transition:all .15s;margin-left:auto;white-space:nowrap;
}}
#reset-btn:hover{{border-color:#888;color:#ddd;background:#2a2a2a}}

/* ── Dropdown panels ── */
.dd-panel{{
  position:absolute;top:calc(100% + 6px);
  background:#1e1e1e;border:1px solid #2c2c2c;border-radius:12px;
  z-index:2000;min-width:220px;max-width:520px;
  opacity:0;pointer-events:none;transform:translateY(-6px);
  transition:opacity .15s,transform .15s;
  box-shadow:0 8px 32px rgba(0,0,0,.7);
}}
.dd-panel.open{{opacity:1;pointer-events:auto;transform:translateY(0)}}
.dd-inner{{padding:16px 18px}}
.dd-label{{font-size:11px;text-transform:uppercase;letter-spacing:.1em;color:#888;margin-bottom:10px;font-weight:500}}
.dd-chips{{display:flex;flex-wrap:wrap;gap:6px}}
.dd-head{{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}}
.dd-clear{{
  font-size:11px;color:#888;cursor:pointer;background:transparent;
  border:1px solid #3a3a3a;padding:3px 10px;border-radius:6px;transition:all .15s;
}}
.dd-clear:hover{{color:#fff;border-color:#888;background:#2a2a2a}}
.dd-divider{{border:none;border-top:1px solid #2c2c2c;margin:12px 0}}

/* Satellite buttons */
.sat-btn{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  padding:6px 12px;border-radius:8px;cursor:pointer;font-size:12px;
  transition:all .15s;white-space:nowrap;--sat-c:#888;font-weight:500;
}}
.sat-btn:hover{{background:#333;border-color:#555;color:#fff}}
.sat-btn.on{{
  background:color-mix(in srgb,var(--sat-c) 18%,#1e1e1e);
  border-color:color-mix(in srgb,var(--sat-c) 60%,transparent);
  color:var(--sat-c);
}}
.sat-quick{{
  font-size:12px;color:#666;cursor:pointer;padding:4px 8px;border-radius:6px;
  transition:all .12s;background:#2a2a2a;border:1px solid #3a3a3a;
}}
.sat-quick:hover{{color:#ddd;background:#333}}

/* Camera chips */
.cam-btn{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  padding:6px 12px;border-radius:8px;cursor:pointer;font-size:12px;
  transition:all .15s;white-space:nowrap;display:flex;align-items:center;gap:5px;font-weight:500;
}}
.cam-btn:hover{{background:#333;border-color:#555;color:#fff}}
.cam-btn.on{{background:#1a3a2a;border-color:#2e7d4f;color:#81c995}}
.cam-ds{{font-size:10px;color:#666;text-transform:uppercase;letter-spacing:.05em}}
.cam-btn.on .cam-ds{{color:#4caf7a}}

/* Date inputs */
.date-input{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;
  padding:7px 10px;border-radius:8px;font-size:13px;
  outline:none;cursor:pointer;width:130px;color-scheme:dark;
  transition:border-color .15s;
}}
.date-input:focus{{border-color:#90caf9;background:#2e2e2e}}
.date-sep{{font-size:13px;color:#666}}
.date-row{{display:flex;align-items:center;gap:10px}}

/* Year histogram */
#yr-histogram{{display:flex;align-items:flex-end;gap:2px;height:48px;margin-bottom:10px;cursor:pointer}}
.yr-bar{{
  flex:1;background:#2a2a2a;border-radius:2px 2px 0 0;
  transition:background .1s;min-height:2px;position:relative;
}}
.yr-bar:hover{{background:#42a5f5}}
.yr-bar.in-range{{background:#1976d2}}
.yr-bar.in-range:hover{{background:#42a5f5}}
.yr-val{{font-size:13px;color:#bbb;min-width:36px;text-align:center;font-variant-numeric:tabular-nums;font-weight:500}}
.slider-wrap{{position:relative;width:200px;height:24px;flex-shrink:0;cursor:pointer;user-select:none}}
#slider-track{{position:absolute;top:50%;left:0;right:0;height:3px;background:#333;transform:translateY(-50%);border-radius:2px;pointer-events:none}}
#slider-fill{{position:absolute;top:50%;height:3px;background:#1976d2;transform:translateY(-50%);border-radius:2px;pointer-events:none}}
#slider-fill.active{{background:#42a5f5}}
.thumb{{position:absolute;top:50%;width:14px;height:14px;background:#42a5f5;border-radius:50%;transform:translate(-50%,-50%);pointer-events:none;box-shadow:0 0 0 3px rgba(66,165,245,.2);transition:background .15s}}
.thumb.dragging{{background:#90caf9;box-shadow:0 0 0 6px rgba(66,165,245,.25)}}
.slider-row{{display:flex;align-items:center;gap:10px;margin-top:12px}}

/* Basemap buttons */
.bm-btn{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  padding:6px 12px;border-radius:8px;cursor:pointer;font-size:12px;
  transition:all .15s;font-weight:500;
}}
.bm-btn:hover{{background:#333;border-color:#555;color:#fff}}
.bm-btn.on{{background:#1a2a3a;border-color:#1976d2;color:#90caf9}}
/* Basemap picker: one dropdown instead of four buttons */
.bm-select{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;padding:6px 8px;border-radius:8px;
  cursor:pointer;font-size:12px;font-weight:500;font-family:inherit;outline:none;color-scheme:dark;
  transition:all .15s;
}}
.bm-select:hover{{background:#333;border-color:#555;color:#fff}}
.bm-select:focus{{border-color:#1976d2}}

/* Frame-order slider */
.fr-slider{{position:relative;height:30px;width:100%;cursor:pointer;user-select:none;touch-action:none}}
.fr-track{{position:absolute;top:50%;left:7px;right:7px;height:3px;margin-top:-1.5px;background:#333;border-radius:2px}}
.fr-fill{{position:absolute;top:50%;height:3px;margin-top:-1.5px;background:#42a5f5;border-radius:2px}}
.fr-thumb{{position:absolute;top:50%;width:14px;height:14px;margin:-7px 0 0 -7px;border-radius:50%;
  background:#42a5f5;box-shadow:0 0 0 3px rgba(66,165,245,.2);cursor:grab}}
.fr-thumb:focus-visible{{outline:2px solid #90caf9;outline-offset:3px}}
.fr-ticks{{display:flex;justify-content:space-between;align-items:baseline;font-size:11px;color:#666;margin-top:2px}}
#fr-read{{color:#90caf9;font-variant-numeric:tabular-nums;font-weight:500}}
.sb-seq{{color:#5b6470;font-variant-numeric:tabular-nums}}

/* Recently-available chips */
.rc-btn{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  padding:6px 12px;border-radius:8px;cursor:pointer;font-size:12px;
  transition:all .15s;white-space:nowrap;font-weight:500;
}}
.rc-btn:hover{{background:#333;border-color:#555;color:#fff}}
.rc-btn.on{{background:#0d2018;border-color:#66bb6a88;color:#66bb6a}}
.dd-note{{font-size:11px;color:#666;line-height:1.5;margin-top:2px}}

/* Mission checklist */
.ms-group{{margin-bottom:14px}}
.ms-header{{display:flex;align-items:center;gap:8px;margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid #2c2c2c}}
.ms-ds-label{{font-size:11px;text-transform:uppercase;letter-spacing:.1em;color:#888;flex:1;font-weight:500}}
.ms-all{{
  font-size:11px;color:#888;cursor:pointer;padding:3px 8px;border-radius:5px;
  background:#2a2a2a;border:1px solid #3a3a3a;transition:all .12s;
}}
.ms-all:hover{{color:#fff;border-color:#666;background:#333}}
.ms-items{{display:flex;flex-direction:column;gap:2px;max-height:220px;overflow-y:auto}}
.ms-items::-webkit-scrollbar{{width:4px}}
.ms-items::-webkit-scrollbar-thumb{{background:#333;border-radius:2px}}
.ms-item{{display:flex;align-items:center;gap:8px;padding:5px 6px;border-radius:6px;cursor:pointer}}
.ms-item:hover{{background:#2a2a2a}}
.ms-item input{{accent-color:#42a5f5;width:13px;height:13px;cursor:pointer;flex-shrink:0}}
.ms-num{{font-size:12px;color:#bbb;flex:1;font-variant-numeric:tabular-nums;font-weight:500}}
.ms-count{{font-size:11px;color:#666;font-variant-numeric:tabular-nums}}

/* ── Filter summary bar ── */
#filter-summary{{
  background:#1a1a1a;border-bottom:1px solid #2c2c2c;
  padding:0 20px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;
  min-height:0;max-height:0;overflow:hidden;transition:max-height .2s,padding .2s;
}}
#filter-summary.visible{{min-height:36px;max-height:72px;padding:6px 20px}}
.fs-pill{{
  display:inline-flex;align-items:center;gap:5px;
  background:#1a3a5c;border:1px solid #1976d2;color:#90caf9;
  padding:3px 10px 3px 12px;border-radius:20px;font-size:12px;white-space:nowrap;font-weight:500;
}}
.fs-pill button{{
  background:none;border:none;color:#64b5f6;cursor:pointer;font-size:14px;
  padding:0 0 0 2px;line-height:1;transition:color .1s;
}}
.fs-pill button:hover{{color:#fff}}
.fs-clear-all{{
  font-size:12px;color:#888;cursor:pointer;padding:3px 10px;
  background:#2a2a2a;border:1px solid #3a3a3a;border-radius:20px;
  transition:all .12s;margin-left:4px;
}}
.fs-clear-all:hover{{color:#fff;border-color:#888}}

#view-group{{margin-left:auto;display:flex;align-items:center;gap:5px}}

/* Map */
#stage{{flex:1;display:flex;min-height:0;min-width:0;position:relative}}
#map{{flex:1;position:relative;min-width:0}}
#globe-wrap{{flex:1;position:relative;background:#000014;overflow:hidden;display:none;min-width:0}}
#globe-wrap.on{{display:block}}
#globe-container{{position:absolute;inset:0}}
.globe-bub{{
  display:flex;align-items:center;justify-content:center;border-radius:50%;
  background:rgba(232,163,61,.17);border:1.5px solid rgba(232,163,61,.9);
  color:#ffeccb;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
  font-weight:600;font-variant-numeric:tabular-nums;cursor:pointer;
  transition:background .12s,transform .12s;backdrop-filter:blur(1px);
  text-shadow:0 1px 2px rgba(0,0,0,.6);user-select:none;
}}
.globe-bub:hover{{background:rgba(232,163,61,.34);transform:scale(1.09)}}
#globe-hud{{
  position:absolute;bottom:20px;left:50%;transform:translateX(-50%);z-index:5;
  background:rgba(18,18,18,.92);backdrop-filter:blur(8px);
  border:1px solid #2c2c2c;color:#bbb;padding:7px 18px;border-radius:24px;
  font-size:13px;pointer-events:none;white-space:nowrap;font-weight:500;
  box-shadow:0 2px 8px rgba(0,0,0,.5);
}}

/* ── Right sidebar — scenes in view ── */
#sidebar{{
  width:330px;flex-shrink:0;background:#1a1a1a;border-left:1px solid #2c2c2c;
  display:none;flex-direction:column;min-height:0;
}}
#sidebar.open{{display:flex}}
#sb-head{{
  display:flex;align-items:flex-start;justify-content:space-between;
  padding:12px 14px;border-bottom:1px solid #2c2c2c;
}}
#sb-title{{font-size:13px;color:#fff;font-weight:500}}
#sb-count{{font-size:11px;color:#666;margin-top:3px}}
#sb-close,#sb-close2{{
  background:transparent;border:none;color:#666;font-size:15px;cursor:pointer;
  padding:2px 7px;border-radius:6px;transition:all .12s;line-height:1.2;
}}
#sb-close:hover,#sb-close2:hover{{color:#fff;background:#2a2a2a}}
#sb-controls{{padding:10px 14px;border-bottom:1px solid #2c2c2c}}
#sb-sort{{
  width:100%;background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;
  padding:7px 10px;border-radius:8px;font-size:12px;outline:none;cursor:pointer;
  color-scheme:dark;font-family:inherit;
}}
#sb-sort:focus{{border-color:#90caf9}}
#sb-inview-wrap{{
  display:flex;align-items:center;gap:7px;margin-top:9px;
  font-size:11px;color:#888;cursor:pointer;user-select:none;
}}
#sb-inview-wrap:hover{{color:#ddd}}
#sb-inview{{accent-color:#42a5f5;width:13px;height:13px;cursor:pointer;flex-shrink:0}}
#sb-list{{flex:1;overflow-y:auto;padding:8px;min-height:0}}
#sb-list::-webkit-scrollbar{{width:6px}}
#sb-list::-webkit-scrollbar-thumb{{background:#333;border-radius:3px}}
.sb-item{{display:flex;gap:10px;padding:8px;border-radius:8px;cursor:pointer;transition:background .12s}}
.sb-item:hover{{background:#2a2a2a}}
.sb-item.active{{background:#1a3a5c}}
.sb-thumb-ph{{
  width:44px;height:44px;flex-shrink:0;border-radius:6px;background:#121212;
  border:1px dashed #2c2c2c;display:flex;align-items:center;justify-content:center;
  font-size:14px;color:#333;
}}
.sb-item:hover .sb-thumb-ph{{color:#555;border-color:#3a3a3a}}
.sb-meta{{min-width:0;flex:1}}
.sb-id{{
  font-size:11px;color:#ddd;font-family:monospace;letter-spacing:.02em;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
}}
.sb-sub{{font-size:11px;color:#888;margin-top:3px}}
.sb-tags{{display:flex;gap:4px;flex-wrap:wrap;margin-top:4px}}
.sb-tag{{font-size:9px;padding:1px 5px;border-radius:3px;border:1px solid #2c2c2c;color:#888;letter-spacing:.03em}}
.sb-tag.un{{color:#ffa726;border-color:#ffa72633;background:#ffa7260a}}
.sb-tag.pub{{color:#66bb6a;border-color:#66bb6a33;background:#66bb6a0a}}
.sb-tag.new{{color:#81c995;border-color:#2e7d4f55;background:#2e7d4f0a}}
#sb-more{{
  margin:8px;padding:8px;background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  border-radius:8px;font-size:12px;cursor:pointer;display:none;font-weight:500;
  transition:all .12s;
}}
#sb-more:hover{{background:#333;color:#fff;border-color:#555}}
#sb-empty{{padding:28px 14px;text-align:center;color:#444;font-size:12px;line-height:1.7}}
#globe-too-many{{
  position:absolute;inset:0;display:none;
  align-items:center;justify-content:center;flex-direction:column;
  background:rgba(0,0,20,.82);z-index:10;text-align:center;gap:10px;
}}
#globe-too-many p{{color:#ccc;font-size:15px;line-height:1.6;margin:0}}
#globe-too-many strong{{color:#fff;font-size:22px;display:block;margin-bottom:4px}}

/* Empty state */
#empty-state{{
  position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);
  text-align:center;pointer-events:none;z-index:500;
  opacity:1;transition:opacity .3s;
}}
#empty-state.hidden{{opacity:0}}
#empty-state p{{font-size:15px;color:#444;margin-bottom:8px;font-weight:500}}
#empty-state small{{font-size:13px;color:#333}}

/* Counter */
#counter{{
  position:absolute;bottom:20px;left:50%;transform:translateX(-50%);
  background:rgba(18,18,18,.92);backdrop-filter:blur(8px);
  border:1px solid #2c2c2c;color:#888;padding:7px 18px;
  border-radius:24px;font-size:13px;z-index:1000;pointer-events:none;
  transition:all .2s;white-space:nowrap;font-weight:500;
  box-shadow:0 2px 8px rgba(0,0,0,.5);
}}
#counter.has-scenes{{color:#bbb;border-color:#3a3a3a}}

/* Next / previous pass */
#passbar{{position:absolute;bottom:62px;left:50%;transform:translateX(-50%);z-index:1000;display:none;
  align-items:center;gap:4px;background:rgba(18,18,18,.92);backdrop-filter:blur(8px);
  border:1px solid #3a3a3a;border-radius:24px;padding:4px;box-shadow:0 2px 8px rgba(0,0,0,.5);
  max-width:calc(100% - 24px)}}
#passbar.show{{display:flex}}
#passbar button{{background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;border-radius:18px;
  width:34px;height:34px;padding:0;font-size:17px;line-height:1;cursor:pointer;flex:none}}
#passbar button:hover{{background:#333;border-color:#555;color:#fff}}
#passbar #pass-x{{width:26px;height:26px;font-size:12px;background:none;border-color:transparent;color:#888}}
#pass-label{{text-align:center;padding:0 8px;min-width:150px;line-height:1.3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
#pass-label b{{display:block;font-size:13px;color:#eee;font-weight:600}}
#pass-label span{{display:block;font-size:11px;color:#999}}
#passbar.on #pass-label b{{color:#ffd54f}}
#map.pass-on .leaflet-overlay-pane{{opacity:.3;transition:opacity .2s}}
@media (max-width:700px){{#passbar{{bottom:auto;top:10px}}#pass-label{{min-width:0}}}}

/* ── Overlays button ── */
#ov-toggle{{
  position:absolute;bottom:56px;left:16px;z-index:1000;
  background:rgba(18,18,18,.92);backdrop-filter:blur(8px);
  border:1px solid #2c2c2c;color:#aaa;padding:8px 14px 8px 12px;
  border-radius:10px;font-size:13px;cursor:pointer;font-weight:500;
  display:flex;align-items:center;gap:8px;transition:all .15s;white-space:nowrap;
  box-shadow:0 2px 8px rgba(0,0,0,.5);
}}
#ov-toggle:hover{{border-color:#3a3a3a;color:#ddd;background:#2a2a2a}}
#ov-toggle.has-active{{border-color:#7e57c2;color:#b39ddb}}
#ov-toggle svg{{flex-shrink:0;transition:transform .2s}}
#ov-toggle.open svg{{transform:rotate(180deg)}}

/* ── Overlays panel (opens upward) ── */
#ov-panel{{
  position:absolute;bottom:96px;left:16px;z-index:999;
  background:rgba(18,18,18,.95);backdrop-filter:blur(12px);
  border:1px solid #2c2c2c;border-radius:12px;padding:16px;
  width:230px;display:none;flex-direction:column;gap:10px;
  box-shadow:0 8px 24px rgba(0,0,0,.6);
}}
#ov-panel.open{{display:flex}}
.ov-section{{font-size:11px;color:#666;text-transform:uppercase;letter-spacing:.1em;margin-bottom:2px;font-weight:500}}
.ov-btn{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  padding:8px 12px;border-radius:8px;font-size:13px;
  cursor:pointer;text-align:left;transition:all .15s;
  display:flex;align-items:center;gap:8px;width:100%;font-weight:500;
}}
.ov-btn:hover{{border-color:#555;color:#fff;background:#333}}
.ov-btn.on{{border-color:#7e57c244;color:#b39ddb;background:#7e57c20a}}
.ov-icon{{font-size:15px;flex-shrink:0}}
.ov-badge{{margin-left:auto;font-size:11px;color:#666;background:#1e1e1e;padding:2px 7px;border-radius:10px;}}
.ov-btn.on .ov-badge{{color:#9575cd}}
#ov-cover{{margin-top:4px;border-style:dashed}}
#ov-cover.on{{border-color:#42a5f566;color:#90caf9;background:#42a5f510;border-style:solid}}
#ov-cover.on .ov-badge{{color:#90caf9}}
#area-open{{white-space:nowrap}}
#area-open.on{{background:#1a2a3a;border-color:#1976d2;color:#90caf9}}
#area-panel{{
  position:absolute;top:12px;left:60px;z-index:999;
  background:rgba(18,18,18,.96);backdrop-filter:blur(12px);
  border:1px solid #2c2c2c;border-radius:12px;padding:14px;
  width:250px;max-width:calc(100vw - 80px);display:none;flex-direction:column;
  box-shadow:0 8px 24px rgba(0,0,0,.6);
}}
#area-panel.open{{display:flex}}
#area-panel .area-sec{{margin:0;padding:0;border:0}}
.area-sec{{margin-top:8px;padding-top:10px;border-top:1px solid #2c2c2c}}
.area-row{{display:flex;gap:6px;margin-top:7px}}
.area-h{{background:#fff;border:2px solid #1976d2;border-radius:50%;box-shadow:0 0 4px #000a;cursor:grab;touch-action:none}}
.area-h.move{{background:#1976d2;border-color:#fff;cursor:move}}
.area-h.move::after{{content:'✥';display:block;text-align:center;color:#fff;font-size:12px;line-height:14px}}
.area-btn{{flex:1;background:#2a2a2a;border:1px solid #3a3a3a;color:#bbb;padding:7px 4px;border-radius:8px;
  font-size:11.5px;cursor:pointer;font-weight:500;font-family:inherit;transition:all .15s}}
.area-btn:hover{{border-color:#555;color:#fff;background:#333}}
.area-btn.on{{border-color:#ffa72688;color:#ffcc80;background:#ffa72614}}
#coord-menu{{position:absolute;z-index:1200;display:none;background:#181818f2;border:1px solid #3a3a3a;border-radius:8px;
  padding:4px;box-shadow:0 4px 16px #000a}}
#coord-menu button{{display:block;background:none;border:0;border-radius:5px;color:#ddd;font:inherit;font-size:12px;
  text-align:left;padding:7px 12px;cursor:pointer;white-space:nowrap}}
#coord-menu button{{width:100%}}
#coord-menu b{{font-weight:500}}
#coord-menu button:hover{{background:#2c2c2c;color:#fff}}
#coord-menu span{{display:block;color:#888;font-size:11px;margin-top:2px;font-variant-numeric:tabular-nums;user-select:text}}
#area-status{{font-size:11px;color:#888;line-height:1.5;margin-top:8px}}
#area-status.err{{color:#ef9a9a}}
#area-status.ok{{color:#81c995}}
#area-clear{{margin-top:8px;font-size:12px;padding:6px 10px}}
.area-opt{{display:flex;align-items:center;gap:7px;font-size:11.5px;color:#999;cursor:pointer;margin-top:9px}}
.area-opt input{{accent-color:#42a5f5}}

/* Published toggle — toolbar variant */
#published-toggle{{
  display:flex;align-items:center;gap:6px;
  background:#2a2a2a;border:1px solid #3a3a3a;color:#bbb;
  padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px;
  transition:all .15s;white-space:nowrap;flex-shrink:0;font-weight:500;
}}
#published-toggle:hover{{background:#333;border-color:#555;color:#fff}}
#published-toggle.on{{background:#0d2018;border-color:#66bb6a88;color:#66bb6a}}
#poor-toggle{{display:flex;align-items:center;gap:6px;background:#2a2a2a;border:1px solid #3a3a3a;color:#bbb;
  padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px;white-space:nowrap;flex-shrink:0;font-weight:500}}
#poor-toggle:hover{{background:#333;border-color:#555;color:#fff}}
#poor-toggle.on{{background:#2a1a14;border-color:#ff8a6588;color:#ffab91}}
.sb-tag.poor,.pu-tag.poor{{color:#ff8a65;border-color:#ff8a6544;background:#ff8a650f}}
.sb-item.poor .hit-thumb{{position:relative}}
.sb-item.poor .hit-thumb::after{{content:'⚠';position:absolute;top:2px;left:4px;color:#ff8a65;font-size:14px;text-shadow:0 0 4px #000}}
.q-btn{{display:block;width:100%;margin-top:8px;background:#2a2a2a;border:1px solid #3a3a3a;color:#ccc;border-radius:7px;
  padding:7px 10px;font-size:12px;cursor:pointer;font-family:inherit}}
.q-btn:hover{{background:#333;color:#fff}}
.q-note{{font-size:12px;color:#ff8a65;margin:-4px 0 10px;word-break:break-word}}
#q-form{{display:none;margin-top:8px;border:1px solid #3a3a3a;border-radius:8px;padding:10px}}
#q-form.open{{display:block}}
#q-form label{{display:inline-flex;align-items:center;gap:4px;margin:0 10px 6px 0;font-size:12px;color:#ccc;cursor:pointer}}
#q-note{{width:100%;box-sizing:border-box;background:#1a1a1a;border:1px solid #3a3a3a;color:#ddd;border-radius:6px;padding:7px 8px;font-size:12px;font-family:inherit}}
.q-actions{{display:flex;gap:8px}}
#q-msg{{font-size:11.5px;color:#ef9a9a;margin-top:6px}}
.published-dot{{width:7px;height:7px;border-radius:50%;background:#444;flex-shrink:0;transition:all .2s}}
#published-toggle.on .published-dot{{background:#66bb6a;box-shadow:0 0 5px #66bb6a88}}
#unscanned-toggle{{
  display:flex;align-items:center;gap:6px;
  background:#2a2a2a;border:1px solid #3a3a3a;color:#bbb;
  padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px;
  transition:all .15s;white-space:nowrap;flex-shrink:0;font-weight:500;
}}
#unscanned-toggle:hover{{background:#333;border-color:#555;color:#fff}}
#unscanned-toggle.on{{background:#1a1100;border-color:#f57c0088;color:#ffa726}}
.unscanned-dot{{width:7px;height:7px;border-radius:50%;background:#444;flex-shrink:0;transition:all .2s}}
#unscanned-toggle.on .unscanned-dot{{background:#ffa726;box-shadow:0 0 5px #ffa72688}}

/* ── USGS status widget ── */
#usgs-status{{
  position:absolute;bottom:20px;right:16px;z-index:1000;
  background:rgba(18,18,18,.92);backdrop-filter:blur(8px);
  border:1px solid #2c2c2c;color:#666;
  padding:6px 12px 6px 10px;border-radius:20px;
  font-size:12px;display:flex;align-items:center;gap:7px;
  cursor:default;transition:border-color .3s,color .3s;white-space:nowrap;
  box-shadow:0 2px 8px rgba(0,0,0,.5);font-weight:500;
}}
#usgs-status.up{{color:#888;border-color:#1a3d2a}}
#usgs-status.down{{color:#ef9a9a;border-color:#5c1a1a}}
#usgs-status.checking{{color:#555;border-color:#2c2c2c}}
#status-dot{{width:8px;height:8px;border-radius:50%;background:#444;flex-shrink:0;transition:background .4s,box-shadow .4s}}
#usgs-status.up #status-dot{{background:#66bb6a;box-shadow:0 0 6px #66bb6a99;animation:pulse-up 2.5s ease-in-out infinite}}
#usgs-status.down #status-dot{{background:#ef5350;box-shadow:0 0 6px #ef535099}}
#usgs-status.checking #status-dot{{background:#555;animation:pulse-check .8s ease-in-out infinite}}
@keyframes pulse-check{{0%,100%{{opacity:.3}}50%{{opacity:1}}}}
@keyframes pulse-up{{0%,100%{{box-shadow:0 0 4px #66bb6a66}}50%{{box-shadow:0 0 10px #66bb6acc}}}}

/* ── Download modal ── */
.pu-dl-btn{{
  font-size:12px;color:#66bb6a;background:transparent;
  padding:6px 12px;border:1px solid #66bb6a33;border-radius:6px;
  cursor:pointer;transition:all .15s;white-space:nowrap;font-weight:500;
}}
.pu-dl-btn:hover{{background:#66bb6a15;border-color:#66bb6a66}}
.pu-dl-btn:disabled{{opacity:.35;cursor:default}}
#dl-modal{{
  position:fixed;inset:0;z-index:9000;display:none;
  align-items:center;justify-content:center;
  background:rgba(0,0,0,.8);backdrop-filter:blur(4px);
}}
#dl-modal.open{{display:flex}}
#dl-box{{
  background:#1e1e1e;border:1px solid #2c2c2c;border-radius:16px;
  padding:24px 28px;width:360px;max-width:90vw;
  box-shadow:0 24px 64px rgba(0,0,0,.95);
}}
#dl-box h4{{font-size:15px;color:#fff;margin-bottom:5px;font-weight:500}}
#dl-box .dl-sub{{font-size:12px;color:#888;margin-bottom:18px}}
.dl-field{{margin-bottom:12px}}
.dl-field label{{font-size:11px;color:#888;text-transform:uppercase;letter-spacing:.08em;display:block;margin-bottom:5px;font-weight:500}}
.dl-field input{{
  width:100%;background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;
  padding:8px 12px;border-radius:8px;font-size:13px;outline:none;
  box-sizing:border-box;transition:border-color .15s;
}}
.dl-field input:focus{{border-color:#42a5f5}}
#dl-status{{font-size:12px;color:#888;min-height:18px;margin:12px 0;line-height:1.5}}
#dl-status.err{{color:#ef5350}}
#dl-status.ok{{color:#66bb6a}}
.dl-actions{{display:flex;gap:10px;margin-top:16px}}
.dl-actions button{{flex:1;padding:9px 0;border-radius:8px;font-size:13px;cursor:pointer;border:1px solid;transition:all .15s;font-weight:500}}
#dl-go{{background:#1b5e20;border-color:#66bb6a44;color:#66bb6a}}
#dl-go:hover{{background:#2e7d32;border-color:#66bb6aaa}}
#dl-go:disabled{{opacity:.4;cursor:wait}}
#dl-cancel{{background:transparent;border-color:#3a3a3a;color:#888}}
#dl-cancel:hover{{border-color:#888;color:#ddd;background:#2a2a2a}}
#dl-save-creds{{font-size:11px;color:#666;display:flex;align-items:center;gap:6px;margin-top:12px;cursor:pointer}}

/* ── Download queue ── */
#cart-btn{{position:relative}}
#cart-btn.on{{background:#3a2a12;border-color:#e0913f88;color:#ffb74d}}
.pu-cart-btn{{
  font-size:12px;color:#ffb74d;background:transparent;
  padding:6px 12px;border:1px solid #ffb74d33;border-radius:6px;
  cursor:pointer;transition:all .15s;white-space:nowrap;font-weight:500;
}}
.pu-cart-btn:hover{{background:#ffb74d15;border-color:#ffb74d66}}
.pu-cart-btn.in{{background:#3a2a12;border-color:#ffb74d66;color:#ffcc80}}
.sb-cart{{
  flex-shrink:0;align-self:center;width:26px;height:26px;border-radius:6px;
  background:#2a2a2a;border:1px solid #3a3a3a;color:#888;cursor:pointer;
  font-size:14px;line-height:1;transition:all .12s;
}}
.sb-cart:hover{{background:#333;color:#fff;border-color:#555}}
.sb-cart.in{{background:#3a2a12;border-color:#ffb74d66;color:#ffb74d}}
#cart-modal{{
  position:fixed;inset:0;z-index:9000;display:none;
  align-items:center;justify-content:center;
  background:rgba(0,0,0,.8);backdrop-filter:blur(4px);
}}
#cart-modal.open{{display:flex}}
#cart-box{{
  background:#1e1e1e;border:1px solid #2c2c2c;border-radius:16px;
  padding:22px 24px;width:460px;max-width:92vw;max-height:86vh;
  display:flex;flex-direction:column;box-shadow:0 24px 64px rgba(0,0,0,.95);
}}
.cart-head{{display:flex;align-items:center;justify-content:space-between;margin-bottom:4px}}
.cart-head h4{{font-size:15px;color:#fff;font-weight:500}}
.cart-head h4 span{{color:#888;font-weight:400;font-size:13px;margin-left:4px}}
#cart-close{{background:transparent;border:none;color:#666;font-size:16px;cursor:pointer;padding:2px 8px;border-radius:6px;transition:all .12s}}
#cart-close:hover{{color:#fff;background:#2a2a2a}}
#cart-list{{flex:1;overflow-y:auto;margin:14px 0;min-height:40px;display:flex;flex-direction:column;gap:4px}}
#cart-list::-webkit-scrollbar{{width:6px}}
#cart-list::-webkit-scrollbar-thumb{{background:#333;border-radius:3px}}
.cart-item{{display:flex;align-items:center;gap:10px;padding:7px 9px;border-radius:8px;background:#242424}}
.cart-item .ci-id{{font-size:11px;font-family:monospace;color:#ddd;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.cart-item .ci-sub{{font-size:11px;color:#777;white-space:nowrap}}
.ci-rm{{background:none;border:none;color:#666;cursor:pointer;font-size:14px;padding:0 4px;transition:color .12s}}
.ci-rm:hover{{color:#ef5350}}
#cart-empty{{color:#555;font-size:13px;text-align:center;padding:26px 10px;line-height:1.6}}
.cart-note{{font-size:11px;color:#888;line-height:1.6;background:#242424;border:1px solid #2c2c2c;border-radius:8px;padding:10px 12px;margin-bottom:14px}}
.cart-note a{{color:#42a5f5;text-decoration:none}}
.cart-note a:hover{{text-decoration:underline}}
.cart-actions{{display:flex;gap:9px}}
.cart-actions button{{padding:9px 14px;border-radius:8px;font-size:13px;cursor:pointer;border:1px solid;transition:all .15s;font-weight:500}}
#cart-dl-script{{flex:1;background:#2e2418;border-color:#e0913f66;color:#ffb74d}}
#cart-dl-script:hover{{background:#3a2c1c;border-color:#e0913faa}}
#cart-dl-script:disabled{{opacity:.4;cursor:default}}
#cart-copy{{background:transparent;border-color:#3a3a3a;color:#aaa}}
#cart-copy:hover{{border-color:#888;color:#fff;background:#2a2a2a}}
#cart-clear{{background:transparent;border-color:#3a3a3a;color:#888}}
#cart-csv{{background:transparent;border-color:#3a3a3a;color:#aaa}}
#cart-csv:hover{{border-color:#888;color:#fff;background:#2a2a2a}}
#cart-csv:disabled{{opacity:.4;cursor:default}}
#bd{{background:#242424;border:1px solid #2c2c2c;border-radius:8px;padding:11px 12px;margin-bottom:12px}}
#bd .bd-title{{font-size:12px;color:#ddd;font-weight:500;margin-bottom:8px}}
#bd-nofolder{{display:none;font-size:11px;color:#ffa726;line-height:1.5;margin-bottom:8px}}
.bd-folderrow{{display:flex;align-items:center;gap:9px;margin-bottom:8px}}
.bd-folderrow button,#bd-stop,#bd-retry{{background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;border-radius:7px;padding:7px 12px;
  font-size:12px;cursor:pointer;font-weight:500;white-space:nowrap;font-family:inherit}}
.bd-folderrow button:hover,#bd-stop:hover:not(:disabled),#bd-retry:hover{{background:#333;border-color:#555;color:#fff}}
#bd-folder{{font-size:12px;color:#777;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
#bd-folder.set{{color:#81c995}}
.bd-creds{{display:flex;gap:7px;margin-bottom:7px}}
.bd-creds input{{flex:1;min-width:0;background:#1a1a1a;border:1px solid #3a3a3a;color:#ddd;border-radius:7px;
  padding:7px 9px;font-size:12px;outline:none;font-family:inherit}}
.bd-creds input:focus{{border-color:#90caf9}}
.bd-rem{{display:flex;align-items:center;gap:7px;font-size:11px;color:#888;cursor:pointer;margin-bottom:10px}}
.bd-rem input{{accent-color:#e0913f}}
.bd-go{{display:flex;gap:8px}}
#bd-start{{flex:1;background:#2e2418;border:1px solid #e0913f66;color:#ffb74d;border-radius:8px;padding:9px 14px;
  font-size:13px;cursor:pointer;font-weight:500;font-family:inherit;transition:all .15s}}
#bd-start:hover:not(:disabled){{background:#3a2c1c;border-color:#e0913faa}}
#bd-start:disabled,#bd-stop:disabled{{opacity:.4;cursor:default}}
#bd-bar{{height:5px;background:#1a1a1a;border-radius:3px;overflow:hidden;margin-top:10px}}
#bd-bar i{{display:block;height:100%;width:0;background:#e0913f;transition:width .25s linear}}
#bd-status{{font-size:11.5px;color:#aaa;margin-top:8px;line-height:1.5;word-break:break-word;min-height:15px;white-space:pre-line}}
#bd-status.err{{color:#ef9a9a}}
#bd-status.ok{{color:#81c995}}
#cart-box{{overflow-y:auto}}
#cart-box>*{{flex-shrink:0}}
#cart-list{{max-height:24vh}}
#bd-log{{font-size:10.5px;color:#777;font-family:monospace;max-height:80px;overflow-y:auto;margin-top:5px;line-height:1.5}}
#cart-dl-script{{flex:none;background:transparent;border-color:#3a3a3a;color:#aaa}}
#cart-dl-script:hover{{border-color:#888;color:#fff;background:#2a2a2a}}
#cart-summary{{font-size:11px;color:#888;margin:-6px 0 12px;line-height:1.6}}
.cart-range{{background:#242424;border:1px solid #2c2c2c;border-radius:8px;padding:10px 12px;margin-bottom:10px}}
.cart-range .cr-title{{font-size:12px;color:#ddd;font-weight:500;margin-bottom:7px}}
.cart-range .cr-row{{display:flex;gap:7px}}
.cart-range input{{flex:1;min-width:0;background:#1a1a1a;border:1px solid #3a3a3a;color:#ddd;border-radius:7px;
  padding:7px 9px;font-size:11.5px;font-family:monospace;outline:none}}
.cart-range input:focus{{border-color:#90caf9}}
.cart-range button{{background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;border-radius:7px;padding:7px 12px;
  font-size:12px;cursor:pointer;font-weight:500;white-space:nowrap}}
.cart-range button:hover{{background:#333;border-color:#555;color:#fff}}
#cr-msg{{font-size:11px;color:#888;margin-top:7px;line-height:1.5;min-height:14px}}
#cr-msg.err{{color:#ef9a9a}}
#cr-msg.ok{{color:#81c995}}
.cart-opts{{display:flex;flex-direction:column;gap:6px;margin-bottom:12px}}
.cart-opts label{{display:flex;align-items:flex-start;gap:7px;font-size:11.5px;color:#999;cursor:pointer;line-height:1.4}}
.cart-opts input{{accent-color:#e0913f;margin-top:1px}}
#sb-queue-all{{width:100%;margin-top:9px;background:#2e2418;border:1px solid #e0913f55;color:#ffb74d;
  padding:7px 10px;border-radius:8px;font-size:12px;cursor:pointer;font-weight:500;font-family:inherit;transition:all .12s}}
#sb-queue-all:hover{{background:#3a2c1c;border-color:#e0913faa}}
#sb-queue-all:disabled{{opacity:.4;cursor:default}}
#cart-clear:hover{{border-color:#ef535088;color:#ef9a9a;background:#2a1a1a}}

/* Popup */
.leaflet-popup-tip-container,.leaflet-popup-tip{{display:none!important}}
.leaflet-popup-content-wrapper{{
  background:#1e1e1e!important;border:1px solid #2c2c2c!important;
  border-radius:12px!important;box-shadow:0 16px 40px rgba(0,0,0,.95)!important;
  color:#e0e0e0!important;
}}
.leaflet-popup-content{{margin:0!important;padding:0!important}}
.leaflet-popup-close-button{{color:#666!important;font-size:18px!important;padding:8px 10px!important;top:2px!important;right:2px!important}}
.leaflet-popup-close-button:hover{{color:#fff!important;background:none!important}}
.pu{{width:280px;padding:16px}}
/* Scene detail renders in the right-hand sidebar instead of a map popup */
#sb-detail{{display:none;flex-direction:column;flex:1;min-height:0}}
#sidebar.detail #sb-head,#sidebar.detail #sb-controls,#sidebar.detail #sb-list,#sidebar.detail #sb-more{{display:none!important}}
#sidebar.detail #sb-detail{{display:flex}}
#sb-detail-bar{{display:flex;align-items:center;justify-content:space-between;padding:10px 12px;border-bottom:1px solid #2c2c2c}}
#sb-back{{background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;border-radius:8px;padding:6px 11px;
  font-size:12px;cursor:pointer;font-family:inherit;transition:all .12s}}
#sb-back:hover{{background:#333;color:#fff;border-color:#555}}
#sb-detail-body{{flex:1;overflow-y:auto;min-height:0}}
#sb-detail .pu{{width:auto;padding:14px}}
#sb-detail .pu-img{{max-height:280px}}
#sb-hits-head{{padding:12px 14px 4px;font-size:13px;color:#fff;font-weight:500}}
#sb-hits{{padding:6px 8px}}
#hits-ctl{{padding:4px 12px 10px;display:flex;flex-direction:column;gap:7px;border-bottom:1px solid #2c2c2c}}
#hits-ctl .hc-row{{display:flex;gap:6px}}
#hits-q{{flex:1.15!important}}
#hits-ctl input[type=text],#hits-ctl select{{flex:1;min-width:0;background:#2a2a2a;border:1px solid #3a3a3a;color:#ddd;
  padding:7px 9px;border-radius:8px;font-size:12px;outline:none;color-scheme:dark;font-family:inherit}}
#hits-ctl input[type=text]:focus,#hits-ctl select:focus{{border-color:#90caf9}}
#hits-ctl label{{display:flex;align-items:center;gap:7px;font-size:11.5px;color:#999;cursor:pointer;user-select:none}}
#hits-ctl label input{{accent-color:#42a5f5}}
#hits-queue{{background:#2e2418;border:1px solid #e0913f55;color:#ffb74d;padding:7px 10px;border-radius:8px;
  font-size:12px;cursor:pointer;font-weight:500;font-family:inherit}}
#hits-queue:hover{{background:#3a2c1c;border-color:#e0913faa}}
#hits-queue:disabled{{opacity:.4;cursor:default}}
#sb-hits-head{{display:flex;align-items:baseline;justify-content:space-between}}
#hits-count{{font-size:11px;color:#777;font-weight:400}}
.hit-thumb{{width:104px;height:46px;flex-shrink:0;border-radius:6px;overflow:hidden;background:#121212;
  border:1px solid #2c2c2c;display:flex;align-items:center;justify-content:center;color:#4a4a4a;font-size:10px;text-align:center;line-height:1.2}}
.hit-thumb img{{width:100%;height:100%;object-fit:cover;object-position:center;display:block}}
.hit-thumb img.tall{{object-fit:contain}}
.sb-xtra{{font-size:10.5px;color:#777;margin-top:2px}}
.hc-view{{display:flex;border:1px solid #3a3a3a;border-radius:8px;overflow:hidden}}
.hc-view button{{flex:1;background:#2a2a2a;border:0;border-right:1px solid #3a3a3a;color:#999;padding:6px 4px;
  font-size:12px;cursor:pointer;font-family:inherit}}
.hc-view button:last-child{{border-right:0}}
.hc-view button.on{{background:#1a3a5c;color:#fff}}
.sb-item.unsc .hit-thumb{{border-color:#ffa72655}}
#sb-hits .sb-item{{position:relative}}
#sb-hits.v-lg .sb-item,#sb-hits.v-grid .sb-item{{flex-direction:column}}
#sb-hits.v-lg .hit-thumb{{width:100%;height:140px}}
#sb-hits.v-lg .sb-cart,#sb-hits.v-grid .sb-cart{{position:absolute;top:14px;right:14px;background:rgba(20,20,20,.85)}}
#sb-hits.v-grid{{display:grid;grid-template-columns:repeat(2,1fr);gap:6px}}
#sb-hits.v-grid .sb-item{{padding:6px;gap:5px}}
#sb-hits.v-grid .hit-thumb{{width:100%;height:78px}}
#sb-hits.v-grid .sb-xtra,#sb-hits.v-grid .sb-tags{{display:none}}
#sb-hits.v-grid .sb-id{{font-size:10px}}
#sb-hits.v-grid .sb-sub{{font-size:10.5px}}
.hit-empty{{padding:22px 10px;text-align:center;color:#555;font-size:12px}}
.pu-img{{width:100%;max-height:200px;object-fit:contain;object-position:center;
  border-radius:8px;margin-bottom:12px;display:block;cursor:pointer;background:#121212;
  border:1px solid #2c2c2c}}
.pu h3{{font-size:13px;font-weight:500;color:#fff;margin-bottom:8px;font-family:monospace;letter-spacing:.03em;line-height:1.4}}
.pu-tags{{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}}
.pu-tag{{font-size:11px;padding:3px 9px;border-radius:4px;border:1px solid #2c2c2c;color:#aaa;background:#2a2a2a}}
.pu-tag.sat{{color:#ddd;border-color:#3a3a3a}}
.pu .meta{{font-size:12px;color:#888;margin-bottom:12px;line-height:1.8}}
.pu-footer{{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}}
.pu-nav{{display:flex;align-items:center;gap:6px}}
.pu-nav button{{
  background:#2a2a2a;border:1px solid #3a3a3a;color:#aaa;
  padding:6px 12px;border-radius:6px;cursor:pointer;font-size:12px;
  transition:all .15s;font-weight:500;
}}
.pu-nav button:hover{{background:#333;color:#fff;border-color:#555}}
.pu-nav button:disabled{{opacity:.25;cursor:default}}
.pu-nav .pu-count{{font-size:12px;color:#666;white-space:nowrap;min-width:44px;text-align:center}}
.pu-mosaic-btn{{
  width:100%;margin-top:8px;
  background:#1a2a1a;border:1px solid #2e7d4f44;color:#81c995;
  padding:7px 12px;border-radius:8px;font-size:12px;
  cursor:pointer;text-align:center;transition:all .15s;font-weight:500;letter-spacing:.01em;
}}
.pu-mosaic-btn:hover{{background:#1a3a1a;border-color:#2e7d4f88;color:#a5d6a7}}
.pu a{{
  font-size:12px;color:#42a5f5;text-decoration:none;
  padding:5px 12px;border:1px solid #42a5f522;border-radius:6px;transition:all .15s;font-weight:500;
}}
.pu a:hover{{background:#42a5f512;border-color:#42a5f544}}
.pu-tag-unscanned{{color:#ffa726;border-color:#ffa72633;background:#ffa7260a}}
.pu-tag-published{{color:#66bb6a;border-color:#66bb6a33;background:#66bb6a0a}}
.pu-unscanned-badge{{
  width:100%;background:#1a1200;border:1px dashed #ffa72633;border-radius:8px;
  color:#ffa726;font-size:12px;text-align:center;padding:12px;margin-bottom:12px;
  font-weight:500;letter-spacing:.02em;
}}
.pu-unscanned-label{{font-size:11px;color:#888}}
.leaflet-control-zoom{{border:1px solid #2c2c2c!important;border-radius:8px!important;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.5)!important}}
.leaflet-control-zoom a{{
  background:#1e1e1e!important;color:#aaa!important;border-color:#2c2c2c!important;
  width:32px!important;height:32px!important;line-height:32px!important;font-size:16px!important;
}}
.leaflet-control-zoom a:hover{{background:#2a2a2a!important;color:#fff!important}}
.leaflet-control-attribution{{background:rgba(0,0,0,.5)!important;color:#444!important;font-size:10px!important}}
.leaflet-control-attribution a{{color:#444!important}}

/* ── Narrow screens (must stay last: these override the base rules above) ──
   #filters is nowrap by design; on a phone that pushed List/Globe/basemaps
   off-screen with no way to reach them. Wrap rather than scroll, because
   .dd-panel dropdowns are absolutely positioned inside #filters and an
   overflow-x:auto here would clip them vertically. */
/* 1280px, not 900: the toolbar has grown (Cart, List, Frame order) and needs
   ~1270px on one row, so anything narrower was clipping controls unreachably */
@media (max-width:1280px){{
  #header{{padding:8px 12px;gap:10px}}
  #filters{{flex-wrap:wrap;padding:8px 12px}}
  #reset-btn{{margin-left:0}}
  /* wrap too — it's a nested flex row, so wrapping #filters alone left it
     overflowing (425px of buttons in a 390px viewport) */
  #view-group{{margin-left:0;flex-wrap:wrap}}
  #search-wrap{{margin-left:0;width:100%}}
  #search{{width:100%}}
}}
/* Phone-only pieces; hidden on larger screens */
#m-bar,#m-filters,#sb-grip{{display:none}}

/* Phones: a slim top bar, the map as the main thing, results in a bottom sheet */
@media (max-width:700px){{
  body{{height:100dvh}}
  #header{{padding:8px 12px;gap:8px;flex-wrap:wrap;align-items:center}}
  #header h1{{font-size:14px;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}}
  #header h1 span,#stats{{display:none}}
  #m-filters{{display:inline-flex;align-items:center;gap:6px;background:#2a2a2a;border:1px solid #3a3a3a;
    color:#ddd;border-radius:8px;padding:0 14px;font-size:13px;cursor:pointer;font-family:inherit}}
  body.m-filters-open #m-filters{{background:#1a3a5c;border-color:#42a5f5;color:#fff}}
  #search-wrap{{order:3;flex-basis:100%;width:100%}}
  #search{{font-size:16px;padding:10px 12px 10px 34px}}
  #search-results{{left:0;right:0;width:auto}}

  /* The filter toolbar opens as a panel over the map instead of eating the top of it */
  #filters{{display:none;position:fixed;left:0;right:0;top:var(--m-head,92px);z-index:1500;
    padding:10px 12px;box-shadow:0 12px 30px rgba(0,0,0,.7);max-height:calc(100dvh - var(--m-head,92px) - 60px)}}
  body.m-filters-open #filters{{display:flex}}
  .dd-panel{{max-width:calc(100vw - 16px);left:8px!important}}

  /* Queue / List / Globe / basemap move to a thumb-reach bar at the bottom */
  #m-bar{{display:flex;flex:none;gap:6px;overflow-x:auto;-webkit-overflow-scrolling:touch;
    background:#1e1e1e;border-top:1px solid #2c2c2c;z-index:1000;
    padding:6px 8px calc(6px + env(safe-area-inset-bottom))}}
  #m-bar #view-group{{margin-left:0;flex-wrap:nowrap;gap:6px}}
  #m-bar #view-group > *{{flex:none}}

  /* Results become a bottom sheet over the map; tap the handle to make it taller */
  #sidebar{{position:absolute;left:0;right:0;bottom:0;top:auto;width:auto;height:46%;
    border-left:none;border-top:1px solid #3a3a3a;border-radius:16px 16px 0 0;
    box-shadow:0 -10px 30px rgba(0,0,0,.6);z-index:1200;transition:height .2s}}
  #sidebar.tall{{height:88%}}
  #sb-grip{{display:block;flex:none;height:32px;cursor:grab;position:relative;touch-action:none}}
  #sb-grip::before{{content:'';position:absolute;left:50%;top:13px;width:44px;height:5px;
    margin-left:-22px;border-radius:3px;background:#555}}
  #sidebar.dragging{{transition:none}}
  #sidebar.open{{animation:sheetUp .22s ease-out}}
  @keyframes sheetUp{{from{{transform:translateY(28px)}}}}
  #sidebar{{overflow:hidden}}
  #sb-head{{padding-top:2px}}

  /* A little more finish on the bottom bar and the result rows */
  #m-bar{{background:rgba(24,24,24,.96);backdrop-filter:blur(8px);gap:8px}}
  #m-bar button{{border-radius:10px;font-weight:500;padding:0 14px}}
  #m-bar #view-group > div{{gap:6px}}
  #header{{background:rgba(30,30,30,.97)}}
  #header h1{{font-weight:600;letter-spacing:.01em}}
  #m-filters{{font-weight:500}}
  .sb-item{{border-radius:10px;margin-bottom:2px}}
  .sb-item:active{{background:#1a3a5c}}
  .sb-id{{font-size:12px}}
  .sb-sub{{font-size:12px}}
  #sb-detail-bar{{padding:6px 12px 10px}}
  #counter{{box-shadow:0 2px 10px rgba(0,0,0,.5);backdrop-filter:blur(6px)}}

  /* Easier to hit */
  button,select{{min-height:40px}}
  input,select{{font-size:16px}}
  .sb-item{{padding:12px 8px}}
  .leaflet-control-zoom{{display:none}}
  #usgs-status{{display:none}}
  #counter{{max-width:calc(100% - 24px)}}

  /* Modals use the whole screen */
  #cart-box{{width:100%;max-width:100%;height:100%;max-height:100%;border-radius:0;padding:16px 14px}}
  #cart-modal{{align-items:stretch}}
  #dl-box{{width:94vw;max-width:94vw}}
  .bd-creds,.cart-range .cr-row{{flex-direction:column}}
  .cart-actions{{flex-wrap:wrap}}
}}
</style>
</head>
<body>

<div id="header">
  <h1>🛰 Declassified Satellite <span>Available Downloads</span></h1>
  <button id="m-filters" type="button">☰ Filters</button>
  <div id="stats">{counts_html} &nbsp;·&nbsp; Updated <strong>{generated[:10]}</strong></div>
  <div id="search-wrap">
    <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg>
    <input id="search" type="text" placeholder="Search place, entity ID or lat, lon…" autocomplete="off" />
    <div id="search-results"></div>
  </div>
</div>

<div id="filters">

  <!-- Satellite dropdown -->
  <button class="tb-btn" id="tb-sat">Satellite <span class="tb-caret">▾</span></button>
  <div class="dd-panel" id="dd-sat" style="left:16px">
    <div class="dd-inner">
      <div class="dd-head"><div class="dd-label">Satellite system</div><button class="dd-clear" data-target="sat">Clear</button></div>
      <div class="dd-chips">
        {sat_buttons}
      </div>
      <hr class="dd-divider">
      <div style="display:flex;gap:4px">
        <button class="sat-quick" id="sat-all">All</button>
        <button class="sat-quick" id="sat-none">None</button>
      </div>
    </div>
  </div>

  <!-- Camera dropdown -->
  <button class="tb-btn" id="tb-cam">Camera <span class="tb-caret">▾</span></button>
  <div class="dd-panel" id="dd-cam">
    <div class="dd-inner">
      <div class="dd-head"><div class="dd-label">Camera type</div><button class="dd-clear" data-target="cam">Clear</button></div>
      <div class="dd-chips">{camera_chips_html}</div>
    </div>
  </div>

  <!-- Date dropdown -->
  <button class="tb-btn" id="tb-date">Date <span class="tb-caret">▾</span></button>
  <div class="dd-panel" id="dd-date">
    <div class="dd-inner">
      <div class="dd-head"><div class="dd-label">Exact date range</div><button class="dd-clear" data-target="date">Clear</button></div>
      <div class="date-row">
        <input type="date" class="date-input" id="date-lo" value="{date_min}" min="{date_min}" max="{date_max}">
        <span class="date-sep">→</span>
        <input type="date" class="date-input" id="date-hi" value="{date_max}" min="{date_min}" max="{date_max}">
      </div>
      <hr class="dd-divider">
      <div class="dd-label">Year range</div>
      <div id="yr-histogram"></div>
      <div class="slider-row">
        <span class="yr-val" id="yr-lo">{year_min}</span>
        <div class="slider-wrap" id="slider-wrap">
          <div id="slider-track"></div>
          <div id="slider-fill"></div>
          <div class="thumb" id="thumb-lo"></div>
          <div class="thumb" id="thumb-hi"></div>
        </div>
        <span class="yr-val" id="yr-hi">{year_max}</span>
      </div>
    </div>
  </div>

  <!-- Missions dropdown -->
  <button class="tb-btn" id="tb-mission">Missions <span class="tb-caret">▾</span></button>
  <div class="dd-panel" id="dd-mission" style="max-height:420px;overflow-y:auto">
    <div class="dd-inner">
      <div class="dd-head" style="margin-bottom:10px"><div class="dd-label">Mission</div><button class="dd-clear" data-target="mission">Clear</button></div>
      {mission_sections_html}
    </div>
  </div>

  <!-- Frame order dropdown -->
  <button class="tb-btn" id="tb-frame">⏱ Frame order <span class="tb-caret">▾</span></button>
  <div class="dd-panel" id="dd-frame">
    <div class="dd-inner">
      <div class="dd-head"><div class="dd-label">Position in mission</div><button class="dd-clear" data-target="frame">Clear</button></div>
      <div class="fr-slider" id="fr-slider">
        <div class="fr-track"></div><div class="fr-fill"></div>
      </div>
      <div class="fr-ticks"><span>start</span><span id="fr-read">all frames</span><span>end</span></div>
      <div class="dd-chips" style="margin-top:12px">
        <button class="rc-btn" data-frame="10">First 10%</button>
        <button class="rc-btn" data-frame="25">First 25%</button>
        <button class="rc-btn" data-frame="50">First half</button>
        <button class="rc-btn" data-frame="100">All</button>
      </div>
      <hr class="dd-divider">
      <div class="dd-note">Orders each mission by acquisition date, then by the flight sequence in the scene ID,
        and keeps the chosen slice. Useful when a camera degraded in flight — narrow to the earliest frames.
        Applied per mission, so it works with several selected at once.</div>
    </div>
  </div>

  <!-- Recently available dropdown -->
  <button class="tb-btn" id="tb-recent">🆕 Recently available <span class="tb-caret">▾</span></button>
  <div class="dd-panel" id="dd-recent">
    <div class="dd-inner">
      <div class="dd-head"><div class="dd-label">Became downloadable within</div><button class="dd-clear" data-target="recent">Clear</button></div>
      <div class="dd-chips" id="recent-chips">
        <button class="rc-btn" data-days="1">24 hours</button>
        <button class="rc-btn" data-days="7">7 days</button>
        <button class="rc-btn" data-days="30">30 days</button>
        <button class="rc-btn" data-days="90">90 days</button>
      </div>
      <hr class="dd-divider">
      <div class="dd-note">Based on when the USGS monitor first saw each scene available. Scenes present at launch are dated {avail_seed}.</div>
    </div>
  </div>

  <!-- Unscanned toggle -->
  <button id="unscanned-toggle" class="on" title="Frames whose film hasn't been scanned yet: they have a footprint but no downloadable image">
    <span class="unscanned-dot"></span>
    Hide unscanned
  </button>

  <!-- Area search -->
  <button id="area-open" class="tb-btn" title="Show only the scenes in an area you pick, including unscanned ones">⌖ Search area</button>

  <!-- Published toggle -->
  <button id="published-toggle">
    <span class="published-dot"></span>
    Hide published
  </button>

  <button id="poor-toggle" title="Hide scenes marked as poor quality">⚠ Hide poor quality</button>

  <!-- Basemap dropdown -->
  <button id="reset-btn" title="Unselect all satellites and clear every filter">Unselect all</button>
  <div id="view-group">
    <button id="cart-btn" class="bm-btn" title="Download queue — build a batch download script">⬇ Queue</button>
    <button id="sb-toggle" class="bm-btn" title="List the scenes drawn on the map">☰ List</button>
    <button id="globe-btn" class="bm-btn" title="Switch to globe view">🌐 Globe</button>
    <span style="width:1px;height:16px;background:#3a3a3a;margin:0 2px;display:inline-block"></span>
    <select id="bm-select" class="bm-select" title="Basemap" aria-label="Basemap">
      <option value="dark">Dark</option>
      <option value="satellite">Satellite</option>
      <option value="hybrid">Hybrid</option>
      <option value="osm">OSM</option>
    </select>
  </div>
</div>

<div id="filter-summary"></div>

<div id="stage">

<!-- globe.gl takes over #globe-container and replaces its children, so the
     overlays must live outside it or they get destroyed on mount -->
<div id="globe-wrap">
  <div id="globe-container"></div>
  <div id="globe-hud"><span id="globe-count"></span></div>
  <div id="globe-too-many">
    <strong id="globe-too-many-count"></strong>
    <p>Too many scenes to draw on the globe.<br>Filter down to under 3,000 to see footprints.</p>
  </div>
</div>

<div id="map">
  <div id="empty-state">
    <p>No scenes selected</p>
    <small>Choose a satellite type to show footprints</small>
  </div>

  <div id="passbar" title="Step through the passes over this part of the map">
    <button id="pass-prev" aria-label="Previous pass">&#8249;</button>
    <div id="pass-label"></div>
    <button id="pass-next" aria-label="Next pass">&#8250;</button>
    <button id="pass-x" aria-label="Stop stepping through passes" title="Clear highlight">&#10005;</button>
  </div>
  <div id="counter">0 of {total:,} scenes</div>

  <!-- Overlays button -->
  <button id="ov-toggle">
    <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
      <path d="M1 3h10M1 6h10M1 9h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
    </svg>
    Overlays
    <svg width="10" height="10" viewBox="0 0 10 10" fill="none">
      <path d="M2 3.5L5 6.5L8 3.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
    </svg>
  </button>
  <div id="ov-panel">
    <button class="ov-btn" data-ov="airbases"><span class="ov-icon">✈</span>Military Airbases<span class="ov-badge" id="badge-airbases"></span></button>
    <button class="ov-btn" data-ov="silos"><span class="ov-icon">🚀</span>ICBM / Missile Sites<span class="ov-badge" id="badge-silos"></span></button>
    <button class="ov-btn" data-ov="nuclear"><span class="ov-icon">☢️</span>Nuclear Power Plants<span class="ov-badge" id="badge-nuclear"></span></button>
    <button class="ov-btn" data-ov="naval"><span class="ov-icon">⚓</span>Naval Bases<span class="ov-badge" id="badge-naval"></span></button>
    <button class="ov-btn" data-ov="spaceport"><span class="ov-icon">🛰️</span>Spaceports / Launch<span class="ov-badge" id="badge-spaceport"></span></button>
    <button class="ov-btn" data-ov="testsite"><span class="ov-icon">💥</span>Nuclear Test Sites<span class="ov-badge" id="badge-testsite"></span></button>
    <button class="ov-btn" id="ov-cover" style="display:none" title="Hide every image footprint that doesn't cover at least one of the selected points"><span class="ov-icon">◎</span>Only images covering these points<span class="ov-badge" id="ov-cover-n"></span></button>
  </div>

  <div id="area-panel">
    <div class="area-sec">
      <div class="ov-section">Search an area</div>
      <div id="area-status">Shows only the scenes in the area you pick. About 700,000 unscanned frames exist, so those load on demand.</div>
      <div class="area-row">
        <button class="area-btn" id="area-view" title="Load the unscanned scenes under the current screen">This view</button>
        <button class="area-btn" id="area-box" title="Drag a box on the map">Draw box</button>
        <button class="area-btn" id="area-point" title="Click a spot: scenes covering that point">Drop point</button>
      </div>
      <label class="area-opt"><input type="checkbox" id="area-scanned" checked> Include scanned scenes</label>
      <button class="ov-btn" id="area-clear" style="display:none">✕ Clear area search</button>
    </div>
  </div>

  <!-- USGS status -->
  <div id="usgs-status" class="checking" title="USGS EarthExplorer API — checks every 60s">
    <span id="status-dot"></span>
    <span id="status-label">USGS …</span>
  </div>

</div>

<!-- Right sidebar — scenes currently drawn on the map -->
<aside id="sidebar">
  <div id="sb-grip" title="Drag handle: tap to expand or shrink"></div>
  <div id="sb-head">
    <div>
      <div id="sb-title">Scenes on map</div>
      <div id="sb-count">—</div>
    </div>
    <button id="sb-close" title="Close panel">✕</button>
  </div>
  <div id="sb-controls">
    <select id="sb-sort">
      <option value="date-desc">Newest acquired first</option>
      <option value="date-asc">Oldest acquired first</option>
      <option value="seq-asc">Frame order (earliest first)</option>
      <option value="avail-desc">Recently available first</option>
      <option value="sat-asc">Satellite</option>
      <option value="mission-asc">Mission</option>
    </select>
    <label id="sb-inview-wrap">
      <input type="checkbox" id="sb-inview"> Only scenes in current view
    </label>
    <button id="sb-queue-all" title="Add every downloadable scene in this list to the download queue">＋ Queue all</button>
  </div>
  <div id="sb-list"></div>
  <button id="sb-more">Load more</button>
  <div id="sb-detail">
    <div id="sb-detail-bar">
      <button id="sb-back">&larr; Back to results</button>
      <button id="sb-close2" title="Close panel">✕</button>
    </div>
    <div id="sb-detail-body"></div>
  </div>
</aside>

</div><!-- /#stage -->

<!-- Download modal (outside map, fixed overlay) -->
<div id="dl-modal">
  <div id="dl-box">
    <h4>Download Scene</h4>
    <div class="dl-sub" id="dl-scene-id">—</div>
    <div class="dl-field"><label>USGS Username</label><input id="dl-user" type="text" placeholder="EarthExplorer username" autocomplete="username"/></div>
    <div class="dl-field"><label>M2M App Token</label><input id="dl-token" type="password" placeholder="application token (not password)" autocomplete="off"/></div>
    <div id="dl-status"></div>
    <label id="dl-save-creds"><input type="checkbox" id="dl-remember"> Remember credentials in this browser</label>
    <div class="dl-actions">
      <button id="dl-go">⬇ Download</button>
      <button id="dl-cancel">Cancel</button>
    </div>
  </div>
</div>

<!-- Download queue modal -->
<div id="cart-modal">
  <div id="cart-box">
    <div class="cart-head">
      <h4>Download queue <span id="cart-count-lbl"></span></h4>
      <button id="cart-close" title="Close">✕</button>
    </div>
    <div id="cart-summary"></div>
    <div id="cart-list"></div>
    <div id="cart-empty">Your download queue is empty.<br>Click a scene and press <strong>＋ Queue</strong>, or add scenes from the List panel.</div>
    <div class="cart-range">
      <div class="cr-title">Add a frame range</div>
      <div class="cr-row">
        <input id="cr-start" type="text" placeholder="Start ID  e.g. DS1025-1055DA130" autocomplete="off" spellcheck="false">
        <input id="cr-end" type="text" placeholder="End ID  e.g. DS1025-1055DA144" autocomplete="off" spellcheck="false">
        <button id="cr-add">Add range</button>
      </div>
      <div id="cr-msg">Same mission and camera, consecutive frames. Missing frames are skipped.</div>
    </div>
    <div class="cart-opts">
      <label><input type="checkbox" id="opt-extras" checked> Also save metadata, a preview image and a footprint overlay (KML) for each scene</label>
      <label><input type="checkbox" id="opt-unzip" checked> Unzip each download (script only; the in-browser download keeps the .zip)</label>
    </div>
    <div id="bd">
      <div class="bd-title">Download to a folder</div>
      <div id="bd-nofolder">Choosing a folder needs Chrome or Edge. In this browser the files go to your normal Downloads folder, one after another.</div>
      <div class="bd-folderrow">
        <button id="bd-pick">📁 Choose folder…</button>
        <span id="bd-folder">No folder chosen</span>
      </div>
      <div class="bd-creds">
        <input id="bd-user" type="text" placeholder="USGS username" autocomplete="username" spellcheck="false">
        <input id="bd-token" type="password" placeholder="M2M application token" autocomplete="off">
      </div>
      <label class="bd-rem"><input type="checkbox" id="bd-remember"> Remember my login in this browser</label>
      <div class="bd-go">
        <button id="bd-start">⬇ Download all</button>
        <button id="bd-retry" style="display:none">↻ Retry failed</button>
        <button id="bd-stop" disabled>Stop</button>
      </div>
      <div id="bd-bar"><i></i></div>
      <div id="bd-status"></div>
      <div id="bd-log"></div>
    </div>
    <div class="cart-note">
      Downloads each queued scene from USGS M2M into its own folder. It skips scenes already in the folder, so you can stop and carry on later.
      You'll need a free M2M application token — <a href="https://ers.cr.usgs.gov/" target="_blank">get one ↗</a>.
      Prefer to run it on your own machine? The script does the same with no packages required.
    </div>
    <div class="cart-actions">
      <button id="cart-dl-script">Script (.py)</button>
      <button id="cart-csv" title="The queue as a spreadsheet">CSV</button>
      <button id="cart-copy">Copy</button>
      <button id="cart-clear">Clear</button>
    </div>
  </div>
</div>

<script>
let GEOJSON     = {{type:'FeatureCollection', features:[]}};  // populated from DATA_URL at load
// Same-origin path served by a Pages Function reading a private R2 bucket.
// Same origin means no CORS, so no other site's JavaScript can fetch it.
const DATA_URL  = '/data/scenes.geojson';
const DS_COLORS = {ds_colors_json};
// Rebuilt client-side instead of being stored on all 107k features
const DS_LABELS = {ds_labels_json};
const DS_EE_IDS = {ds_ee_json};
const eeUrl = p => 'https://earthexplorer.usgs.gov/scene/metadata/full/'
                   + (DS_EE_IDS[p.dataset] || p.dataset) + '/' + p.entityId + '/';
const DL_SCRIPT_TEMPLATE = {dl_script_json};
const YEAR_MIN  = {year_min};
const YEAR_MAX  = {year_max};
const YEAR_COUNTS = {year_counts_json};
const AVAIL_SEED = "{avail_seed}";  // backfill date; firstSeen == this means "available since ≤ this"

// ── Leaflet ───────────────────────────────────────────────────────────────────
const map = L.map('map', {{center:[35,30], zoom:2, preferCanvas:true, zoomControl:true}});

const BASEMAPS = {{
  dark:      L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{{z}}/{{y}}/{{x}}',
               {{attribution:'© Esri, HERE, Garmin, © OpenStreetMap contributors', maxZoom:19, maxNativeZoom:16}}),
  satellite: L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',
               {{attribution:'© Esri © USGS', maxZoom:19}}),
  hybrid:    [
    L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}',
      {{attribution:'© Esri © USGS', maxZoom:19}}),
    L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{{z}}/{{y}}/{{x}}',
      {{opacity:0.7, maxZoom:19}})
  ],
  osm:       L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',
               {{attribution:'© OpenStreetMap contributors', maxZoom:19}})
}};
let activeBmLayers = [];
let currentBm = 'dark';
// Declared up here on purpose: setBasemap() runs at load and reaches these via
// applyGlobeBasemap(). Declaring them further down put them in the temporal
// dead zone, and the ReferenceError took the rest of the script with it.
let globeMode = false;
let globeInstance = null;
let pendingGlobePov = null;   // view restored from the URL, applied once the globe exists

// The globe can draw the same slippy tiles as the flat map, which is far
// sharper than a single 2048x1024 texture for the whole planet.
const GLOBE_TILES = {{
  dark:      (x, y, l) => `https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/${{l}}/${{y}}/${{x}}`,
  satellite: (x, y, l) => `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${{l}}/${{y}}/${{x}}`,
  hybrid:    (x, y, l) => `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${{l}}/${{y}}/${{x}}`,
  osm:       (x, y, l) => `https://${{'abc'[Math.abs(x + y) % 3]}}.tile.openstreetmap.org/${{l}}/${{x}}/${{y}}.png`
}};
function applyGlobeBasemap() {{
  if (!globeInstance) return;
  const fn = GLOBE_TILES[currentBm] || GLOBE_TILES.dark;
  // Cached tiles are keyed by position, not by source, so swapping the URL
  // alone left the old basemap on screen until you happened to drag somewhere
  // new. Clearing the cache makes it refetch the current view immediately.
  try {{ globeInstance.globeTileEngineClearCache(); }} catch (e) {{}}
  globeInstance.globeImageUrl(null).globeTileEngineUrl(fn);
}}

function setBasemap(key) {{
  const bm = BASEMAPS[key];
  if (!bm) return;              // ignore .bm-btn styled buttons that aren't basemaps
  activeBmLayers.forEach(l => map.removeLayer(l));
  activeBmLayers = [];
  const arr = Array.isArray(bm) ? bm : [bm];
  // Add in order: first layer goes furthest back
  arr.forEach(l => l.addTo(map));
  arr[0].bringToBack();          // imagery always at the very back
  activeBmLayers = [...arr];
  // Only real basemap buttons own the 'on' state here — #globe-btn and
  // #sb-toggle share the .bm-btn look but manage their own toggle state.
  document.querySelectorAll('.bm-btn[data-bm]').forEach(b => b.classList.toggle('on', b.dataset.bm===key));
  currentBm = key;
  const bmSel = document.getElementById('bm-select');
  if (bmSel) bmSel.value = key;
  applyGlobeBasemap();   // keep the globe on the same basemap
}}
setBasemap('dark');
// Ensure Leaflet knows the correct map size after initial render
setTimeout(() => map.invalidateSize(), 100);

// ── Filter state ──────────────────────────────────────────────────────────────
const SAT_MISSION_MAP = {sat_mission_map_str};
const MISSION_DATES   = {mission_dates_str};
const SAT_DS = {{
  "KH-1":"corona2","KH-2":"corona2","KH-3":"corona2",
  "KH-4":"corona2","KH-4A":"corona2","KH-4B":"corona2",
  "KH-5 (ARGON)":"corona2","KH-6 (LANYARD)":"corona2",
  "KH-7 (GAMBIT)":"declassii",
  "KH-9 Mapping Camera":"declassii",
  "KH-9 (HEXAGON)":"declassiii"
}};
const satActive = {{}};
// Nothing selected on load — user picks what they want
document.querySelectorAll('.sat-btn').forEach(b => {{
  satActive[b.dataset.sat] = false;
}});

const MISSIONS_BY_DS = {missions_json_str};
let yearLo = YEAR_MIN, yearHi = YEAR_MAX, yearFiltering = false, searchQ = '';
let dateLo = '', dateHi = '';
let filterMMDD = ''; // MM-DD only filter (ignores year)

// Mission state: null = all on, Set = only these missions active
const missionActive = {{}};
Object.keys(MISSIONS_BY_DS).forEach(ds => {{ missionActive[ds] = null; }});

// Camera state keyed by "dataset|camera"
const cameraActive = {{}};
document.querySelectorAll('.cam-btn').forEach(b => {{
  cameraActive[b.dataset.ds + '|' + b.dataset.cam] = true;
}});

let showUnscanned = true;   // unscanned film is shown by default; the toggle hides it
// "Only footprints covering the selected overlay points". Declared up here with the
// other filter state because buildLayers() reads them.
const ovPoints = {{}};             // overlay category -> [{{lat, lon, n}}] while that overlay is on
let ovCoverOnly = false;
let ovGrid = new Map();          // 1-degree cell -> points, so a footprint only checks nearby points
let ovCoverMemo = new Map();     // entityId -> covers any point; cleared when the point set changes
let areaMode = null;             // 'box' | 'point' while waiting for the user to pick an area
const QUEUE_HASH = location.hash.startsWith('#queue=') ? location.hash.slice(7) : '';
let areaFilter = null;           // {{w,s,e,n,pt,scanned}} while an area search is limiting the map
let hidePublished = false;
// Poor-quality marks are shared: stored by the Worker, keyed by entity ID.
let QUALITY = {{}}, hidePoor = false;
const Q_REASONS = ['Out of focus', 'Cloud cover', 'Film damage', 'Over/under exposed', 'Other'];
const qEsc = t => String(t).replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
let recentDays = 0;   // 0 = off; else filter to scenes that became downloadable within N days
// Frame-order window, as a percentage of each mission's flight sequence
let frameLo = 0, frameHi = 100;
let dateFilter = null;
// (globeMode / globeInstance are declared above, near setBasemap)

// ── Layers ────────────────────────────────────────────────────────────────────
const layers = {{}};
let visibleFeats = [];

function styleFor(ds) {{
  const c = DS_COLORS[ds] || '#fff';
  return {{color:c, weight:1, fillColor:c, fillOpacity:0.13}};
}}
function styleHover(ds) {{
  const c = DS_COLORS[ds] || '#fff';
  return {{color:c, weight:2, fillColor:c, fillOpacity:0.42}};
}}
function styleUnscanned() {{
  return {{color:'#ffa726', weight:1.2, fillColor:'#ffa726', fillOpacity:0.07,
           dashArray:'4 4'}};
}}
function styleUnscannedHover() {{
  return {{color:'#ffa726', weight:2, fillColor:'#ffa726', fillOpacity:0.15,
           dashArray:'4 4'}};
}}

// Does a scene pass the current filters? anyDate leaves out the date, year and
// mission filters, which is what the next / previous pass stepper looks through.
function matchesFilters(f, anyDate) {{
    const p = f.properties;
    if (areaFilter && !inAreaFilter(f)) return false;
    if (ovCoverOnly && ovCoverActive() && !coversOverlay(f)) return false;
    if (hidePoor && QUALITY[p.entityId]) return false;

    // Unscanned frames follow the same filters as everything else (satellite,
    // dates, mission, camera, search). Only two filters can't apply to them:
    // film that isn't scanned is never "recently available" or "published".
    if (p.scanned === false) {{
      if (!showUnscanned) return false;
      if (recentDays > 0) return false;
    }} else if (hidePublished && p.published) return false;
    if (!satActive[p.satellite]) return false;

    // Recently-available filter (based on when the scene became downloadable).
    // Only genuine new scenes count — those seen after the initial backfill run.
    if (recentDays > 0) {{
      const fsa = p.firstSeenAvailable;
      if (!fsa || fsa <= AVAIL_SEED) return false;
      const cutoff = Date.now() - recentDays * 86400000;
      if (Date.parse(fsa + 'T00:00:00Z') < cutoff) return false;
    }}

    // Year slider
    if (!anyDate && yearFiltering && p.year !== null && (p.year < yearLo || p.year > yearHi)) return false;

    // Exact date range
    const acq = (p.acquisitionDate || '').slice(0, 10);
    if (!anyDate && dateLo && acq && acq < dateLo) return false;
    if (!anyDate && dateHi && acq && acq > dateHi) return false;

    // Month-day only filter (cross-year)
    if (!anyDate && filterMMDD && acq && acq.slice(5) !== filterMMDD) return false;

    // Exact date (mosaic mode)
    if (!anyDate && dateFilter && acq !== dateFilter) return false;

    // Mission filter
    const ms = missionActive[p.dataset];
    if (!anyDate && ms !== null && p.mission && !ms.has(p.mission)) return false;

    // Camera filter
    if (p.camera) {{
      const key = p.dataset + '|' + p.camera;
      if (key in cameraActive && cameraActive[key] === false) return false;
    }}

    // Search
    if (searchQ) {{
      const q = searchQ.toLowerCase();
      if (!p.entityId.toLowerCase().includes(q) && !(p.displayId||'').toLowerCase().includes(q)) return false;
    }}
    return true;
}}

// Frame-order window — applied last, over whatever the other filters left.
// Ranked within each mission separately, since frame 1 of two different
// missions aren't comparable; "the first 25%" then means the first 25% of
// every mission on screen.
function frameWindow(feats) {{
  if (frameLo > 0 || frameHi < 100) {{
    const groups = {{}};
    for (const f of feats) {{
      const p = f.properties;
      const k = p.dataset + '|' + (p.mission || '?');
      (groups[k] = groups[k] || []).push(f);
    }}
    const keep = new Set();
    for (const g of Object.values(groups)) {{
      g.sort(seqCompare);
      const lo = Math.floor(g.length * frameLo / 100);
      const hi = Math.ceil(g.length * frameHi / 100);
      for (let i = lo; i < hi; i++) keep.add(g[i]);
    }}
    feats = feats.filter(f => keep.has(f));
  }}
  return feats;
}}

// Are the date or mission filters narrowing the search?
function dateNarrowed() {{
  return yearFiltering || !!dateLo || !!dateHi || !!filterMMDD || !!dateFilter ||
         Object.values(missionActive).some(ms => ms !== null);
}}

function buildLayers() {{
  Object.values(layers).forEach(l => {{ try {{ map.removeLayer(l); }} catch(e) {{}} }});
  visibleFeats = [];

  let feats = frameWindow(GEOJSON.features.filter(f => matchesFilters(f)));

  const byDs = {{}};
  const unscannedFeats = [];
  feats.forEach(f => {{
    if (f.properties.scanned === false) {{
      unscannedFeats.push(f);
    }} else {{
      const ds = f.properties.dataset;
      if (!byDs[ds]) byDs[ds] = [];
      byDs[ds].push(f);
    }}
  }});

  Object.entries(byDs).forEach(([ds, dsFeats]) => {{
    layers[ds] = L.geoJSON({{type:'FeatureCollection', features:dsFeats}}, {{
      style: () => styleFor(ds),
      onEachFeature: (feat, layer) => {{
        layer.on('mouseover', () => layer.setStyle(styleHover(feat.properties.dataset)));
        layer.on('mouseout',  () => layer.setStyle(styleFor(feat.properties.dataset)));
      }}
    }}).addTo(map);
  }});

  // Render unscanned as a separate dimmed dashed layer, underneath scanned
  if (unscannedFeats.length) {{
    layers['_unscanned'] = L.geoJSON({{type:'FeatureCollection', features:unscannedFeats}}, {{
      style: styleUnscanned,
      onEachFeature: (feat, layer) => {{
        layer.on('mouseover', () => layer.setStyle(styleUnscannedHover()));
        layer.on('mouseout',  () => layer.setStyle(styleUnscanned()));
      }}
    }}).addTo(map);
    // Push unscanned below scanned layers
    layers['_unscanned'].bringToBack();
  }}

  visibleFeats = feats;
  updateCounter(feats.length);
  updateToolbarState();
  updateFilterSummary();
  updateGlobe();
  updateSidebar(true);
}}

function updateCounter(n) {{
  const el = document.getElementById('counter');
  const total = GEOJSON.features.length;
  el.textContent = n.toLocaleString() + ' of ' + total.toLocaleString() + ' scenes';
  el.classList.toggle('has-scenes', n > 0);
  document.getElementById('empty-state').classList.toggle('hidden', n > 0);
  passReset();
}}

// ── Next / previous pass ──────────────────────────────────────────────────────
// A pass is every frame of one mission taken by one camera on one date, so each
// camera counts separately. The list is the passes that touch the part of the
// map on screen on any date (the date and mission filters don't limit it), oldest
// first. It is rebuilt when the filters change or you pan or zoom.
const passes = {{list: [], idx: -1, ignoreUntil: 0, timer: null, pool: null, shown: []}};
map.createPane('passPane').style.zIndex = 450;
const passRenderer = L.canvas({{pane: 'passPane'}});
let passLayer = null;
const passKey = p => [p.satellite || '', p.mission || '', p.camera || '', (p.acquisitionDate || '').slice(0, 10)].join('|');

function passCompute() {{
  const cur = passes.idx >= 0 && passes.list[passes.idx] ? passes.list[passes.idx].key : null;
  const by = new Map(), searched = new Set(visibleFeats);
  if (!passes.pool) passes.pool = dateNarrowed()
    ? frameWindow(GEOJSON.features.filter(f => matchesFilters(f, true))) : visibleFeats;
  for (const f of featsInView(passes.pool)) {{
    const p = f.properties, date = (p.acquisitionDate || '').slice(0, 10);
    if (!date) continue;
    const key = passKey(p);
    let g = by.get(key);
    if (!g) by.set(key, g = {{key, date, sat: p.satellite || '', mission: p.mission || '', camera: p.camera || '', n: 0}});
    g.n++;
    if (searched.has(f)) g.searched = true;
  }}
  passes.list = [...by.values()].sort((a, b) => a.date.localeCompare(b.date)
    || String(a.mission).localeCompare(String(b.mission), undefined, {{numeric: true}})
    || a.camera.localeCompare(b.camera));
  passes.idx = cur ? passes.list.findIndex(g => g.key === cur) : -1;
  if (passes.idx < 0) passClearLayer();
  passRender();
}}
function passClearLayer() {{
  if (passLayer) {{ map.removeLayer(passLayer); passLayer = null; }}
  passes.shown = [];
  document.getElementById('map').classList.remove('pass-on');
}}
function passRender() {{
  const bar = document.getElementById('passbar'), n = passes.list.length;
  bar.classList.toggle('show', n > 0);
  bar.classList.toggle('on', passes.idx >= 0);
  const g = passes.list[passes.idx];
  document.getElementById('pass-label').innerHTML = g
    ? '<b>Pass ' + (passes.idx + 1) + ' of ' + n + '</b><span>' + g.date + (g.sat ? ' · ' + g.sat : '') + (g.mission ? ' · Mission ' + g.mission : '') +
      (g.camera ? ' · ' + g.camera : '') + ' · ' + g.n + (g.n === 1 ? ' frame' : ' frames') + '</span>'
    : '<b>' + n.toLocaleString() + (n === 1 ? ' pass' : ' passes') + ' over this view</b><span>' +
      (dateNarrowed() ? '‹ › for earlier and later dates' : 'use ‹ › to step through') + '</span>';
  document.getElementById('pass-x').style.display = g ? '' : 'none';
}}
function passStep(dir) {{
  const n = passes.list.length;
  if (!n) return;
  if (passes.idx < 0) {{
    // Start next to the date you searched for: › goes later than it, ‹ earlier.
    const mine = dateNarrowed() ? passes.list.map((g, i) => g.searched ? i : -1).filter(i => i >= 0) : [];
    passes.idx = mine.length ? (dir > 0 ? mine[mine.length - 1] + 1 : mine[0] - 1 + n) % n
                             : (dir > 0 ? 0 : n - 1);
  }} else passes.idx = (passes.idx + dir + n) % n;
  const g = passes.list[passes.idx];
  const all = passes.pool.filter(f => passKey(f.properties) === g.key);
  passClearLayer();
  passes.shown = all;
  passLayer = L.geoJSON({{type: 'FeatureCollection', features: all}}, {{
    pane: 'passPane', renderer: passRenderer, interactive: false,
    style: {{color: '#ffd54f', weight: 2.5, fillColor: '#ffd54f', fillOpacity: 0.2}}
  }}).addTo(map);
  document.getElementById('map').classList.add('pass-on');
  passRender();   // the map stays where it is
}}
function passReset() {{   // the filters changed
  passes.idx = -1; passes.pool = null; passClearLayer(); passCompute();
}}
document.getElementById('pass-prev').addEventListener('click', () => passStep(-1));
document.getElementById('pass-next').addEventListener('click', () => passStep(1));
document.getElementById('pass-x').addEventListener('click', () => {{ passes.idx = -1; passClearLayer(); passRender(); }});
map.on('moveend', () => {{
  if (Date.now() < passes.ignoreUntil) return;
  clearTimeout(passes.timer); passes.timer = setTimeout(passCompute, 250);
}});

// ── Load scene data (external file keeps index.html small) ────────────────────
// Scene IDs encode a flight sequence after the mission number:
//   DS008003 016 DV 001  ->  mission, sequence segment, camera, frame
// Parsed here rather than stored, so it costs nothing in the served file.
const SEQ_PATS = {{
  corona2: [
    /^DS(\\d{{5}}A)(\\d{{3}})([A-Z]{{2}})(\\d+)$/,
    /^DS(\\d{{6}})(\\d{{3}})([A-Z]{{2}})(\\d+)$/,
    /^DS(\\d{{4}})-(\\d{{4}})([A-Z]{{2}})(\\d+)$/
  ],
  // Declass II ends in two 3-digit fields: frame, then a sub-frame counter
  // that is 001 on ~97% of scenes. Only the first is the frame number.
  declassii: [
    /^DZ[BC](\\d{{4}})-(\\d{{6}})([A-Z])(\\d{{3}})(\\d{{3}})$/,
    /^DZ[BC](\\d{{6}})(\\d{{5}})([A-Z])(\\d{{3}})(\\d{{3}})$/
  ],
  declassiii: [
    /^D3C(\\d+)-(\\d+)([A-Z])(\\d+)$/
  ]
}};
function parseSeq(entityId, dataset) {{
  const pats = SEQ_PATS[dataset] || [];
  for (const re of pats) {{
    const m = entityId.match(re);
    if (m) return {{seq: parseInt(m[2], 10), frame: parseInt(m[4], 10), code: m[3]}};
  }}
  return null;
}}

// USGS calls the digits+letter a "Direction Flag" (e.g. 053D): the digits are
// the revolution number, the letter the direction — D descending, A ascending.
// CORONA's two-letter codes are <direction><camera position>, so the direction
// is the first letter. On KH-4A/4B the flag is 4 digits: <recovery bucket 1-2>
// followed by the revolution.
function dirFlag(p) {{
  if (p.seq == null || !p.seqCode || p.seqCode.length !== 2) return null;
  const d = p.seqCode[0];
  if (d !== 'A' && d !== 'D') return null;
  const wide = p.seq > 999;                       // KH-4A/4B: bucket + rev
  const rev = wide ? p.seq % 1000 : p.seq;
  const bucket = wide ? Math.floor(p.seq / 1000) : null;
  return {{
    rev: rev, bucket: bucket, dir: d,
    label: d === 'A' ? 'ascending' : 'descending',
    flag: String(p.seq).padStart(3, '0') + d
  }};
}}

// True flight order. Date first: sequence segments are only reliable *within*
// a day (verified across the archive — segment alone is right ~60% of the time,
// date+segment is 100%). Unparsed scenes sort last rather than jumping the queue.
function seqCompare(a, b) {{
  const pa = a.properties, pb = b.properties;
  const da = pa.acquisitionDate || '', db = pb.acquisitionDate || '';
  if (da !== db) return da < db ? -1 : 1;
  const sa = pa.seq   == null ? Infinity : pa.seq,   sb = pb.seq   == null ? Infinity : pb.seq;
  if (sa !== sb) return sa - sb;
  const fa = pa.frame == null ? Infinity : pa.frame, fb = pb.frame == null ? Infinity : pb.frame;
  if (fa !== fb) return fa - fb;
  return (pa.entityId || '').localeCompare(pb.entityId || '');
}}

// `year`/`seq`/`frame` aren't stored per-feature; derive once so filters stay fast.
// The header's counts and date are baked into the page when the daily build runs, but
// the page only reaches the site when someone deploys, so it can lag by weeks. The data
// file records its own generation date and per-dataset counts, so show those instead.
function refreshStats() {{
  const m = GEOJSON && GEOJSON.metadata;
  const el = document.querySelectorAll('#stats strong');
  if (!m || el.length < 4) return;
  const c = m.counts || {{}};
  ['corona2', 'declassii', 'declassiii'].forEach((k, i) => {{
    if (typeof c[k] === 'number') el[i].textContent = c[k].toLocaleString();
  }});
  if (m.generated) el[3].textContent = String(m.generated).slice(0, 10);
}}

function hydrate(feats) {{
  for (const f of feats) {{
    const p = f.properties;
    const y = parseInt((p.acquisitionDate || '').slice(0, 4), 10);
    p.year = isNaN(y) ? null : y;
    const s = parseSeq(p.entityId || '', p.dataset);
    p.seq = s ? s.seq : null;
    p.frame = s ? s.frame : null;
    p.seqCode = s ? s.code : null;
  }}
}}

(function loadSceneData() {{
  const counter = document.getElementById('counter');
  counter.textContent = 'Loading scenes…';
  fetch(DATA_URL)
    .then(r => {{ if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); }})
    .then(data => {{ GEOJSON = data; hydrate(GEOJSON.features); buildLayers(); refreshStats(); importQueueFromHash(); }})
    .catch(err => {{
      console.error('Scene data load failed:', err);
      counter.textContent = 'Failed to load scenes — retrying…';
      setTimeout(loadSceneData, 5000);
    }});
}})();

// ── Multi-scene popup ─────────────────────────────────────────────────────────
function ptInPoly(ll, geom) {{
  const pt = [ll.lng, ll.lat];
  function inRing(pt, ring) {{
    let inside = false;
    for (let i=0,j=ring.length-1;i<ring.length;j=i++) {{
      const xi=ring[i][0],yi=ring[i][1],xj=ring[j][0],yj=ring[j][1];
      if (((yi>pt[1])!==(yj>pt[1])) && pt[0]<(xj-xi)*(pt[1]-yi)/(yj-yi)+xi) inside=!inside;
    }}
    return inside;
  }}
  function testPoly(rings) {{
    if (!inRing(pt,rings[0])) return false;
    for (let i=1;i<rings.length;i++) if (inRing(pt,rings[i])) return false;
    return true;
  }}
  if (geom.type==='Polygon') return testPoly(geom.coordinates);
  if (geom.type==='MultiPolygon') return geom.coordinates.some(p=>testPoly(p));
  return false;
}}

function polyArea(geom) {{
  function ra(ring) {{
    let a=0;
    for (let i=0,j=ring.length-1;i<ring.length;j=i++) a+=(ring[j][0]+ring[i][0])*(ring[j][1]-ring[i][1]);
    return Math.abs(a/2);
  }}
  if (geom.type==='Polygon') return ra(geom.coordinates[0]);
  if (geom.type==='MultiPolygon') return geom.coordinates.reduce((s,p)=>s+ra(p[0]),0);
  return 0;
}}

// Scene details render into the right-hand sidebar rather than a Leaflet popup.
const sbDetailBody = () => document.getElementById('sb-detail-body');
let puFeats=[], puIdx=0, highlightLayer=null;
let detailBackToHits = false;   // opened by a map click that hit several scenes

function highlightFootprint(feat) {{
  if (highlightLayer) {{ map.removeLayer(highlightLayer); highlightLayer=null; }}
  if (!feat) return;
  const c = DS_COLORS[feat.properties.dataset]||'#fff';
  highlightLayer = L.geoJSON(feat, {{
    style:{{color:'#ffffff', weight:2, fillColor:c, fillOpacity:0, dashArray:'5 4'}}
  }}).addTo(map);
}}

function renderPopup() {{
  highlightFootprint(puFeats[puIdx]);
  const p   = puFeats[puIdx].properties;
  const c   = DS_COLORS[p.dataset]||'#fff';
  const date = p.acquisitionDate ? p.acquisitionDate.slice(0,10) : '—';
  const dsShort = (DS_LABELS[p.dataset] || p.dataset).split('—')[0].trim();
  const isUnscanned = p.scanned === false;

  // Identity: mission + frame, and the USGS direction flag where we can read it
  let idBits = [];
  if (p.mission) idBits.push(`Mission ${{p.mission}}`);
  if (p.frame != null) idBits.push(`frame ${{String(p.frame).padStart(3,'0')}}`);
  if (p.camera) idBits.push(p.camera);
  let metaHtml = idBits.length ? `🎞 ${{idBits.join(' · ')}}<br>` : '';

  const df = dirFlag(p);
  if (df) {{
    metaHtml += `<span title="USGS Direction Flag — revolution number plus direction">`
      + `🧭 Rev ${{df.rev}} · ${{df.label}}`
      + (df.bucket ? ` · bucket ${{df.bucket}}` : '')
      + ` <span style="color:#555">(${{df.flag}})</span></span><br>`;
  }}

  // Availability metadata
  metaHtml += `📅 Acquired ${{date}}`;
  if (p.publishDate) metaHtml += `<br>📥 USGS published ${{p.publishDate}}`;
  const fsa = p.firstSeenAvailable;
  if (fsa && fsa > AVAIL_SEED) {{
    metaHtml += `<br><span style="color:#66bb6a">🆕 Newly available ${{fsa}}</span>`;
  }}

  const imgHtml = p.browse
    ? `<img class="pu-img" src="${{p.browse}}" onerror="this.style.display='none'" title="Click to view full image" onclick="window.open('${{p.browse}}','_blank')">`
    : isUnscanned
      ? `<div class="pu-unscanned-badge">No preview available</div>`
      : '';

  const nav = puFeats.length > 1 ? `
    <div class="pu-nav">
      <button id="pu-prev" ${{puIdx===0?'disabled':''}}>← Prev</button>
      <span class="pu-count">${{puIdx+1}} / ${{puFeats.length}}</span>
      <button id="pu-next" ${{puIdx===puFeats.length-1?'disabled':''}}>Next →</button>
    </div>` : '';

  const footerActions = isUnscanned
    ? `<a href="${{eeUrl(p)}}" target="_blank">EarthExplorer ↗</a>
       <span class="pu-unscanned-label">📷 Film not yet scanned</span>`
    : `<a href="${{eeUrl(p)}}" target="_blank">EarthExplorer ↗</a>
       <button class="pu-cart-btn" data-eid="${{p.entityId}}">${{cartHas(p.entityId) ? '✓ Queued' : '＋ Queue'}}</button>
       <button class="pu-dl-btn" data-eid="${{p.entityId}}" data-ds="${{p.dataset}}">⬇ Download</button>`;

  const mosaicDate = p.acquisitionDate?.slice(0,10) || '';
  const mosaicHtml = !isUnscanned && p.mission && p.camera
    ? `<button class="pu-mosaic-btn" data-sat="${{p.satellite}}" data-ds="${{p.dataset}}" data-mission="${{p.mission}}" data-cam="${{p.camera}}" data-date="${{mosaicDate}}">⊞ Mission ${{p.mission}} · ${{p.camera}}${{mosaicDate ? ' · '+mosaicDate : ''}}</button>`
    : '';

  sbDetailBody().innerHTML = `<div class="pu">
    ${{imgHtml}}
    <h3>${{p.entityId}}</h3>
    <div class="pu-tags">
      <span class="pu-tag sat">${{p.satellite}}</span>
      <span class="pu-tag" style="color:${{c}}99;border-color:${{c}}28">${{dsShort}}</span>
      ${{isUnscanned ? '<span class="pu-tag pu-tag-unscanned">Unscanned</span>' : ''}}
      ${{p.published ? '<span class="pu-tag pu-tag-published">✓ On SFS</span>' : ''}}
      ${{QUALITY[p.entityId] ? '<span class="pu-tag poor">⚠ ' + qEsc(QUALITY[p.entityId].reason) + '</span>' : ''}}
    </div>
    ${{QUALITY[p.entityId] && QUALITY[p.entityId].note ? '<div class="q-note">' + qEsc(QUALITY[p.entityId].note) + '</div>' : ''}}
    <div class="meta">${{metaHtml}}</div>
    <div class="pu-footer">
      ${{footerActions}}
      ${{nav}}
    </div>
    ${{mosaicHtml}}
    ${{qualityHtml(p.entityId)}}
  </div>`;
  sbDetailBody().scrollTop = 0;
  qualityWire(p.entityId);

  setTimeout(() => {{
    const prev = document.getElementById('pu-prev');
    const next = document.getElementById('pu-next');
    if (prev) prev.addEventListener('click', e=>{{ e.stopPropagation(); e.preventDefault(); puIdx--; renderPopup(); }});
    if (next) next.addEventListener('click', e=>{{ e.stopPropagation(); e.preventDefault(); puIdx++; renderPopup(); }});
    const dlBtn = sbDetailBody().querySelector('.pu-dl-btn');
    if (dlBtn) dlBtn.addEventListener('click', e => {{
      e.stopPropagation();
      openDownloadModal(dlBtn.dataset.eid, dlBtn.dataset.ds);
    }});
    const cartBtn = sbDetailBody().querySelector('.pu-cart-btn');
    if (cartBtn) cartBtn.addEventListener('click', e => {{
      e.stopPropagation();
      cartToggle(puFeats[puIdx].properties);
      reflectCartBtn(cartBtn);
    }});
    const mosaicBtn = sbDetailBody().querySelector('.pu-mosaic-btn');
    if (mosaicBtn) mosaicBtn.addEventListener('click', e => {{
      e.stopPropagation();
      const {{sat, ds, mission, cam}} = mosaicBtn.dataset;
      // Only this satellite
      Object.keys(satActive).forEach(k => {{ satActive[k] = k === sat; }});
      document.querySelectorAll('.sat-btn').forEach(b => b.classList.toggle('on', b.dataset.sat === sat));
      // Only this mission for its dataset; reset others to all
      Object.keys(missionActive).forEach(d => {{ missionActive[d] = d === ds ? new Set([mission]) : null; }});
      document.querySelectorAll('.ms-chk').forEach(c => {{
        c.checked = c.dataset.ds !== ds || c.value === mission;
      }});
      // Only this camera for its dataset; keep other datasets' cameras on
      document.querySelectorAll('.cam-btn').forEach(b => {{
        const key = b.dataset.ds + '|' + b.dataset.cam;
        const on = b.dataset.ds !== ds || b.dataset.cam === cam;
        cameraActive[key] = on;
        b.classList.toggle('on', on);
      }});
      // Exact date filter
      dateFilter = mosaicBtn.dataset.date || null;
      closeDetail();
      buildLayers();
    }});
  }}, 0);
}}

// Open the sidebar's detail view. `fromMap` means it came from a click on the
// map, where several overlapping scenes become a list to choose from first.
function openDetail(feats, idx, fromMap) {{
  puFeats = feats; puIdx = idx;
  detailBackToHits = !!fromMap && feats.length > 1;
  if (fromMap) hitView = {{sort: 'area', dl: false, sat: '', q: '', size: hitView.size}};   // the view style is a preference, so it stays
  document.getElementById('sidebar').classList.add('detail');
  if (detailBackToHits) renderHitList(); else renderPopup();
}}
function closeDetail() {{
  document.getElementById('sidebar').classList.remove('detail');
  if (highlightLayer) {{ map.removeLayer(highlightLayer); highlightLayer = null; }}
}}
// View settings for the list of scenes under a click: filter and sort live here
// so they survive opening a scene and coming back.
const hitSizeSaved = () => {{ try {{ return localStorage.getItem('declass_hit_size') || 'sm'; }} catch (e) {{ return 'sm'; }} }};
let hitView = {{sort: 'area', dl: false, sat: '', q: '', size: hitSizeSaved()}};
let hitObserver = null;
const HIT_SORTS = {{
  area: null,   // as clicked: smallest footprint first
  old:  (a, b) => (a.f.properties.acquisitionDate || '').localeCompare(b.f.properties.acquisitionDate || ''),
  new:  (a, b) => (b.f.properties.acquisitionDate || '').localeCompare(a.f.properties.acquisitionDate || ''),
  sat:  (a, b) => (a.f.properties.satellite || '').localeCompare(b.f.properties.satellite || '')
                  || (a.f.properties.acquisitionDate || '').localeCompare(b.f.properties.acquisitionDate || ''),
}};
function hitRows() {{
  const q = hitView.q.trim().toLowerCase();
  const rows = puFeats.map((f, i) => ({{f, i}})).filter(({{f}}) => {{
    const p = f.properties;
    if (hitView.dl && p.scanned === false) return false;
    if (hitView.sat && p.satellite !== hitView.sat) return false;
    if (q && !(p.entityId || '').toLowerCase().includes(q)) return false;
    return true;
  }});
  if (HIT_SORTS[hitView.sort]) rows.sort(HIT_SORTS[hitView.sort]);
  return rows;
}}
// Previews load only as their row scrolls into view; some browse images are
// several MB, so fetching a long list at once would be wasteful.
function observeHitThumbs() {{
  if (hitObserver) hitObserver.disconnect();
  hitObserver = new IntersectionObserver(entries => entries.forEach(en => {{
    if (!en.isIntersecting) return;
    const img = en.target;
    hitObserver.unobserve(img);
    img.src = img.dataset.src;
  }}), {{root: sbDetailBody(), rootMargin: '150px'}});
  sbDetailBody().querySelectorAll('#sb-hits img[data-src]').forEach(i => hitObserver.observe(i));
}}
function renderHitRows() {{
  const rows = hitRows();
  document.getElementById('sb-hits').className = 'v-' + hitView.size;
  document.getElementById('hits-count').textContent =
    rows.length === puFeats.length ? '' : rows.length + ' of ' + puFeats.length + ' shown';
  const dl = rows.filter(r => r.f.properties.scanned !== false).length;
  const qb = document.getElementById('hits-queue');
  qb.textContent = '＋ Queue ' + dl.toLocaleString() + ' downloadable';
  qb.disabled = !dl;
  document.getElementById('sb-hits').innerHTML = rows.length ? rows.map(({{f, i}}) => {{
    const p = f.properties;
    const d = (p.acquisitionDate || '').slice(0, 10) || '—';
    const scanned = p.scanned !== false;
    // Unscanned frames still have a low-res browse image on USGS, so they get a preview too.
    const thumb = p.browse
      ? '<img alt="" data-src="/img/' + p.browse.replace(/^https?:\\/\\/[^/]+\\//, '') +
        '" onload="if(this.naturalHeight>this.naturalWidth*1.2)this.classList.add(\\'tall\\')"' +
        ' onerror="this.parentNode.textContent=\\'No preview\\'">'
      : 'No preview';
    const xtra = [p.mission ? 'Mission ' + p.mission : '', p.camera || '',
                  p.frame != null ? 'frame ' + p.frame : ''].filter(Boolean).join(' · ');
    const cart = scanned
      ? '<button class="sb-cart ' + (cartHas(p.entityId) ? 'in' : '') + '" data-eid="' + p.entityId +
        '" title="Add to download queue">' + (cartHas(p.entityId) ? '✓' : '＋') + '</button>' : '';
    return `<div class="sb-item${{scanned ? '' : ' unsc'}}${{QUALITY[p.entityId] ? ' poor' : ''}}" data-i="${{i}}">
      <div class="hit-thumb">${{thumb}}</div>
      <div class="sb-meta">
        <div class="sb-id">${{p.entityId}}</div>
        <div class="sb-sub">${{d}} · ${{p.satellite || '—'}}</div>
        ${{xtra ? '<div class="sb-xtra">' + xtra + '</div>' : ''}}
        <div class="sb-tags">${{scanned
          ? '<span class="sb-tag">Downloadable</span>' : '<span class="sb-tag un">Unscanned</span>'}}${{
          QUALITY[p.entityId] ? '<span class="sb-tag poor">⚠ ' + qEsc(QUALITY[p.entityId].reason) + '</span>' : ''}}</div>
      </div>${{cart}}</div>`;
  }}).join('') : '<div class="hit-empty">No scenes match these filters.</div>';
  observeHitThumbs();
}}
function renderHitList() {{
  highlightFootprint(null);
  const sats = [...new Set(puFeats.map(f => f.properties.satellite).filter(Boolean))].sort();
  sbDetailBody().innerHTML =
    `<div id="sb-hits-head">${{puFeats.length}} scenes at this point <span id="hits-count"></span></div>
     <div id="hits-ctl">
       <div class="hc-row">
         <input type="text" id="hits-q" placeholder="Filter by ID…" value="${{hitView.q.replace(/"/g, '&quot;')}}" autocomplete="off" spellcheck="false">
         <select id="hits-sort">
           <option value="area">Smallest first</option>
           <option value="old">Oldest first</option>
           <option value="new">Newest first</option>
           <option value="sat">Satellite</option>
         </select>
       </div>
       ${{sats.length > 1 ? '<div class="hc-row"><select id="hits-sat"><option value="">All satellites</option>' +
         sats.map(s => '<option value="' + s + '">' + s + '</option>').join('') + '</select></div>' : ''}}
       <div class="hc-view" id="hits-size">
         <button data-size="sm">List</button><button data-size="lg">Large</button><button data-size="grid">Gallery</button>
       </div>
       <label><input type="checkbox" id="hits-dl"> Downloadable only</label>
       <button id="hits-queue">＋ Queue all</button>
     </div>
     <div id="sb-hits"></div>`;
  document.getElementById('hits-sort').value = hitView.sort;
  const satSel = document.getElementById('hits-sat');
  if (satSel) satSel.value = hitView.sat;
  document.getElementById('hits-dl').checked = hitView.dl;
  document.querySelectorAll('#hits-size button').forEach(b => b.classList.toggle('on', b.dataset.size === hitView.size));
  renderHitRows();
}}
// Pointing at a result outlines its footprint on the map, which is how to tell
// overlapping scenes apart before opening one.
sbDetailBody().addEventListener('mouseover', e => {{
  const row = e.target.closest('#sb-hits .sb-item');
  if (row && puFeats[+row.dataset.i]) highlightFootprint(puFeats[+row.dataset.i]);
}});
sbDetailBody().addEventListener('mouseleave', () => {{
  if (document.querySelector('#sb-hits')) highlightFootprint(null);
}});
document.getElementById('sb-list').addEventListener('mouseover', e => {{
  const it = e.target.closest('.sb-item');
  if (it && sbShown[+it.dataset.i]) highlightFootprint(sbShown[+it.dataset.i]);
}});
document.getElementById('sb-list').addEventListener('mouseleave', () => {{
  if (!document.getElementById('sidebar').classList.contains('detail')) highlightFootprint(null);
}});
sbDetailBody().addEventListener('click', e => {{
  const sz = e.target.closest('#hits-size button');
  if (sz) {{
    hitView.size = sz.dataset.size;
    try {{ localStorage.setItem('declass_hit_size', hitView.size); }} catch (err) {{}}
    document.querySelectorAll('#hits-size button').forEach(b => b.classList.toggle('on', b === sz));
    renderHitRows();
    return;
  }}
  const cb = e.target.closest('#sb-hits .sb-cart');
  if (cb) {{   // queue toggle on a row; don't open the scene
    e.stopPropagation();
    cartToggle(puFeats[parseInt(cb.closest('.sb-item').dataset.i)].properties);
    return;
  }}
  if (e.target.closest('#hits-queue')) {{
    const r = cartAddMany(hitRows().map(x => x.f.properties));
    const qb = document.getElementById('hits-queue');
    qb.textContent = '✓ Queued ' + r.added.toLocaleString() + (r.already ? ' (+' + r.already + ' already)' : '');
    setTimeout(renderHitRows, 1800);
    return;
  }}
  const row = e.target.closest('#sb-hits .sb-item');
  if (!row) return;
  puIdx = parseInt(row.dataset.i);
  renderPopup();
}});
sbDetailBody().addEventListener('input', e => {{
  if (e.target.id === 'hits-q') {{ hitView.q = e.target.value; renderHitRows(); }}
}});
sbDetailBody().addEventListener('change', e => {{
  const id = e.target.id;
  if (id === 'hits-sort') hitView.sort = e.target.value;
  else if (id === 'hits-sat') hitView.sat = e.target.value;
  else if (id === 'hits-dl') hitView.dl = e.target.checked;
  else return;
  renderHitRows();
}});
document.getElementById('sb-back').addEventListener('click', () => {{
  if (detailBackToHits && document.querySelector('#sb-hits') === null) renderHitList();
  else closeDetail();
}});
document.getElementById('sb-close2').addEventListener('click', () => setSidebar(false));

map.on('click', e => {{
  if (areaMode) return;   // this click is choosing an area, not a footprint
  let hits = passes.shown.filter(f => ptInPoly(e.latlng, f.geometry));
  if (!hits.length) hits = visibleFeats.filter(f => ptInPoly(e.latlng, f.geometry));
  if (!hits.length) return;
  hits.sort((a,b) => polyArea(a.geometry)-polyArea(b.geometry));
  if (!sbOpen) setSidebar(true);
  openDetail(hits, 0, true);
  panForSheet(e.containerPoint);
}});

// ── Right-click (long-press on touch): copy the spot's coordinates ───────────
const coordMenu = L.DomUtil.create('div', '', map.getContainer());
coordMenu.id = 'coord-menu';
L.DomEvent.disableClickPropagation(coordMenu);
L.DomEvent.on(coordMenu, 'contextmenu', L.DomEvent.stop);
function coordMenuClose() {{ coordMenu.style.display = 'none'; }}
map.on('contextmenu', e => {{
  const p = e.latlng.wrap();
  const text = p.lat.toFixed(6) + ', ' + p.lng.toFixed(6);   // decimal degrees, lat then lon
  const view = new URLSearchParams(location.search);   // keep any date filter in the link
  ['lat', 'lon', 'z', 'alt', 'globe'].forEach(k => view.delete(k));
  view.set('lat', p.lat.toFixed(4)); view.set('lon', p.lng.toFixed(4)); view.set('z', String(map.getZoom()));
  const link = location.origin + location.pathname + '?' + view;
  coordMenu.innerHTML =
    '<button type="button" data-act="coords"><b>Copy coordinates</b><span>' + text + '</span></button>' +
    '<button type="button" data-act="find"><b>Find scenes covering this spot</b></button>' +
    '<button type="button" data-act="gmaps"><b>Open in Google Maps (satellite)</b></button>' +
    '<button type="button" data-act="link"><b>Copy link to this spot</b></button>';
  coordMenu.style.display = 'block';
  // open at the pointer, but keep the whole menu on the map
  const size = map.getSize(), at = e.containerPoint;
  coordMenu.style.left = Math.max(4, Math.min(at.x, size.x - coordMenu.offsetWidth - 4)) + 'px';
  coordMenu.style.top  = Math.max(4, Math.min(at.y, size.y - coordMenu.offsetHeight - 4)) + 'px';
  const copy = async (btn, value) => {{
    try {{
      await navigator.clipboard.writeText(value);
      btn.firstChild.textContent = 'Copied ✓';
      setTimeout(() => {{ if (btn.isConnected) coordMenuClose(); }}, 900);
    }} catch (err) {{
      btn.firstChild.textContent = 'Copy failed';
    }}
  }};
  const [coords, find, gmaps, share] = coordMenu.children;
  coords.addEventListener('click', () => copy(coords, text));
  share.addEventListener('click', () => copy(share, link));
  find.addEventListener('click', () => {{
    coordMenuClose();
    areaStop();
    areaPointAt(p);
    // the panel shows what was found, and has the button to clear the search
    if (!document.getElementById('area-panel').classList.contains('open')) document.getElementById('area-open').click();
  }});
  gmaps.addEventListener('click', () => {{
    coordMenuClose();
    window.open('https://www.google.com/maps?t=k&z=' + Math.max(3, map.getZoom()) +
                '&q=' + p.lat.toFixed(6) + ',' + p.lng.toFixed(6), '_blank', 'noopener');
  }});
}});
map.on('click movestart zoomstart', coordMenuClose);
document.addEventListener('pointerdown', e => {{ if (!coordMenu.contains(e.target)) coordMenuClose(); }});
document.addEventListener('keydown', e => {{ if (e.key === 'Escape') coordMenuClose(); }});

// ── Sidebar: list of the scenes drawn on the map ──────────────────────────────
const SB_PAGE = 60;
let sbOpen = false, sbInView = false, sbLimit = SB_PAGE, sbShown = [], sbQueueable = [];

// Cached bbox per feature: [minLng, minLat, maxLng, maxLat]
function featBBox(f) {{
  if (f._bb !== undefined) return f._bb;
  const g = f.geometry;
  if (!g || !g.coordinates) return (f._bb = null);
  let minX=Infinity, minY=Infinity, maxX=-Infinity, maxY=-Infinity;
  const scan = ring => {{
    for (const c of ring) {{
      if (c[0]<minX) minX=c[0];
      if (c[0]>maxX) maxX=c[0];
      if (c[1]<minY) minY=c[1];
      if (c[1]>maxY) maxY=c[1];
    }}
  }};
  if (g.type === 'Polygon') g.coordinates.forEach(scan);
  else if (g.type === 'MultiPolygon') g.coordinates.forEach(poly => poly.forEach(scan));
  else return (f._bb = null);
  if (!isFinite(minX)) return (f._bb = null);
  return (f._bb = [minX, minY, maxX, maxY]);
}}

function featsInView(list = visibleFeats) {{
  const b = map.getBounds();
  const w = b.getWest(), e = b.getEast(), s = b.getSouth(), n = b.getNorth();
  return list.filter(f => {{
    const bb = featBBox(f);
    if (!bb) return false;
    return !(bb[2] < w || bb[0] > e || bb[3] < s || bb[1] > n);
  }});
}}

const SB_SORTS = {{
  'seq-asc':    seqCompare,   // true flight order: date, then scene sequence
  'date-desc':  (a,b) => (b.properties.acquisitionDate||'').localeCompare(a.properties.acquisitionDate||''),
  'date-asc':   (a,b) => (a.properties.acquisitionDate||'').localeCompare(b.properties.acquisitionDate||''),
  'avail-desc': (a,b) => (b.properties.firstSeenAvailable||'').localeCompare(a.properties.firstSeenAvailable||''),
  'sat-asc':    (a,b) => (a.properties.satellite||'').localeCompare(b.properties.satellite||'')
                          || (b.properties.acquisitionDate||'').localeCompare(a.properties.acquisitionDate||''),
  'mission-asc':(a,b) => (a.properties.mission||'').localeCompare(b.properties.mission||'', undefined, {{numeric:true}})
                          || (b.properties.acquisitionDate||'').localeCompare(a.properties.acquisitionDate||''),
}};

function updateSidebar(resetPage) {{
  if (!sbOpen) return;
  if (resetPage) sbLimit = SB_PAGE;

  const feats = (sbInView ? featsInView() : visibleFeats).slice();
  feats.sort(SB_SORTS[document.getElementById('sb-sort').value] || SB_SORTS['date-desc']);

  document.getElementById('sb-title').textContent = sbInView ? 'Scenes in view' : 'Scenes on map';
  sbQueueable = feats.filter(f => f.properties.scanned !== false);
  const qb = document.getElementById('sb-queue-all');
  qb.textContent = '＋ Queue all ' + sbQueueable.length.toLocaleString() + ' downloadable';
  qb.disabled = !sbQueueable.length;
  document.getElementById('sb-count').textContent =
    feats.length.toLocaleString() + ' scene' + (feats.length === 1 ? '' : 's');

  const list = document.getElementById('sb-list');
  const more = document.getElementById('sb-more');
  if (!feats.length) {{
    list.innerHTML = '<div id="sb-empty">No scenes to list.<br>Pick a satellite or adjust the filters.</div>';
    more.style.display = 'none';
    sbShown = [];
    return;
  }}

  sbShown = feats.slice(0, sbLimit);
  list.innerHTML = sbShown.map((f, i) => {{
    const p = f.properties;
    const d = (p.acquisitionDate || '').slice(0,10) || '—';
    // No <img> here on purpose: USGS browse images are up to ~7.5MB each, so a
    // list of them would be brutal. The preview loads on click, in the detail panel.
    const thumb = `<div class="sb-thumb-ph">▦</div>`;
    const tags = [];
    tags.push(p.scanned === false
      ? '<span class="sb-tag un">Unscanned</span>'
      : '<span class="sb-tag">Downloadable</span>');
    if (p.published) tags.push('<span class="sb-tag pub">On SFS</span>');
    if (QUALITY[p.entityId]) tags.push('<span class="sb-tag poor">⚠ ' + qEsc(QUALITY[p.entityId].reason) + '</span>');
    if (p.firstSeenAvailable && p.firstSeenAvailable > AVAIL_SEED)
      tags.push('<span class="sb-tag new">New</span>');
    // Cart toggle (downloadable scenes only); string-built to avoid nested templates
    const cartCell = p.scanned === false ? '' :
      '<button class="sb-cart ' + (cartHas(p.entityId) ? 'in' : '') + '" data-eid="' +
      p.entityId + '" title="Add to download queue">' + (cartHas(p.entityId) ? '✓' : '＋') + '</button>';
    return `<div class="sb-item" data-i="${{i}}">
      ${{thumb}}
      <div class="sb-meta">
        <div class="sb-id">${{p.entityId}}</div>
        <div class="sb-sub">${{d}} · ${{p.satellite || '—'}}${{p.seq != null ? ' · <span class="sb-seq">seq ' + p.seq + '·' + p.frame + '</span>' : ''}}</div>
        <div class="sb-tags">${{tags.join('')}}</div>
      </div>
      ${{cartCell}}
    </div>`;
  }}).join('');

  if (feats.length > sbLimit) {{
    more.style.display = 'block';
    more.textContent = 'Load more (' + (feats.length - sbLimit).toLocaleString() + ' more)';
  }} else {{
    more.style.display = 'none';
  }}
}}

// Row click → open that scene's popup (pan only if it's off-screen)
document.getElementById('sb-list').addEventListener('click', e => {{
  // Cart toggle button takes precedence over opening the scene
  const cbtn = e.target.closest('.sb-cart');
  if (cbtn) {{
    e.stopPropagation();
    const item = cbtn.closest('.sb-item');
    const cf = item && sbShown[parseInt(item.dataset.i)];
    if (cf) cartToggle(cf.properties);
    return;
  }}
  const el = e.target.closest('.sb-item');
  if (!el) return;
  const f = sbShown[parseInt(el.dataset.i)];
  if (!f) return;
  const bb = featBBox(f);
  if (!bb) return;
  const center = L.latLng((bb[1]+bb[3])/2, (bb[0]+bb[2])/2);
  if (!map.getBounds().contains(center)) map.panTo(center);
  openDetail([f], 0, false);
  document.querySelectorAll('.sb-item').forEach(x => x.classList.remove('active'));
  el.classList.add('active');
}});

function setSidebar(open) {{
  sbOpen = open;
  if (!open) closeDetail();
  document.getElementById('sidebar').classList.toggle('open', open);
  document.getElementById('sb-toggle').classList.toggle('on', open);
  // Map width changed — let Leaflet re-measure, then refresh the list
  setTimeout(() => {{ map.invalidateSize(); updateSidebar(true); }}, 0);
}}
document.getElementById('sb-toggle').addEventListener('click', () => setSidebar(!sbOpen));
document.getElementById('sb-close').addEventListener('click', () => setSidebar(false));
document.getElementById('sb-sort').addEventListener('change', () => updateSidebar(true));
document.getElementById('sb-inview').addEventListener('change', e => {{
  sbInView = e.target.checked;
  updateSidebar(true);
}});
document.getElementById('sb-more').addEventListener('click', () => {{
  sbLimit += SB_PAGE;
  updateSidebar(false);
}});
// Only recompute on pan/zoom when the list is actually view-limited
map.on('moveend', () => {{ if (sbOpen && sbInView) updateSidebar(true); }});

// ── Download queue ────────────────────────────────────────────────────────────
const CART_KEY = 'declass_cart_v1';
const cart = new Map();   // entityId -> {{entityId, dataset, satellite, acquisitionDate}}
try {{
  JSON.parse(localStorage.getItem(CART_KEY) || '[]').forEach(s => {{
    if (s && s.entityId) cart.set(s.entityId, s);
  }});
}} catch(e) {{}}

function cartSave() {{ try {{ localStorage.setItem(CART_KEY, JSON.stringify([...cart.values()])); }} catch(e) {{}} }}
function cartHas(eid) {{ return cart.has(eid); }}
function cartAdd(p) {{
  if (!p || p.scanned === false) return;   // unscanned scenes aren't downloadable
  cart.set(p.entityId, {{
    entityId: p.entityId, dataset: p.dataset,
    satellite: p.satellite || '', acquisitionDate: (p.acquisitionDate || '').slice(0, 10)
  }});
  cartSave(); updateCartUI();
}}
function cartRemove(eid) {{ cart.delete(eid); cartSave(); updateCartUI(); }}
// Adding thousands one at a time would rewrite localStorage each time.
function cartAddMany(props) {{
  let added = 0, already = 0, unscanned = 0;
  for (const p of props) {{
    if (!p) continue;
    if (p.scanned === false) {{ unscanned++; continue; }}
    if (cart.has(p.entityId)) {{ already++; continue; }}
    cart.set(p.entityId, {{
      entityId: p.entityId, dataset: p.dataset,
      satellite: p.satellite || '', acquisitionDate: (p.acquisitionDate || '').slice(0, 10)
    }});
    added++;
  }}
  cartSave(); updateCartUI();
  return {{added, already, unscanned}};
}}
function cartToggle(p) {{ if (cartHas(p.entityId)) cartRemove(p.entityId); else cartAdd(p); }}

// ── Poor-quality marks ────────────────────────────────────────────────────────
function qualityHtml(eid) {{
  const m = QUALITY[eid];
  return '<button class="q-btn" id="q-open">' + (m ? '⚑ Edit quality mark' : '⚑ Mark poor quality') + '</button>' +
    '<div id="q-form">' +
    Q_REASONS.map(r => '<label><input type="radio" name="q-reason" value="' + r + '"' +
      ((m ? m.reason : Q_REASONS[0]) === r ? ' checked' : '') + '>' + r + '</label>').join('') +
    '<input id="q-note" maxlength="200" placeholder="Note (optional)" value="' + qEsc(m && m.note || '') + '">' +
    '<div class="q-actions"><button class="q-btn" id="q-save">Save mark</button>' +
    (m ? '<button class="q-btn" id="q-remove">Remove mark</button>' : '') +
    '</div><div id="q-msg"></div></div>';
}}
function qualityWire(eid) {{
  const root = sbDetailBody(), q = s => root.querySelector(s);
  if (!q('#q-open')) return;
  q('#q-open').addEventListener('click', e => {{ e.stopPropagation(); q('#q-form').classList.toggle('open'); }});
  const save = async reason => {{
    const note = q('#q-note').value.trim();
    q('#q-msg').textContent = 'Saving…';
    try {{
      const r = await fetch('/api/quality', {{method: 'POST', headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{entityId: eid, reason, note}})}});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      QUALITY = await r.json();
    }} catch (err) {{
      q('#q-msg').textContent = 'Not saved (' + err.message + '). Reload the page and try again.';
      return;
    }}
    qualityRefresh();
  }};
  q('#q-save').addEventListener('click', e => {{ e.stopPropagation(); save(q('input[name="q-reason"]:checked').value); }});
  if (q('#q-remove')) q('#q-remove').addEventListener('click', e => {{ e.stopPropagation(); save(null); }});
}}
function qualityRefresh() {{
  if (puFeats[puIdx] && sbDetailBody().querySelector('#q-open')) renderPopup();
  if (hidePoor) buildLayers(); else updateSidebar(false);
}}
document.getElementById('poor-toggle').addEventListener('click', e => {{
  hidePoor = !hidePoor;
  e.currentTarget.classList.toggle('on', hidePoor);
  e.currentTarget.textContent = hidePoor ? '⚠ Show poor quality' : '⚠ Hide poor quality';
  buildLayers();
}});
fetch('/api/quality')
  .then(r => r.ok ? r.json() : {{}})
  .then(marks => {{ QUALITY = marks; if (visibleFeats.length) qualityRefresh(); }})
  .catch(() => {{}});

function reflectCartBtn(btn) {{
  const inCart = cartHas(btn.dataset.eid);
  btn.classList.toggle('in', inCart);
  btn.textContent = inCart ? '✓ Queued' : '＋ Queue';
}}

function updateCartUI() {{
  const n = cart.size;
  const btn = document.getElementById('cart-btn');
  btn.textContent = '⬇ Queue' + (n ? ' (' + n + ')' : '');
  btn.classList.toggle('on', n > 0);
  const pc = sbDetailBody().querySelector('.pu-cart-btn');
  if (pc) reflectCartBtn(pc);
  document.querySelectorAll('.sb-cart').forEach(b => {{
    const inCart = cartHas(b.dataset.eid);
    b.classList.toggle('in', inCart);
    b.textContent = inCart ? '✓' : '＋';
  }});
  if (document.getElementById('cart-modal').classList.contains('open')) renderCart();
}}

function renderCart() {{
  const list  = document.getElementById('cart-list');
  const items = [...cart.values()];
  document.getElementById('cart-count-lbl').textContent = items.length ? '(' + items.length + ')' : '';
  document.getElementById('cart-dl-script').disabled = !items.length;
  document.getElementById('cart-copy').disabled = !items.length;
  document.getElementById('cart-csv').disabled = !items.length;
  const bs = document.getElementById('bd-start');
  if (bs) {{
    bs.disabled = !items.length || bd.running;
    bs.textContent = bd.running ? 'Downloading…' : '⬇ Download all ' + items.length.toLocaleString();
    if (!items.length && !bd.running) bdStatus('Your queue is empty - add scenes with ＋ before downloading.');
  }}
  const byDs = {{}};
  items.forEach(s => {{ byDs[s.dataset] = (byDs[s.dataset] || 0) + 1; }});
  document.getElementById('cart-summary').textContent = items.length
    ? Object.entries(byDs).map(([d, n]) =>
        n.toLocaleString() + ' in ' + (DS_LABELS[d] || d).split('—')[0].trim()).join(' · ')
    : '';
  document.getElementById('cart-empty').style.display = items.length ? 'none' : 'block';
  list.innerHTML = items.map(s => {{
    const dsShort = (DS_LABELS[s.dataset] || s.dataset).split('—')[0].trim();
    return '<div class="cart-item"><span class="ci-id">' + s.entityId +
      '</span><span class="ci-sub">' + (s.acquisitionDate || '') + ' · ' + dsShort +
      '</span><button class="ci-rm" data-eid="' + s.entityId + '" title="Remove">✕</button></div>';
  }}).join('');
}}

document.getElementById('cart-btn').addEventListener('click', () => {{
  renderCart();
  document.getElementById('cart-modal').classList.add('open');
}});
document.getElementById('cart-close').addEventListener('click', () =>
  document.getElementById('cart-modal').classList.remove('open'));
document.getElementById('cart-modal').addEventListener('click', e => {{
  if (e.target === document.getElementById('cart-modal'))
    document.getElementById('cart-modal').classList.remove('open');
}});
document.getElementById('cart-list').addEventListener('click', e => {{
  const rm = e.target.closest('.ci-rm');
  if (rm) cartRemove(rm.dataset.eid);
}});
document.getElementById('cart-clear').addEventListener('click', () => {{
  if (cart.size && confirm('Remove all ' + cart.size + ' scene(s) from the download queue?')) {{
    cart.clear(); cartSave(); updateCartUI();
  }}
}});

function buildCartScript() {{
  const scenes = [...cart.values()].map(s => ({{entityId: s.entityId, dataset: s.dataset}}));
  const stamp = new Date().toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
  const py = on => on ? 'True' : 'False';
  return DL_SCRIPT_TEMPLATE
    .split('__SCENES__').join(JSON.stringify(scenes, null, 2))
    .split('__EXTRAS__').join(py(document.getElementById('opt-extras').checked))
    .split('__EXTRACT__').join(py(document.getElementById('opt-unzip').checked))
    .split('__GENERATED__').join(stamp);
}}

// ── Download the queue straight from the browser, into a chosen folder ────────
// Chrome and Edge can write into a folder the user picks (File System Access
// API); elsewhere the files go to the browser's normal download location.
// USGS sends no CORS headers, so API calls go through our /m2m/ proxy and, if a
// download host refuses cross-origin reads too, the file comes via /dl.
const BD_OK = typeof window.showDirectoryPicker === 'function';
const bd = {{root: null, running: false, stop: false, abort: null, extras: true, failed: []}};
const BD_ATTEMPTS = 4, BD_WAITS = [5000, 15000, 45000];   // tries per image, pauses between them
const BD_PARALLEL = 3;   // images fetched at once - USGS is slow per connection
async function bdPause(ms) {{   // a wait that Stop can cut short
  const end = Date.now() + ms;
  while (!bd.stop && Date.now() < end) await bdSleep(500);
}}
const $bd = id => document.getElementById(id);
const bdSleep = ms => new Promise(r => setTimeout(r, ms));
const bdBatches = (a, n = 250) => {{ const o = []; for (let i = 0; i < a.length; i += n) o.push(a.slice(i, i + n)); return o; }};
const bdSafe = n => String(n).replace(/[\\\\/:*?"<>|]/g, '_');

// A folder handle can be stored in IndexedDB, so the choice survives a reload.
function bdIdb() {{
  return new Promise((res, rej) => {{
    const r = indexedDB.open('declass_bd', 1);
    r.onupgradeneeded = () => r.result.createObjectStore('h');
    r.onsuccess = () => res(r.result);
    r.onerror = () => rej(r.error);
  }});
}}
async function bdSaveHandle(h) {{
  try {{ const db = await bdIdb(); db.transaction('h', 'readwrite').objectStore('h').put(h, 'root'); }} catch (e) {{}}
}}
async function bdLoadHandle() {{
  try {{
    const db = await bdIdb();
    return await new Promise(res => {{
      const q = db.transaction('h').objectStore('h').get('root');
      q.onsuccess = () => res(q.result || null);
      q.onerror = () => res(null);
    }});
  }} catch (e) {{ return null; }}
}}
function bdShowFolder() {{
  $bd('bd-folder').textContent = bd.root ? bd.root.name : 'No folder chosen';
  $bd('bd-folder').classList.toggle('set', !!bd.root);
}}
async function bdPick() {{
  try {{
    bd.root = await window.showDirectoryPicker({{id: 'declass-downloads', mode: 'readwrite', startIn: 'downloads'}});
    bdSaveHandle(bd.root);
    bdShowFolder();
    bdStatus('');
  }} catch (e) {{
    if (e.name !== 'AbortError') bdStatus('Could not open the folder picker: ' + e.message, 'err');
  }}
}}
async function bdEnsurePermission() {{
  if (!bd.root) return false;
  const opts = {{mode: 'readwrite'}};
  if ((await bd.root.queryPermission(opts)) === 'granted') return true;
  return (await bd.root.requestPermission(opts)) === 'granted';
}}

function bdStatus(msg, cls) {{
  const e = $bd('bd-status');
  e.textContent = msg; e.className = cls || '';
  if (msg) e.scrollIntoView({{block: 'nearest'}});
}}
function bdLog(msg) {{
  const l = $bd('bd-log'), d = document.createElement('div');
  d.textContent = msg; l.appendChild(d);
  while (l.childElementCount > 200) l.removeChild(l.firstChild);
  l.scrollTop = l.scrollHeight;
}}
function bdBar(frac) {{
  $bd('bd-bar').firstElementChild.style.width = Math.round(Math.max(0, Math.min(1, frac)) * 100) + '%';
}}

async function bdApi(endpoint, payload, key) {{
  const headers = {{'Content-Type': 'application/json'}};
  if (key) headers['X-Auth-Token'] = key;
  const r = await fetch('/m2m/' + endpoint, {{method: 'POST', headers, body: JSON.stringify(payload)}});
  if (!r.ok) throw new Error('HTTP ' + r.status + ' on ' + endpoint);
  const d = await r.json();
  if (d.errorCode) throw new Error(d.errorMessage || d.errorCode);
  return d.data;
}}

// Direct first (no load on our side); the proxy only if the browser refuses.
async function bdFetch(url, signal) {{
  try {{
    const r = await fetch(url, {{signal}});
    if (r.ok || (r.status >= 400 && r.status < 500)) return r;
  }} catch (e) {{ if (e.name === 'AbortError') throw e; }}
  return fetch('/dl?u=' + encodeURIComponent(url), {{signal}});
}}
function bdName(res, url, eid) {{
  const cd = res.headers.get('Content-Disposition') || '';
  const m = /filename\\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  if (m) {{ try {{ return bdSafe(decodeURIComponent(m[1].trim())); }} catch (e) {{ return bdSafe(m[1].trim()); }} }}
  const tail = url.split('?')[0].split('/').pop();
  return bdSafe(tail.indexOf('.') > 0 ? tail : eid + '.zip');
}}
async function bdWrite(dir, name, data) {{
  const fh = await dir.getFileHandle(name, {{create: true}});
  const w = await fh.createWritable();
  await w.write(data);
  await w.close();
}}
async function bdSceneDone(eid) {{
  if (!BD_OK || !bd.root) return false;
  try {{ const d = await bd.root.getDirectoryHandle(eid); await d.getFileHandle('.done'); return true; }}
  catch (e) {{ return false; }}
}}
function bdKml(eid, browseUrl, geom) {{
  let quad = '';
  if (geom && geom.type === 'Polygon' && geom.coordinates[0].length >= 4) {{
    quad = '<gx:LatLonQuad><coordinates>' +
      geom.coordinates[0].slice(0, 4).map(c => c[0] + ',' + c[1] + ',0').join(' ') +
      '</coordinates></gx:LatLonQuad>';
  }}
  return '<?xml version="1.0" encoding="UTF-8"?>\\n' +
    '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">\\n' +
    '  <GroundOverlay>\\n    <name>' + eid + '</name>\\n    <Icon><href>' + browseUrl + '</href></Icon>\\n    ' +
    quad + '\\n  </GroundOverlay>\\n</kml>\\n';
}}
async function bdSaveExtras(dir, rec) {{
  await bdWrite(dir, 'metadata.json', JSON.stringify(rec, null, 2));
  const fields = (rec.metadata || []).map(m => m.fieldName + ': ' + m.value);
  await bdWrite(dir, 'metadata.txt', ['Entity ID: ' + (rec.entityId || ''), 'Display ID: ' + (rec.displayId || ''),
    'Publish Date: ' + (rec.publishDate || ''), ''].concat(fields).join('\\n'));
  let browse = null, overlay = null;
  for (const b of rec.browse || []) {{ browse = b.browsePath; overlay = b.overlayPath; if (browse || overlay) break; }}
  const extOf = (u, d) => ((u.split('?')[0].match(/\\.[A-Za-z0-9]+$/) || [d])[0]);
  if (browse) {{
    try {{
      // Browse images come through the existing same-origin /img/ proxy.
      const r = await fetch('/img/' + browse.replace(/^https?:\\/\\/[^/]+\\//, ''));
      if (r.ok) await bdWrite(dir, 'preview' + extOf(browse, '.jpg'), await r.blob());
    }} catch (e) {{}}
  }}
  try {{
    if (overlay) {{
      const r = await bdFetch(overlay);
      if (r.ok) await bdWrite(dir, 'overlay' + extOf(overlay, '.kmz'), await r.blob());
    }} else if (browse) {{
      await bdWrite(dir, 'overlay.kml', bdKml(rec.entityId || '', browse, rec.spatialCoverage));
    }}
  }} catch (e) {{}}
}}

async function bdDownloadScene(eid, url, rec, onBytes) {{
  if (!BD_OK) {{   // no folder access: hand the URL to the browser's own downloader
    const a = document.createElement('a');
    a.href = url; a.download = ''; a.target = '_blank';
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    await bdSleep(1500);
    return;
  }}
  const dir = await bd.root.getDirectoryHandle(eid, {{create: true}});
  const res = await bdFetch(url, bd.abort.signal);
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const name = bdName(res, url, eid);
  const total = Number(res.headers.get('Content-Length')) || 0;
  const fh = await dir.getFileHandle(name, {{create: true}});
  const w = await fh.createWritable();      // written to a temp file, committed on close
  let got = 0;
  const counter = new TransformStream({{
    transform(chunk, ctl) {{ got += chunk.byteLength; onBytes(got, total); ctl.enqueue(chunk); }},
    flush() {{ if (total && got < total) throw new Error('incomplete download'); }}
  }});
  await res.body.pipeThrough(counter).pipeTo(w);    // closes (or aborts) the writable itself
  if (bd.extras && rec) await bdSaveExtras(dir, rec);
  await bdWrite(dir, '.done', '');
}}

async function bdRun(items, user, token) {{
  const todo = [];
  for (const s of items) if (!(await bdSceneDone(s.entityId))) todo.push(s);
  const skipped = items.length - todo.length;
  if (skipped) bdLog(skipped.toLocaleString() + ' scene(s) already in that folder - skipping.');
  if (!todo.length) {{ bdStatus('Everything in the queue is already in that folder.', 'ok'); return; }}

  bdStatus('Logging in…');
  const key = await bdApi('login-token', {{username: user, token}});
  try {{
    const byDs = {{}};
    todo.forEach(s => (byDs[s.dataset] = byDs[s.dataset] || []).push(s.entityId));
    const downloads = [], unavailable = [], dsOf = {{}};
    for (const ds of Object.keys(byDs)) {{
      const eids = byDs[ds], best = {{}};
      bdStatus('Checking ' + eids.length.toLocaleString() + ' scene(s) in ' + ds + '…');
      for (const chunk of bdBatches(eids)) {{
        if (bd.stop) return;
        const opts = (await bdApi('download-options', {{datasetName: ds, entityIds: chunk}}, key)) || [];
        for (const o of opts) {{
          if (!o.available) continue;
          const bundle = /bundle/i.test(o.productName || ''), cur = best[o.entityId];
          if (!cur || (bundle && !cur.bundle)) best[o.entityId] = {{o, bundle}};
        }}
        await bdSleep(200);
      }}
      for (const eid of eids) {{
        dsOf[eid] = ds;
        if (best[eid]) downloads.push({{entityId: eid, productId: best[eid].o.id}}); else unavailable.push(eid);
      }}
    }}
    if (unavailable.length)
      bdLog(unavailable.length + ' scene(s) have no downloadable product yet: ' +
            unavailable.slice(0, 10).join(', ') + (unavailable.length > 10 ? ' …' : ''));
    if (!downloads.length) {{ bdStatus('None of the queued scenes have a downloadable product right now.', 'err'); return; }}

    const records = {{}};
    if (bd.extras && BD_OK) {{
      bdStatus('Fetching metadata, previews and footprints…');
      for (const ds of Object.keys(byDs)) {{
        const ids = downloads.filter(d => dsOf[d.entityId] === ds).map(d => d.entityId);
        for (const chunk of bdBatches(ids)) {{
          try {{
            ((await bdApi('scene-metadata-list', {{datasetName: ds, entityIds: chunk, metadataType: 'full'}}, key)) || [])
              .forEach(r => {{ records[r.entityId] = r; }});
          }} catch (e) {{
            bdLog('Batch metadata request failed (' + e.message + ') - asking scene by scene.');
            let tried = 0, bad = 0, reason = '';
            for (const id of chunk) {{
              if (bd.stop || (tried >= 3 && bad === tried)) break;   // every one failing: stop asking
              tried++;
              try {{
                const rec = await bdApi('scene-metadata', {{datasetName: ds, entityId: id, metadataType: 'full'}}, key);
                if (rec) records[id] = rec;
              }} catch (e2) {{ bad++; reason = e2.message; }}
              await bdSleep(100);
            }}
            if (bad) bdLog('Metadata still unavailable (' + reason + ') - downloading images without it.');
          }}
          await bdSleep(200);
        }}
      }}
    }}

    bdStatus('Requesting ' + downloads.length.toLocaleString() + ' download(s)…');
    const label = 'declass-' + Date.now().toString(36);
    const ready = [], pending = new Set(), have = new Set();
    for (const chunk of bdBatches(downloads)) {{
      const r = (await bdApi('download-request', {{downloads: chunk, label}}, key)) || {{}};
      (r.availableDownloads || []).forEach(d => {{
        if (d.url && !have.has(d.entityId)) {{ have.add(d.entityId); ready.push({{eid: d.entityId, url: d.url}}); }}
      }});
      (r.preparingDownloads || []).concat(r.queuedDownloads || []).forEach(d => {{
        if (!have.has(d.entityId)) pending.add(d.entityId);
      }});
      await bdSleep(200);
    }}
    have.forEach(e => pending.delete(e));

    let lastPoll = Date.now(), polls = 0;
    const poll = async () => {{
      lastPoll = Date.now(); polls++;
      const r = (await bdApi('download-retrieve', {{label}}, key)) || {{}};
      (r.available || []).forEach(d => {{
        if (d.url && pending.has(d.entityId)) {{ pending.delete(d.entityId); ready.push({{eid: d.entityId, url: d.url}}); }}
      }});
    }};

    const total = ready.length + pending.size;
    let done = 0, failed = 0;
    const productOf = {{}};
    downloads.forEach(d => {{ productOf[d.entityId] = d.productId; }});
    // USGS links are signed and short-lived, so a retry asks for a new one.
    const freshUrl = async (eid, old) => {{
      try {{
        const r = (await bdApi('download-request', {{downloads: [{{entityId: eid, productId: productOf[eid]}}], label}}, key)) || {{}};
        const d = (r.availableDownloads || []).find(x => x.entityId === eid && x.url);
        return d ? d.url : old;
      }} catch (e) {{ return old; }}
    }};
    let polling = null;   // shared, so the downloaders never ask twice at once
    const tryPoll = () => polling || (polling = poll()
      .catch(e => bdLog('Could not check on queued scenes: ' + e.message))
      .finally(() => {{ polling = null; }}));
    // Without folder access the browser does the downloading, one click at a time.
    const lanes = BD_OK ? BD_PARALLEL : 1;
    const active = new Map();   // entity ID -> {{text, frac}} for each download in progress
    let started = 0, waiting = null;
    const show = () => {{
      if (bd.stop) return;
      const lines = [...active.values()].map(a => a.text);
      if (lines.length) lines.unshift((done + failed) + ' of ' + total + ' finished');
      if (pending.size) lines.push(pending.size + ' scene(s) still being prepared by USGS - checking every 30s…');
      bdStatus(lines.join('\\n'));
      let part = 0;
      active.forEach(a => {{ part += a.frac; }});
      bdBar((done + failed + part) / total);
    }};
    const waitForMore = () => waiting || (waiting = (async () => {{
      await bdPause(30000);
      if (!bd.stop) await tryPoll();
    }})().finally(() => {{ waiting = null; }}));

    const lane = async () => {{
      while (!bd.stop && (ready.length || pending.size)) {{
        if (!ready.length) {{
          if (polls >= 120) break;      // about an hour of waiting on USGS
          show();
          await waitForMore();
          continue;
        }}
        const {{eid, url}} = ready.shift(), n = ++started;
        const slot = {{text: '', frac: 0}};
        const say = text => {{ slot.text = text; show(); }};
        active.set(eid, slot);
        let link = url, ok = false, why = '';
        for (let attempt = 1; attempt <= BD_ATTEMPTS && !bd.stop; attempt++) {{
          if (attempt > 1) {{
            const wait = BD_WAITS[attempt - 2];
            slot.frac = 0;
            say(eid + ': ' + why + ' - retrying in ' + wait / 1000 + 's (attempt ' + attempt + ' of ' + BD_ATTEMPTS + ')');
            await bdPause(wait);
            if (bd.stop) break;
            link = await freshUrl(eid, link);
          }}
          say('Downloading ' + eid + ' (' + n + ' of ' + total + ')');
          try {{
            await bdDownloadScene(eid, link, records[eid], (got, tot) => {{
              const mb = (got / 1048576).toFixed(0), t = tot ? ' of ' + (tot / 1048576).toFixed(0) : '';
              slot.frac = tot ? got / tot : 0;
              say('Downloading ' + eid + ' (' + n + ' of ' + total + ') - ' + mb + t + ' MB');
            }});
            ok = true;
            break;
          }} catch (e) {{ why = e.message; }}
        }}
        active.delete(eid);
        if (!ok && bd.stop) {{ ready.unshift({{eid, url: link}}); break; }}
        if (ok) done++;
        else {{
          failed++; bd.failed.push(eid);
          bdLog('Failed ' + eid + ' after ' + BD_ATTEMPTS + ' attempts: ' + why);
        }}
        show();
        if (pending.size && Date.now() - lastPoll > 30000) await tryPoll();
      }}
    }};
    await Promise.all(Array.from({{length: lanes}}, lane));

    const left = ready.map(r => r.eid).concat([...pending]);
    if (left.length && BD_OK && bd.root) {{
      try {{ await bdWrite(bd.root, 'still_queued_ids.txt', left.join('\\n')); }} catch (e) {{}}
    }}
    const parts = [done + ' downloaded'];
    if (failed) parts.push(failed + ' failed');
    if (unavailable.length) parts.push(unavailable.length + ' unavailable');
    if (left.length) parts.push(left.length + ' not finished' + (BD_OK ? ' (listed in still_queued_ids.txt)' : ''));
    bdStatus((bd.stop ? 'Stopped. ' : 'Done. ') + parts.join(', ') + '.', bd.stop || failed ? '' : 'ok');
  }} finally {{
    try {{ await bdApi('logout', {{}}, key); }} catch (e) {{}}
  }}
}}

// `only` is a set of entity IDs to limit the run to (the Retry failed button).
async function bdStart(only) {{
  if (bd.running || !cart.size) return;
  if (BD_OK) {{
    if (!bd.root) {{ bdStatus('Choose a download folder first.', 'err'); return; }}
    if (!(await bdEnsurePermission())) {{ bdStatus('Folder access was not granted.', 'err'); return; }}
  }}
  const user = $bd('bd-user').value.trim(), token = $bd('bd-token').value.trim();
  if (!user || !token) {{ bdStatus('Enter your USGS username and M2M application token.', 'err'); return; }}
  try {{
    if ($bd('bd-remember').checked) localStorage.setItem('m2m_creds', JSON.stringify({{user, token}}));
    else localStorage.removeItem('m2m_creds');
  }} catch (e) {{}}
  bd.running = true; bd.stop = false; bd.extras = $bd('opt-extras').checked;
  bd.abort = new AbortController();   // Stop cancels every download in progress
  bd.failed = [];
  $bd('bd-retry').style.display = 'none';
  $bd('bd-log').textContent = ''; bdBar(0);
  $bd('bd-stop').disabled = false;
  renderCart();
  try {{ await bdRun([...cart.values()].filter(s => !only || only.has(s.entityId)), user, token); }}
  catch (e) {{
    if (!bd.stop) {{ bdStatus('Error: ' + e.message, 'err'); bdLog('Error: ' + e.message); }}
    if (only && !bd.failed.length) bd.failed = [...only];   // keep the button for another go
  }}
  finally {{
    bd.running = false; $bd('bd-stop').disabled = true;
    $bd('bd-retry').style.display = bd.failed.length ? '' : 'none';
    $bd('bd-retry').textContent = '↻ Retry ' + bd.failed.length + ' failed';
    renderCart();
  }}
}}

// Inside a frame (the map embedded in another page) browsers refuse the folder
// picker, so both buttons open the map in its own tab and carry the queue over in
// the address - the embedded copy's saved queue isn't shared with the real tab.
const BD_EMBEDDED = window.top !== window.self;
function bdOpenOwnTab() {{
  const ids = [...cart.keys()];
  const url = location.origin + '/' + (ids.length ? '#queue=' + ids.join(',') : '');
  const w = window.open(url, '_blank');
  if (!w) bdStatus('Your browser blocked the new tab. Open ' + location.origin + ' directly to download.', 'err');
}}
function importQueueFromHash() {{
  if (!QUEUE_HASH) return;
  const idx = entityIndex();
  const r = cartAddMany(QUEUE_HASH.split(',').map(id => idx.get(decodeURIComponent(id))));
  history.replaceState(null, '', location.pathname + location.search);
  document.getElementById('cart-btn').click();
  bdStatus('Brought over ' + (r.added + r.already).toLocaleString() + ' queued scene(s). Choose a folder to download.', 'ok');
}}
$bd('bd-pick').addEventListener('click', () => BD_EMBEDDED ? bdOpenOwnTab() : bdPick());
$bd('bd-start').addEventListener('click', () => BD_EMBEDDED ? bdOpenOwnTab() : bdStart());
$bd('bd-retry').addEventListener('click', () => bdStart(new Set(bd.failed)));
$bd('bd-stop').addEventListener('click', () => {{ bd.stop = true; if (bd.abort) bd.abort.abort(); }});
$bd('bd-pick').style.display = BD_OK ? '' : 'none';
$bd('bd-folder').style.display = BD_OK ? '' : 'none';
if (BD_EMBEDDED) {{
  $bd('bd-pick').style.display = '';
  $bd('bd-pick').textContent = 'Open in its own tab ↗';
  $bd('bd-folder').style.display = 'none';
  bdStatus('Folder downloads do not work while the map is embedded in another page. Open it in its own tab.', 'err');
}}
$bd('bd-nofolder').style.display = BD_OK ? 'none' : 'block';
document.getElementById('cart-btn').addEventListener('click', () => {{
  try {{
    const saved = JSON.parse(localStorage.getItem('m2m_creds') || 'null');
    if (saved) {{ $bd('bd-user').value = saved.user || ''; $bd('bd-token').value = saved.token || ''; $bd('bd-remember').checked = true; }}
  }} catch (e) {{}}
}});
if (BD_OK) bdLoadHandle().then(h => {{ if (h) {{ bd.root = h; bdShowFolder(); }} }});
bdShowFolder();

// ── Bulk add: a whole result list, or a run of consecutive frames ─────────────
document.getElementById('sb-queue-all').addEventListener('click', () => {{
  const n = sbQueueable.length;
  if (!n) return;
  if (n > 1000 && !confirm('Add all ' + n.toLocaleString() + ' scenes to the download queue? ' +
      'Large batches can take hours to download.')) return;
  const r = cartAddMany(sbQueueable.map(f => f.properties));
  const qb = document.getElementById('sb-queue-all');
  qb.textContent = '✓ Queued ' + r.added.toLocaleString() + (r.already ? ' (+' + r.already.toLocaleString() + ' already)' : '');
  setTimeout(() => updateSidebar(false), 1800);
}});

let entityIdx = null;
function entityIndex() {{
  if (!entityIdx || entityIdx.size !== GEOJSON.features.length) {{
    entityIdx = new Map();
    for (const f of GEOJSON.features) entityIdx.set(f.properties.entityId, f.properties);
  }}
  return entityIdx;
}}
// DS1025-1055DA144 -> prefix "DS1025-1055DA" + frame 144. Everything before the
// trailing digits has to match, which keeps a range inside one mission+camera.
function splitFrameId(id) {{
  const m = /^(.*?)(\\d+)$/.exec((id || '').trim().toUpperCase());
  return m ? {{prefix: m[1], num: m[2]}} : null;
}}
function addIdRange(startId, endId) {{
  const a = splitFrameId(startId), b = splitFrameId(endId);
  if (!a || !b) return {{err: 'Enter two entity IDs that end in a frame number, like DS1025-1055DA144.'}};
  if (a.prefix !== b.prefix)
    return {{err: 'Those are different missions or cameras (' + a.prefix + ' vs ' + b.prefix +
                 '). Add one run at a time.'}};
  if (!GEOJSON.features.length) return {{err: 'Scene data is still loading — try again in a moment.'}};
  const lo = parseInt(a.num, 10), hi = parseInt(b.num, 10);
  if (Math.abs(hi - lo) > 5000) return {{err: 'That range is over 5,000 frames — narrow it down.'}};
  const pad = Math.max(a.num.length, b.num.length), step = hi >= lo ? 1 : -1;
  const idx = entityIndex(), found = [];
  let missing = 0;
  for (let n = lo; n !== hi + step; n += step) {{
    const p = idx.get(a.prefix + String(n).padStart(pad, '0'));
    if (p) found.push(p); else missing++;
  }}
  if (!found.length) return {{err: 'None of those frames are in the archive.'}};
  const r = cartAddMany(found);
  return {{...r, missing}};
}}
document.getElementById('cr-add').addEventListener('click', () => {{
  const msg = document.getElementById('cr-msg');
  const r = addIdRange(document.getElementById('cr-start').value, document.getElementById('cr-end').value);
  if (r.err) {{ msg.textContent = r.err; msg.className = 'err'; return; }}
  msg.className = 'ok';
  msg.textContent = 'Added ' + r.added.toLocaleString() + ' scene' + (r.added === 1 ? '' : 's') +
    (r.already ? ', ' + r.already + ' already queued' : '') +
    (r.unscanned ? ', ' + r.unscanned + ' not scanned yet (skipped)' : '') +
    (r.missing ? ', ' + r.missing + ' frame number' + (r.missing === 1 ? '' : 's') + ' not in the archive' : '') + '.';
}});
['cr-start', 'cr-end'].forEach(id => document.getElementById(id).addEventListener('keydown', e => {{
  if (e.key === 'Enter') document.getElementById('cr-add').click();
}}));
document.getElementById('cart-csv').addEventListener('click', () => {{
  if (!cart.size) return;
  const q = v => '"' + String(v == null ? '' : v).replace(/"/g, '""') + '"';
  const rows = [['entityId', 'dataset', 'satellite', 'acquisitionDate', 'earthExplorer']].concat(
    [...cart.values()].map(s => [s.entityId, s.dataset, s.satellite, s.acquisitionDate, eeUrl(s)]));
  const blob = new Blob([rows.map(r => r.map(q).join(',')).join('\\r\\n')], {{type: 'text/csv'}});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = 'declass_download_queue.csv';
  document.body.appendChild(a); a.click(); document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}});
document.getElementById('cart-dl-script').addEventListener('click', () => {{
  if (!cart.size) return;
  const blob = new Blob([buildCartScript()], {{type: 'text/x-python'}});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = 'download_declass_scenes.py';
  document.body.appendChild(a); a.click(); document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}});
document.getElementById('cart-copy').addEventListener('click', async () => {{
  if (!cart.size) return;
  const btn = document.getElementById('cart-copy');
  const old = btn.textContent;
  try {{
    await navigator.clipboard.writeText(buildCartScript());
    btn.textContent = 'Copied ✓';
  }} catch(e) {{
    btn.textContent = 'Copy failed';
  }}
  setTimeout(() => {{ btn.textContent = old; }}, 1500);
}});

updateCartUI();

// ── Satellite buttons ─────────────────────────────────────────────────────────
function syncMissionsToSat(sat, on) {{
  // When a satellite is toggled, check/uncheck its missions in the mission panel
  const missions = SAT_MISSION_MAP[sat] || [];
  if (!missions.length) return;
  missions.forEach(m => {{
    // Find which dataset this mission belongs to
    const md = MISSION_DATES[m];
    if (!md) return;
    const ds = md.ds;
    const chk = document.querySelector(`.ms-chk[data-ds="${{ds}}"][value="${{m}}"]`);
    if (chk) chk.checked = on;
  }});
  // Recompute missionActive for affected datasets
  Object.keys(MISSIONS_BY_DS).forEach(ds => {{
    const all = MISSIONS_BY_DS[ds] || [];
    const checked = [...document.querySelectorAll(`.ms-chk[data-ds="${{ds}}"]`)]
      .filter(c => c.checked).map(c => c.value);
    missionActive[ds] = checked.length === all.length ? null : new Set(checked);
  }});
}}

document.querySelectorAll('.sat-btn').forEach(btn => {{
  btn.addEventListener('click', () => {{
    const s = btn.dataset.sat;
    satActive[s] = !satActive[s];
    btn.classList.toggle('on', satActive[s]);
    syncMissionsToSat(s, satActive[s]);
    buildLayers();
  }});
}});
document.getElementById('sat-all').addEventListener('click', () => {{
  Object.keys(satActive).forEach(k => satActive[k] = true);
  document.querySelectorAll('.sat-btn').forEach(b => b.classList.add('on'));
  Object.keys(missionActive).forEach(ds => {{ missionActive[ds] = null; }});
  document.querySelectorAll('.ms-chk').forEach(c => {{ c.checked = true; }});
  buildLayers();
}});
document.getElementById('sat-none').addEventListener('click', () => {{
  Object.keys(satActive).forEach(k => satActive[k] = false);
  document.querySelectorAll('.sat-btn').forEach(b => b.classList.remove('on'));
  Object.keys(missionActive).forEach(ds => {{ missionActive[ds] = new Set(); }});
  document.querySelectorAll('.ms-chk').forEach(c => {{ c.checked = false; }});
  buildLayers();
}});

// ── Year slider ───────────────────────────────────────────────────────────────
// ── Year slider (custom — no native inputs) ────────────────────────────────
const sliderWrap = document.getElementById('slider-wrap');
const thumbLo = document.getElementById('thumb-lo');
const thumbHi = document.getElementById('thumb-hi');
const fill    = document.getElementById('slider-fill');

function sliderPct(v) {{ return (v - YEAR_MIN) / (YEAR_MAX - YEAR_MIN) * 100; }}
function sliderVal(p) {{ return Math.round(YEAR_MIN + p * (YEAR_MAX - YEAR_MIN)); }}
function sliderClamp(v, a, b) {{ return Math.max(a, Math.min(b, v)); }}

// ── Year histogram ────────────────────────────────────────────────────────────
(function buildHistogram() {{
  const el = document.getElementById('yr-histogram');
  if (!el) return;
  const maxCount = Math.max(...Object.values(YEAR_COUNTS));
  for (let y = YEAR_MIN; y <= YEAR_MAX; y++) {{
    const count = YEAR_COUNTS[y] || 0;
    const bar = document.createElement('div');
    bar.className = 'yr-bar';
    bar.dataset.year = y;
    bar.style.height = Math.max(2, Math.round((count / maxCount) * 100)) + '%';
    bar.title = `${{y}}: ${{count.toLocaleString()}} scenes`;
    bar.addEventListener('click', () => {{
      // Click a bar to set yearLo to that year; shift-click to set yearHi
      yearLo = y; yearHi = y; yearFiltering = true;
      updateSlider(); buildLayers();
    }});
    el.appendChild(bar);
  }}
}})();

function updateHistogram() {{
  document.querySelectorAll('.yr-bar').forEach(bar => {{
    const y = parseInt(bar.dataset.year);
    bar.classList.toggle('in-range', y >= yearLo && y <= yearHi);
  }});
}}

function updateSlider() {{
  const lp = sliderPct(yearLo), hp = sliderPct(yearHi);
  thumbLo.style.left = lp + '%';
  thumbHi.style.left = hp + '%';
  fill.style.left  = lp + '%';
  fill.style.width = (hp - lp) + '%';
  document.getElementById('yr-lo').textContent = yearLo;
  document.getElementById('yr-hi').textContent = yearHi;
  const active = yearLo > YEAR_MIN || yearHi < YEAR_MAX;
  fill.classList.toggle('active', active);
  updateHistogram();
}}

let sliderDragging = null;

function xToPct(clientX) {{
  const r = sliderWrap.getBoundingClientRect();
  return sliderClamp((clientX - r.left) / r.width, 0, 1);
}}

sliderWrap.addEventListener('pointerdown', e => {{
  e.preventDefault();
  sliderWrap.setPointerCapture(e.pointerId);
  const p   = xToPct(e.clientX);
  const lop = sliderPct(yearLo) / 100;
  const hip = sliderPct(yearHi) / 100;
  sliderDragging = Math.abs(p - lop) <= Math.abs(p - hip) ? 'lo' : 'hi';
  thumbLo.classList.toggle('dragging', sliderDragging === 'lo');
  thumbHi.classList.toggle('dragging', sliderDragging === 'hi');
  moveDragging(p);
}});

sliderWrap.addEventListener('pointermove', e => {{
  if (!sliderDragging) return;
  moveDragging(xToPct(e.clientX));
}});

sliderWrap.addEventListener('pointerup', () => {{
  thumbLo.classList.remove('dragging');
  thumbHi.classList.remove('dragging');
  sliderDragging = null;
}});

function moveDragging(p) {{
  const v = sliderVal(p);
  if (sliderDragging === 'lo') {{
    yearLo = sliderClamp(v, YEAR_MIN, yearHi);
  }} else {{
    yearHi = sliderClamp(v, yearLo, YEAR_MAX);
  }}
  yearFiltering = yearLo > YEAR_MIN || yearHi < YEAR_MAX;
  updateSlider();
  buildLayers();
}}

updateSlider();

// ── Reset ─────────────────────────────────────────────────────────────────────
function resetAllFilters() {{
  // Satellites: none selected, the same blank slate the page opens with
  Object.keys(satActive).forEach(k => satActive[k] = false);
  document.querySelectorAll('.sat-btn').forEach(b => b.classList.remove('on'));
  // An area search is a selection too
  if (areaFilter) document.getElementById('area-clear').click();
  // Year slider
  yearLo=YEAR_MIN; yearHi=YEAR_MAX; yearFiltering=false;
  updateSlider();
  // Dates
  dateLo=''; dateHi='';
  const dlo = document.getElementById('date-lo'), dhi = document.getElementById('date-hi');
  if (dlo) dlo.value = dlo.min;
  if (dhi) dhi.value = dhi.max;
  // Cameras
  document.querySelectorAll('.cam-btn').forEach(b => {{
    b.classList.add('on');
    cameraActive[b.dataset.ds + '|' + b.dataset.cam] = true;
  }});
  // Missions
  Object.keys(missionActive).forEach(ds => {{ missionActive[ds] = null; }});
  document.querySelectorAll('.ms-chk').forEach(c => {{ c.checked = true; }});
  // Exact date
  dateFilter = null;
  // Recently available
  recentDays = 0;
  document.querySelectorAll('.rc-btn').forEach(b => b.classList.remove('on'));
  // Frame order
  frameLo = 0; frameHi = 100;
  if (window.paintFrameSlider) window.paintFrameSlider();
  // Search
  searchQ=''; document.getElementById('search').value='';
  buildLayers();
}}
document.getElementById('reset-btn').addEventListener('click', resetAllFilters);

// ── Per-dropdown Clear buttons ─────────────────────────────────────────────────
document.querySelectorAll('.dd-clear').forEach(btn => {{
  btn.addEventListener('click', e => {{
    e.stopPropagation();
    const t = btn.dataset.target;
    if (t === 'sat') {{
      Object.keys(satActive).forEach(k => satActive[k] = true);
      document.querySelectorAll('.sat-btn').forEach(b => b.classList.add('on'));
      Object.keys(missionActive).forEach(ds => {{ missionActive[ds] = null; }});
      document.querySelectorAll('.ms-chk').forEach(c => {{ c.checked = true; }});
    }} else if (t === 'cam') {{
      document.querySelectorAll('.cam-btn').forEach(b => {{
        b.classList.add('on');
        cameraActive[b.dataset.ds + '|' + b.dataset.cam] = true;
      }});
    }} else if (t === 'date') {{
      yearLo=YEAR_MIN; yearHi=YEAR_MAX; yearFiltering=false; updateSlider();
      dateLo=''; dateHi='';
      const dlo=document.getElementById('date-lo'), dhi=document.getElementById('date-hi');
      if (dlo) dlo.value=dlo.min;
      if (dhi) dhi.value=dhi.max;
    }} else if (t === 'mission') {{
      Object.keys(missionActive).forEach(ds => {{ missionActive[ds] = null; }});
      document.querySelectorAll('.ms-chk').forEach(c => {{ c.checked = true; }});
    }} else if (t === 'recent') {{
      recentDays = 0;
      document.querySelectorAll('.rc-btn').forEach(b => b.classList.remove('on'));
    }} else if (t === 'frame') {{
      frameLo = 0; frameHi = 100;
      if (window.paintFrameSlider) window.paintFrameSlider();
    }}
    buildLayers();
  }});
}});

// ── Filter summary bar ────────────────────────────────────────────────────────
function updateFilterSummary() {{
  const bar = document.getElementById('filter-summary');
  const pills = [];

  // Satellites off
  const offSats = Object.entries(satActive).filter(([,v])=>!v).map(([k])=>k);
  const allSats = Object.keys(satActive);
  if (offSats.length > 0 && offSats.length < allSats.length) {{
    const onSats = allSats.filter(k=>satActive[k]);
    onSats.forEach(s => {{
      pills.push(`<span class="fs-pill">${{s}}<button data-action="sat" data-val="${{s}}">×</button></span>`);
    }});
  }} else if (offSats.length === allSats.length) {{
    pills.push(`<span class="fs-pill">No satellites<button data-action="sat-all">×</button></span>`);
  }}

  // Camera
  const offCams = Object.entries(cameraActive).filter(([,v])=>!v).map(([k])=>k);
  offCams.forEach(key => {{
    const [ds, cam] = key.split('|');
    const dsShort = {{'corona2':'CORONA','declassii':'GAMBIT','declassiii':'HEXAGON'}}[ds]||ds;
    pills.push(`<span class="fs-pill">${{dsShort}} ${{cam}}<button data-action="cam" data-val="${{key}}">×</button></span>`);
  }});

  // Date
  const dlo = document.getElementById('date-lo'), dhi = document.getElementById('date-hi');
  if (dateFilter) {{
    pills.push(`<span class="fs-pill">📅 ${{dateFilter}}<button data-action="exact-date">×</button></span>`);
  }} else if ((dateLo && dateLo !== dlo?.min) || (dateHi && dateHi !== dhi?.max)) {{
    const lo = dateLo || dlo?.min || '';
    const hi = dateHi || dhi?.max || '';
    pills.push(`<span class="fs-pill">${{lo}} → ${{hi}}<button data-action="date">×</button></span>`);
  }} else if (yearFiltering) {{
    pills.push(`<span class="fs-pill">${{yearLo}}–${{yearHi}}<button data-action="year">×</button></span>`);
  }}

  // Recently available
  if (recentDays > 0) {{
    const lbl = {{1:'24h', 7:'7 days', 30:'30 days', 90:'90 days'}}[recentDays] || recentDays+'d';
    pills.push(`<span class="fs-pill">🆕 New ≤ ${{lbl}}<button data-action="recent">×</button></span>`);
  }}

  // Frame order
  if (frameLo > 0 || frameHi < 100) {{
    pills.push(`<span class="fs-pill">⏱ Frames ${{frameLo}}–${{frameHi}}%<button data-action="frame">×</button></span>`);
  }}

  // Missions — one pill per dataset, never one per mission number
  Object.entries(missionActive).forEach(([ds, ms]) => {{
    if (ms === null) return;
    const dsShort = {{'corona2':'CORONA','declassii':'GAMBIT','declassiii':'HEXAGON'}}[ds]||ds;
    const total = (MISSIONS_BY_DS[ds]||[]).length;
    const label = ms.size === 0
      ? `No ${{dsShort}} missions`
      : `${{dsShort}}: ${{ms.size}} of ${{total}} missions`;
    pills.push(`<span class="fs-pill">${{label}}<button data-action="mission-ds" data-val="${{ds}}">×</button></span>`);
  }});

  if (pills.length === 0) {{
    bar.innerHTML = '';
    bar.classList.remove('visible');
    return;
  }}

  bar.innerHTML = pills.join('') +
    `<button class="fs-clear-all" onclick="resetAllFilters()">Clear all</button>`;
  bar.classList.add('visible');

  // Wire up pill ✕ buttons
  bar.querySelectorAll('.fs-pill button').forEach(btn => {{
    btn.addEventListener('click', e => {{
      e.stopPropagation();
      const action = btn.dataset.action;
      if (action === 'sat') {{
        const s = btn.dataset.val;
        satActive[s] = false;
        document.querySelector(`.sat-btn[data-sat="${{s}}"]`)?.classList.remove('on');
        syncMissionsToSat(s, false);
      }} else if (action === 'sat-all') {{
        Object.keys(satActive).forEach(k => satActive[k]=true);
        document.querySelectorAll('.sat-btn').forEach(b=>b.classList.add('on'));
        Object.keys(missionActive).forEach(ds=>{{missionActive[ds]=null;}});
        document.querySelectorAll('.ms-chk').forEach(c=>{{c.checked=true;}});
      }} else if (action === 'cam') {{
        const key = btn.dataset.val;
        cameraActive[key] = true;
        document.querySelector(`.cam-btn[data-ds="${{key.split('|')[0]}}"][data-cam="${{key.split('|')[1]}}"]`)?.classList.add('on');
      }} else if (action === 'exact-date') {{
        dateFilter = null;
      }} else if (action === 'date') {{
        dateLo=''; dateHi='';
        const dlo=document.getElementById('date-lo'), dhi=document.getElementById('date-hi');
        if (dlo) dlo.value=dlo.min; if (dhi) dhi.value=dhi.max;
      }} else if (action === 'year') {{
        yearLo=YEAR_MIN; yearHi=YEAR_MAX; yearFiltering=false; updateSlider();
      }} else if (action === 'mission-ds') {{
        const ds=btn.dataset.val;
        missionActive[ds]=null;
        document.querySelectorAll(`.ms-chk[data-ds="${{ds}}"]`).forEach(c=>{{c.checked=true;}});
      }} else if (action === 'recent') {{
        recentDays = 0;
        document.querySelectorAll('.rc-btn').forEach(b => b.classList.remove('on'));
      }} else if (action === 'frame') {{
        frameLo = 0; frameHi = 100;
        if (window.paintFrameSlider) window.paintFrameSlider();
      }}
      buildLayers();
    }});
  }});
}}

// ── Camera filter ─────────────────────────────────────────────────────────────
document.querySelectorAll('.cam-btn').forEach(btn => {{
  btn.addEventListener('click', () => {{
    const key = btn.dataset.ds + '|' + btn.dataset.cam;
    cameraActive[key] = !cameraActive[key];
    btn.classList.toggle('on', cameraActive[key]);
    buildLayers();
  }});
}});

// ── Frame-order slider ────────────────────────────────────────────────────────
(function initFrameSlider() {{
  const el = document.getElementById('fr-slider');
  const fill = el.querySelector('.fr-fill');
  const thumbs = [0, 1].map(i => {{
    const t = document.createElement('div');
    t.className = 'fr-thumb'; t.tabIndex = 0; t.setAttribute('role', 'slider');
    t.setAttribute('aria-label', i === 0 ? 'Start of range' : 'End of range');
    el.appendChild(t); return t;
  }});
  let drag = null;
  const pos = v => 7 + v / 100 * (el.clientWidth - 14);
  window.paintFrameSlider = function () {{
    thumbs[0].style.left = pos(frameLo) + 'px';
    thumbs[1].style.left = pos(frameHi) + 'px';
    fill.style.left = pos(frameLo) + 'px';
    fill.style.width = Math.max(0, pos(frameHi) - pos(frameLo)) + 'px';
    thumbs[0].setAttribute('aria-valuenow', frameLo);
    thumbs[1].setAttribute('aria-valuenow', frameHi);
    document.getElementById('fr-read').textContent =
      (frameLo === 0 && frameHi === 100) ? 'all frames' : frameLo + '%–' + frameHi + '%';
  }};
  const valAt = clientX => {{
    const r = el.getBoundingClientRect();
    return Math.round(Math.max(0, Math.min(1, (clientX - r.left - 7) / (r.width - 14))) * 100);
  }};
  function apply(v) {{
    if (drag === 0) frameLo = Math.min(v, frameHi); else frameHi = Math.max(v, frameLo);
    window.paintFrameSlider(); buildLayers();
  }}
  el.addEventListener('pointerdown', e => {{
    const v = valAt(e.clientX);
    drag = Math.abs(v - frameLo) <= Math.abs(v - frameHi) ? 0 : 1;
    el.setPointerCapture(e.pointerId); apply(v);
  }});
  el.addEventListener('pointermove', e => {{ if (drag !== null) apply(valAt(e.clientX)); }});
  ['pointerup','pointercancel'].forEach(ev => el.addEventListener(ev, () => {{ drag = null; }}));
  thumbs.forEach((t, i) => t.addEventListener('keydown', e => {{
    const d = e.key === 'ArrowLeft' ? -1 : e.key === 'ArrowRight' ? 1 : 0;
    if (!d) return;
    e.preventDefault(); drag = i; apply((i === 0 ? frameLo : frameHi) + d); drag = null;
  }}));
  window.paintFrameSlider();
}})();

document.querySelectorAll('[data-frame]').forEach(btn => {{
  btn.addEventListener('click', () => {{
    frameLo = 0; frameHi = parseInt(btn.dataset.frame, 10);
    window.paintFrameSlider(); buildLayers();
  }});
}});

// ── Recently-available filter ─────────────────────────────────────────────────
document.querySelectorAll('.rc-btn').forEach(btn => {{
  btn.addEventListener('click', () => {{
    const d = parseInt(btn.dataset.days);
    recentDays = (recentDays === d) ? 0 : d;  // click again to turn off
    document.querySelectorAll('.rc-btn').forEach(b =>
      b.classList.toggle('on', parseInt(b.dataset.days) === recentDays));
    buildLayers();
  }});
}});

// ── Exact date filter ─────────────────────────────────────────────────────────
document.getElementById('date-lo').addEventListener('change', e => {{
  dateLo = e.target.value;
  // Keep year slider in sync
  if (dateLo) {{
    const y = parseInt(dateLo.slice(0,4));
    if (y > yearLo) {{ yearLo = Math.min(y, yearHi); updateSlider(); }}
  }}
  buildLayers();
}});
document.getElementById('date-hi').addEventListener('change', e => {{
  dateHi = e.target.value;
  if (dateHi) {{
    const y = parseInt(dateHi.slice(0,4));
    if (y < yearHi) {{ yearHi = Math.max(y, yearLo); updateSlider(); }}
  }}
  buildLayers();
}});

// ── Dropdown system ───────────────────────────────────────────────────────────
const DD_PAIRS = [
  ['tb-sat',     'dd-sat'],
  ['tb-cam',     'dd-cam'],
  ['tb-date',    'dd-date'],
  ['tb-mission', 'dd-mission'],
  ['tb-frame',   'dd-frame'],
  ['tb-recent',  'dd-recent'],
];

function closeAllDropdowns(except) {{
  DD_PAIRS.forEach(([btnId, panelId]) => {{
    if (panelId === except) return;
    document.getElementById(btnId).classList.remove('active');
    document.getElementById(panelId).classList.remove('open');
  }});
}}

DD_PAIRS.forEach(([btnId, panelId]) => {{
  const btn   = document.getElementById(btnId);
  const panel = document.getElementById(panelId);
  btn.addEventListener('click', e => {{
    e.stopPropagation();
    const opening = !panel.classList.contains('open');
    closeAllDropdowns(null);
    if (opening) {{
      // Position relative to #filters, clamped so panel doesn't overflow right edge
      const filtersEl = document.getElementById('filters');
      const filtersRect = filtersEl.getBoundingClientRect();
      const btnRect = btn.getBoundingClientRect();
      const panelWidth = 280;
      let left = btnRect.left - filtersRect.left;
      if (left + panelWidth > filtersRect.width) {{
        left = filtersRect.width - panelWidth;
      }}
      panel.style.left = Math.max(0, left) + 'px';
      btn.classList.add('active');
      panel.classList.add('open');
    }}
  }});
}});

// Close on outside click
document.addEventListener('click', () => closeAllDropdowns(null));
document.querySelectorAll('.dd-panel').forEach(p =>
  p.addEventListener('click', e => e.stopPropagation()));

// Update toolbar button state to reflect active filters
function updateToolbarState() {{
  // Which datasets have at least one active satellite?
  const activeDsSet = new Set(
    Object.entries(satActive).filter(([,v])=>v).map(([k])=>SAT_DS[k]).filter(Boolean)
  );

  // Show/hide camera chips by dataset
  let anyCamVisible = false;
  document.querySelectorAll('.cam-btn').forEach(b => {{
    const visible = activeDsSet.has(b.dataset.ds);
    b.style.display = visible ? '' : 'none';
    if (visible) anyCamVisible = true;
  }});
  document.getElementById('tb-cam').style.display = anyCamVisible ? '' : 'none';

  // Show/hide mission groups AND individual missions by active satellites
  const activeSats = new Set(Object.entries(satActive).filter(([,v])=>v).map(([k])=>k));

  let anyMissionVisible = false;
  document.querySelectorAll('.ms-group').forEach(g => {{
    const ds = g.dataset.ds;
    if (!activeDsSet.has(ds)) {{
      g.style.display = 'none';
      return;
    }}
    // Within the group, show only missions belonging to an active satellite
    let anyItemVisible = false;
    g.querySelectorAll('.ms-item').forEach(item => {{
      const chk = item.querySelector('.ms-chk');
      const mission = chk?.value;
      // Check if this mission belongs to any active satellite
      const missionBelongsToActiveSat = [...activeSats].some(sat => {{
        const satMissions = SAT_MISSION_MAP[sat] || [];
        return satMissions.includes(mission);
      }});
      item.style.display = missionBelongsToActiveSat ? '' : 'none';
      if (missionBelongsToActiveSat) anyItemVisible = true;
    }});
    g.style.display = anyItemVisible ? '' : 'none';
    if (anyItemVisible) anyMissionVisible = true;
  }});
  document.getElementById('tb-mission').style.display = anyMissionVisible ? '' : 'none';

  // Toolbar has-filter states
  const anySat = Object.values(satActive).some(Boolean);
  const allSat = Object.values(satActive).every(Boolean);
  document.getElementById('tb-sat').classList.toggle('has-filter', anySat && !allSat);

  const camOff = Object.entries(cameraActive)
    .some(([key, v]) => !v && activeDsSet.has(key.split('|')[0]));
  document.getElementById('tb-cam').classList.toggle('has-filter', camOff);

  const dateFiltered = (dateLo && dateLo !== document.getElementById('date-lo').min) ||
                       (dateHi && dateHi !== document.getElementById('date-hi').max) ||
                       yearFiltering;
  document.getElementById('tb-date').classList.toggle('has-filter', dateFiltered);

  const missionFiltered = Object.entries(missionActive)
    .some(([ds, ms]) => ms !== null && activeDsSet.has(ds));
  document.getElementById('tb-mission').classList.toggle('has-filter', missionFiltered);

  document.getElementById('tb-recent').classList.toggle('has-filter', recentDays > 0);
  document.getElementById('tb-frame').classList.toggle('has-filter', frameLo > 0 || frameHi < 100);
}}

// ── Mission checkboxes
document.querySelectorAll('.ms-chk').forEach(chk => {{
  chk.addEventListener('change', () => {{
    const ds = chk.dataset.ds;
    const checked = [...document.querySelectorAll(`.ms-chk[data-ds="${{ds}}"]`)]
      .filter(c => c.checked).map(c => c.value);
    const all = MISSIONS_BY_DS[ds] || [];
    missionActive[ds] = checked.length === all.length ? null : new Set(checked);
    buildLayers();
  }});
}});

// Mission all/none buttons
document.querySelectorAll('.ms-all').forEach(btn => {{
  btn.addEventListener('click', () => {{
    const ds     = btn.dataset.ds;
    const all    = btn.dataset.action === 'all';
    document.querySelectorAll(`.ms-chk[data-ds="${{ds}}"]`).forEach(c => {{ c.checked = all; }});
    missionActive[ds] = all ? null : new Set();
    buildLayers();
  }});
}});

// ── Basemap ───────────────────────────────────────────────────────────────────
document.getElementById('bm-select').addEventListener('change', e => setBasemap(e.target.value));

// ── Search with zoom ─────────────────────────────────────────────────────────
let st;
// ── Coordinate search ──────────────────────────────────────────────────────────
// Matches "26.311583, 82.444639" (comma, whitespace, or both between the numbers)
let coordMarker = null;
// The search pin goes away as soon as its popup is closed (a click on the map
// closes it), so a pin can't be left sitting on the map with nothing explaining it.
function clearPin() {{
  if (coordMarker) {{ map.removeLayer(coordMarker); coordMarker = null; }}
}}
function tryCoordSearch(str) {{
  const m = str.match(/^\\s*(-?\\d{{1,3}}(?:\\.\\d+)?)\\s*[,\\s]\\s*(-?\\d{{1,3}}(?:\\.\\d+)?)\\s*$/);
  if (!m) return false;
  const lat = parseFloat(m[1]), lon = parseFloat(m[2]);
  if (!isFinite(lat) || !isFinite(lon)) return false;
  if (lat < -90 || lat > 90 || lon < -180 || lon > 180) return false;
  if (coordMarker) map.removeLayer(coordMarker);
  coordMarker = L.marker([lat, lon]).addTo(map)
    .bindPopup(lat.toFixed(6) + ', ' + lon.toFixed(6));
  coordMarker.on('popupclose', clearPin);
  if (globeMode) {{ document.getElementById('globe-btn').click(); }}
  map.setView([lat, lon], 11);
  coordMarker.openPopup();
  return true;
}}

// ── Place-name search ─────────────────────────────────────────────────────────
// Runs on Enter rather than per keystroke: OpenStreetMap's Nominatim usage
// policy rules out autocomplete. Entity IDs contain a digit and no spaces, which
// is how a place name is told apart from one.
const looksLikeId = q => /^[A-Za-z0-9_-]+$/.test(q) && /\\d/.test(q);
let placeAbort = null;
function closePlaceResults() {{
  const box = document.getElementById('search-results');
  box.style.display = 'none'; box.textContent = '';
}}
function placeNote(text) {{
  const box = document.getElementById('search-results');
  box.textContent = '';
  const d = document.createElement('div');
  d.className = 'sr-note'; d.textContent = text;
  box.appendChild(d); box.style.display = 'block';
}}
function gotoPlace(p) {{
  if (globeMode) document.getElementById('globe-btn').click();
  const lat = parseFloat(p.lat), lon = parseFloat(p.lon);
  if (!isFinite(lat) || !isFinite(lon)) return;
  if (coordMarker) map.removeLayer(coordMarker);
  const label = document.createElement('div');
  label.textContent = (p.display_name || '').split(',').slice(0, 3).join(',');
  coordMarker = L.marker([lat, lon]).addTo(map).bindPopup(label);
  coordMarker.on('popupclose', clearPin);
  const bb = p.boundingbox;
  if (bb && bb.length === 4) map.fitBounds([[+bb[0], +bb[2]], [+bb[1], +bb[3]]], {{padding: [40, 40], maxZoom: 12}});
  else map.setView([lat, lon], 10);
  coordMarker.openPopup();
}}
async function placeSearch(q) {{
  if (placeAbort) placeAbort.abort();
  placeAbort = new AbortController();
  placeNote('Searching…');
  try {{
    const r = await fetch('https://nominatim.openstreetmap.org/search?format=jsonv2&limit=5&accept-language=en&q=' +
                          encodeURIComponent(q), {{signal: placeAbort.signal}});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const hits = await r.json();
    if (!hits.length) {{ placeNote('No places found for "' + q + '".'); return; }}
    gotoPlace(hits[0]);
    if (hits.length === 1) {{ closePlaceResults(); return; }}
    // Several matches: go to the best one and list the rest to pick from.
    const box = document.getElementById('search-results');
    box.textContent = '';
    hits.forEach((h, i) => {{
      const d = document.createElement('div');
      d.className = 'sr-item' + (i === 0 ? ' on' : '');
      d.textContent = h.display_name;
      d.addEventListener('click', () => {{
        gotoPlace(h);
        box.querySelectorAll('.sr-item').forEach(x => x.classList.toggle('on', x === d));
      }});
      box.appendChild(d);
    }});
    box.style.display = 'block';
  }} catch (e) {{
    if (e.name !== 'AbortError') placeNote('Place search is unavailable right now.');
  }}
}}
document.getElementById('search').addEventListener('keydown', e => {{
  if (e.key === 'Escape') {{ closePlaceResults(); return; }}
  if (e.key !== 'Enter') return;
  const q = e.target.value.trim();
  if (!q || tryCoordSearch(q)) return;
  // An ID that matches a scene is handled by the filter; anything else is a place.
  if (looksLikeId(q)) {{
    const ql = q.toLowerCase();
    if (GEOJSON.features.some(f => (f.properties.entityId || '').toLowerCase().includes(ql) ||
                                   (f.properties.displayId || '').toLowerCase().includes(ql))) return;
  }}
  placeSearch(q);
}});
document.addEventListener('click', e => {{
  if (!e.target.closest('#search-wrap')) closePlaceResults();
}});

document.getElementById('search').addEventListener('input', e => {{
  clearTimeout(st);
  st = setTimeout(() => {{
    searchQ = e.target.value.trim();
    // Coordinate jump takes priority over entity-ID filtering
    if (tryCoordSearch(searchQ)) {{ searchQ = ''; return; }}
    // Only ID-like text filters the scenes; a place name would empty the map.
    if (!looksLikeId(searchQ)) searchQ = '';
    closePlaceResults();
    if (coordMarker) {{ map.removeLayer(coordMarker); coordMarker = null; }}
    buildLayers();
    if (searchQ.length >= 4) {{
      const matches = GEOJSON.features.filter(f =>
        (f.properties.displayId || '').toLowerCase().includes(searchQ.toLowerCase()) ||
        (f.properties.entityId  || '').toLowerCase().includes(searchQ.toLowerCase())
      );
      if (matches.length === 1) {{
        const b = L.geoJSON(matches[0]).getBounds();
        if (b.isValid()) map.fitBounds(b, {{padding:[40,40], maxZoom:10}});
      }} else if (matches.length > 1 && matches.length <= 50) {{
        const group = L.featureGroup(matches.map(f => L.geoJSON(f)));
        const b = group.getBounds();
        if (b.isValid()) map.fitBounds(b, {{padding:[40,40], maxZoom:8}});
      }}
    }}
  }}, 300);
}});

// ── Overlays ──────────────────────────────────────────────────────────────────
// Hardcoded Cold War sites (instant, no API needed)
const CW_SILOS = [
  // United States ICBM fields
  {{n:"Minot AFB (Minuteman III)",         lat:48.4156, lon:-101.3580, k:"silos"}},
  {{n:"Malmstrom AFB (Minuteman III)",      lat:47.5077, lon:-111.1838, k:"silos"}},
  {{n:"F.E. Warren AFB (Minuteman III)",    lat:41.1450, lon:-104.8692, k:"silos"}},
  {{n:"Grand Forks AFB silo field",         lat:47.9611, lon:-97.4011,  k:"silos"}},
  {{n:"Ellsworth AFB (Minuteman II)",       lat:44.1451, lon:-103.1035, k:"silos"}},
  {{n:"Whiteman AFB (Minuteman II)",        lat:38.7279, lon:-93.5479,  k:"silos"}},
  {{n:"McConnell AFB (Titan II)",           lat:37.6218, lon:-97.2682,  k:"silos"}},
  {{n:"Davis-Monthan AFB (Titan II)",       lat:32.1665, lon:-110.8831, k:"silos"}},
  {{n:"Little Rock AFB (Titan II)",         lat:34.9169, lon:-92.1498,  k:"silos"}},
  {{n:"Vandenberg SFB (test silos)",        lat:34.7420, lon:-120.5724, k:"silos"}},
  {{n:"Atlas F Silo — Wichita KS",          lat:37.5420, lon:-97.6350,  k:"silos"}},
  {{n:"Atlas E Silo — Fairchild AFB",       lat:47.6151, lon:-117.9559, k:"silos"}},
  {{n:"Titan I Complex — Lowry AFB",        lat:39.7220, lon:-104.5950, k:"silos"}},
  {{n:"Peacekeeper silo — Warren",          lat:41.1500, lon:-104.8200, k:"silos"}},
  // Soviet / Russian ICBM fields
  {{n:"Plesetsk Cosmodrome (ICBM test)",    lat:62.9271, lon:40.5777,   k:"silos"}},
  {{n:"Dombarovsky ICBM field",             lat:50.7936, lon:59.8586,   k:"silos"}},
  {{n:"Kozelsk ICBM field (SS-19)",         lat:54.0363, lon:35.7847,   k:"silos"}},
  {{n:"Tatishchevo ICBM field (SS-19)",     lat:51.6736, lon:45.9730,   k:"silos"}},
  {{n:"Uzhur ICBM field (SS-18 Satan)",     lat:55.3000, lon:89.8167,   k:"silos"}},
  {{n:"Pervomaysk SS-24 silos (Ukraine)",   lat:48.0450, lon:30.8550,   k:"silos"}},
  {{n:"Derazhnya SS-19 silos (Ukraine)",    lat:49.2614, lon:27.3972,   k:"silos"}},
  {{n:"Kartaly ICBM field",                 lat:53.0667, lon:60.6833,   k:"silos"}},
  {{n:"Bershet ICBM field (Perm)",          lat:57.9500, lon:55.9500,   k:"silos"}},
  {{n:"Aleysk ICBM field (Siberia)",        lat:52.5000, lon:82.8000,   k:"silos"}},
  {{n:"Zhangiz-Tobe (Kazakhstan)",          lat:49.8000, lon:82.2000,   k:"silos"}},
  {{n:"Plokštinė R-12 MRBM (Lithuania)",   lat:55.8506, lon:22.0428,   k:"silos"}},
  {{n:"Gyrovoye SS-20 depot (Russia)",      lat:55.1500, lon:37.5000,   k:"silos"}},
  // China
  {{n:"DF-5 Silo Field — Luoning",          lat:34.3900, lon:111.6700,  k:"silos"}},
  {{n:"DF-41 Silo Field — Yumen",           lat:40.2800, lon:97.0500,   k:"silos"}},
  {{n:"DF-41 Silo Field — Hami",            lat:42.8000, lon:93.5000,   k:"silos"}},
  // France
  {{n:"Plateau d'Albion S-3 IRBM field",   lat:44.1167, lon:5.6167,    k:"silos"}},
];

const CW_AIRBASES = [
  // USA Cold War strategic airbases
  {{n:"Thule Air Base (Greenland)",         lat:76.5311, lon:-68.7032,  k:"airbases"}},
  {{n:"Eielson AFB (Alaska)",               lat:64.6654, lon:-147.1021, k:"airbases"}},
  {{n:"Elmendorf AFB (Alaska)",             lat:61.2507, lon:-149.8066, k:"airbases"}},
  {{n:"Loring AFB (Maine)",                 lat:46.9496, lon:-67.8879,  k:"airbases"}},
  {{n:"Plattsburgh AFB (New York)",         lat:44.6509, lon:-73.4682,  k:"airbases"}},
  {{n:"Griffiss AFB (New York)",            lat:43.2338, lon:-75.4068,  k:"airbases"}},
  {{n:"Westover AFB (Massachusetts)",       lat:42.1963, lon:-72.5348,  k:"airbases"}},
  {{n:"Barksdale AFB (Louisiana)",          lat:32.5018, lon:-93.6627,  k:"airbases"}},
  {{n:"Dyess AFB (Texas)",                  lat:32.4208, lon:-99.8543,  k:"airbases"}},
  {{n:"Ellsworth AFB (South Dakota)",       lat:44.1451, lon:-103.1035, k:"airbases"}},
  {{n:"Offutt AFB — SAC HQ (Nebraska)",     lat:41.1182, lon:-95.9124,  k:"airbases"}},
  {{n:"Minot AFB (North Dakota)",           lat:48.4156, lon:-101.3580, k:"airbases"}},
  {{n:"Malmstrom AFB (Montana)",            lat:47.5077, lon:-111.1838, k:"airbases"}},
  {{n:"March AFB (California)",             lat:33.8808, lon:-117.2590, k:"airbases"}},
  {{n:"Castle AFB (California)",            lat:37.3808, lon:-120.5680, k:"airbases"}},
  {{n:"Fairchild AFB (Washington)",         lat:47.6151, lon:-117.6559, k:"airbases"}},
  {{n:"Grand Forks AFB (North Dakota)",     lat:47.9611, lon:-97.4011,  k:"airbases"}},
  {{n:"Seymour Johnson AFB (NC)",           lat:35.3394, lon:-77.9606,  k:"airbases"}},
  {{n:"Sawyer AFB (Michigan)",              lat:46.3528, lon:-87.3952,  k:"airbases"}},
  // NATO Europe forward bases
  {{n:"RAF Lakenheath (UK)",                lat:52.4093, lon:0.5610,    k:"airbases"}},
  {{n:"RAF Mildenhall (UK)",                lat:52.3619, lon:0.4864,    k:"airbases"}},
  {{n:"RAF Upper Heyford (UK)",             lat:51.9333, lon:-1.2333,   k:"airbases"}},
  {{n:"RAF Greenham Common (UK)",           lat:51.3667, lon:-1.3000,   k:"airbases"}},
  {{n:"Ramstein AB (West Germany)",         lat:49.4369, lon:7.6003,    k:"airbases"}},
  {{n:"Spangdahlem AB (West Germany)",      lat:49.9726, lon:6.6925,    k:"airbases"}},
  {{n:"Bitburg AB (West Germany)",          lat:49.9455, lon:6.5648,    k:"airbases"}},
  {{n:"Hahn AB (West Germany)",             lat:50.0133, lon:7.2686,    k:"airbases"}},
  {{n:"Zweibrücken AB (West Germany)",      lat:49.2094, lon:7.4003,    k:"airbases"}},
  {{n:"Soesterberg AB (Netherlands)",       lat:52.1277, lon:5.2761,    k:"airbases"}},
  {{n:"Volkel AB (Netherlands)",            lat:51.6564, lon:5.7073,    k:"airbases"}},
  {{n:"Kleine Brogel AB (Belgium)",         lat:51.1683, lon:5.4700,    k:"airbases"}},
  {{n:"Aviano AB (Italy)",                  lat:46.0319, lon:12.5966,   k:"airbases"}},
  {{n:"Incirlik AB (Turkey)",               lat:37.0021, lon:35.4258,   k:"airbases"}},
  {{n:"Torrejon AB (Spain)",                lat:40.4967, lon:-3.4456,   k:"airbases"}},
  {{n:"Morón AB (Spain)",                   lat:37.1749, lon:-5.6149,   k:"airbases"}},
  {{n:"Keflavík NAS (Iceland)",             lat:63.9850, lon:-22.6056,  k:"airbases"}},
  {{n:"Andøya Air Base (Norway)",           lat:69.2925, lon:16.1444,   k:"airbases"}},
  {{n:"Bodø Main Air Station (Norway)",     lat:67.2692, lon:14.3653,   k:"airbases"}},
  // Soviet / Warsaw Pact strategic airbases
  {{n:"Kubinka AB (Soviet bombers)",        lat:55.6113, lon:36.6597,   k:"airbases"}},
  {{n:"Engel's AB (Tu-95 Bears)",           lat:51.4629, lon:46.1771,   k:"airbases"}},
  {{n:"Ryazan Dyagilevo (Tu-22)",           lat:54.6147, lon:39.5714,   k:"airbases"}},
  {{n:"Mochische AB (Tu-95)",               lat:54.8400, lon:82.9400,   k:"airbases"}},
  {{n:"Dolon AB (Tu-95 Bears)",             lat:49.9467, lon:76.0300,   k:"airbases"}},
  {{n:"Ukrainka AB (Tu-95/160 Bears)",      lat:51.1694, lon:128.4469,  k:"airbases"}},
  {{n:"Soltsy-2 AB (Tu-16 Badgers)",        lat:58.1400, lon:30.3000,   k:"airbases"}},
  {{n:"Zhukovka AB (Blackjacks)",           lat:53.5700, lon:33.7500,   k:"airbases"}},
  {{n:"Mirgorod AB (Ukraine)",              lat:49.9553, lon:33.6136,   k:"airbases"}},
  {{n:"Bykhov AB (Belarus)",                lat:53.5167, lon:30.2333,   k:"airbases"}},
  {{n:"Templin AB (East Germany)",          lat:53.1167, lon:13.5000,   k:"airbases"}},
  {{n:"Wittstock AB (East Germany)",        lat:53.2167, lon:12.5000,   k:"airbases"}},
  {{n:"Welzow AB (East Germany)",           lat:51.5833, lon:14.1333,   k:"airbases"}},
  {{n:"Legnica AB (Poland)",                lat:51.2000, lon:16.2000,   k:"airbases"}},
  {{n:"Lask AB (Poland)",                   lat:51.5517, lon:19.1808,   k:"airbases"}},
];

// Overlay sites, built from OpenStreetMap at publish time (fetch_overlays.py)
// and served from R2 next to the scene data.
//
// This used to pull the OurAirports CSV and keep rows where type == 'military'.
// That column only ever holds small_airport / medium_airport / large_airport /
// heliport / seaplane_base / balloonport / closed — 'military' is not one of
// them — so the filter matched nothing, and the map downloaded 12.7MB on every
// toggle to render zero extra markers. OSM tags these properly.
const OVERLAY_URL = '/data/overlays.geojson';

// Every overlay category the data file may carry. airbases/silos also have a
// curated Cold War list merged in; the rest come straight from overlays.geojson
// (OSM, plus the curated test sites baked in by fetch_overlays.py).
const OV_CATS   = ['airbases', 'silos', 'nuclear', 'naval', 'spaceport', 'testsite'];
const OV_COLORS = {{airbases:'#4d9fff', silos:'#ff4d4d', nuclear:'#4de08a',
                   naval:'#40c4d6', spaceport:'#ffd54d', testsite:'#e879f9'}};

const ovLayers = {{}};
let overlayCache = null;      // {{airbases:[...], silos:[...], ...}} once loaded
let overlayPromise = null;    // in-flight fetch, so two clicks share one request

function loadOverlayData() {{
  if (overlayCache) return Promise.resolve(overlayCache);
  if (overlayPromise) return overlayPromise;

  overlayPromise = fetch(OVERLAY_URL)
    .then(r => {{
      if (!r.ok) throw new Error('overlays ' + r.status);
      return r.json();
    }})
    .then(gj => {{
      const byKind = {{}};
      for (const k of OV_CATS) byKind[k] = [];
      for (const f of gj.features || []) {{
        const k = f.properties && f.properties.k;
        const c = f.geometry && f.geometry.coordinates;
        if (!byKind[k] || !c) continue;
        byKind[k].push({{n: f.properties.n, lat: c[1], lon: c[0], k}});
      }}
      overlayCache = byKind;
      return byKind;
    }})
    .catch(e => {{
      // Not fatal: the curated Cold War lists below still render.
      console.warn('overlay data unavailable, using curated sites only:', e);
      overlayPromise = null;
      return null;
    }});

  return overlayPromise;
}}

// Only airbases and silos have curated Cold War lists; the rest are OSM (or,
// for test sites, curated inside overlays.geojson) so they merge against [].
function curatedFor(key) {{
  return key === 'silos' ? CW_SILOS : key === 'airbases' ? CW_AIRBASES : [];
}}

function ovMarker(lat, lon, name, key) {{
  const c = OV_COLORS[key] || '#aaa';
  return L.circleMarker([lat, lon], {{
    radius:5, color:c, fillColor:c, fillOpacity:.75, weight:1.5, opacity:.9
  }}).bindPopup(
    `<div style="font-size:11px;color:#ccc;background:#141414;padding:6px 10px;border-radius:6px;max-width:200px">${{name}}</div>`,
    {{className:'ov-popup', closeButton:false}}
  );
}}

// Merge OSM sites over the curated Cold War list, dropping anything within
// ~5km of a curated site so a base doesn't get two markers under two names.
function mergeSites(curated, fetched) {{
  if (!fetched || !fetched.length) return curated.slice();
  const merged = curated.slice();
  for (const site of fetched) {{
    const dupe = curated.some(c =>
      Math.abs(c.lat - site.lat) < 0.05 && Math.abs(c.lon - site.lon) < 0.05);
    if (!dupe) merged.push(site);
  }}
  return merged;
}}

// ── Unscanned scenes by area ──────────────────────────────────────────────────
// About 700,000 unscanned frames exist: far too many to hold in the page. But the
// zoom-8 tiles of the tile archive contain every one of them, so the page fetches
// only the tiles under an area the user chooses (this view, a drawn box, or a
// point), decodes them, and adds the unscanned footprints found there to the map as
// ordinary scenes: filters, the results list, hover and the preview all apply.
const AREA_Z = 8, AREA_MAX_TILES = 48, AREA_DENSE_BYTES = 400000;
let areaPM = null, areaLayer = null;
// The search box ({{pts: [corner, opposite corner]}}) and its drag handles.
let areaShape = null, areaHandles = null, areaSeq = 0;
const areaTiles = new Map();   // tiles already fetched, so adjusting an area is quick
// The Overlays button and panel sit inside the map element, so without this a click
// on them also counts as a click on the map (picking an area, opening a footprint).
for (const id of ['ov-panel', 'ov-toggle', 'area-panel', 'area-open']) {{
  const el = document.getElementById(id);
  if (el) {{ L.DomEvent.disableClickPropagation(el); L.DomEvent.disableScrollPropagation(el); }}
}}
function areaStatus(msg, cls) {{
  const el = document.getElementById('area-status');
  el.textContent = msg; el.className = cls || '';
}}
function lonLatToTile(lon, lat, z) {{
  const n = 2 ** z, r = Math.max(-85.05, Math.min(85.05, lat)) * Math.PI / 180;
  const x = Math.floor((Math.max(-180, Math.min(179.999, lon)) + 180) / 360 * n);
  const y = Math.floor((1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * n);
  return [Math.max(0, Math.min(n - 1, x)), Math.max(0, Math.min(n - 1, y))];
}}
function geomBBox(g) {{
  let x0 = 180, y0 = 90, x1 = -180, y1 = -90;
  const polys = g.type === 'Polygon' ? [g.coordinates] : g.coordinates;
  for (const poly of polys) for (const ring of poly) for (const c of ring) {{
    if (c[0] < x0) x0 = c[0]; if (c[0] > x1) x1 = c[0];
    if (c[1] < y0) y0 = c[1]; if (c[1] > y1) y1 = c[1];
  }}
  return [x0, y0, x1, y1];
}}
// Does a footprint actually touch a lon/lat rectangle? (A slanted strip's bounding
// box overlaps far more than the strip does.) True if any edge crosses the
// rectangle, which includes a corner inside it, or if the rectangle sits inside.
function segHitsRect(x1, y1, x2, y2, w, s, e, n) {{
  let t0 = 0, t1 = 1;
  const dx = x2 - x1, dy = y2 - y1;
  for (const [p, q] of [[-dx, x1 - w], [dx, e - x1], [-dy, y1 - s], [dy, n - y1]]) {{
    if (p === 0) {{ if (q < 0) return false; continue; }}
    const r = q / p;
    if (p < 0) {{ if (r > t1) return false; if (r > t0) t0 = r; }}
    else {{ if (r < t0) return false; if (r < t1) t1 = r; }}
  }}
  return true;
}}
function geomHitsRect(g, w, s, e, n) {{
  const polys = g.type === 'Polygon' ? [g.coordinates] : g.coordinates;
  for (const poly of polys) {{
    for (const ring of poly) {{
      for (let i = 1; i < ring.length; i++) {{
        if (segHitsRect(ring[i - 1][0], ring[i - 1][1], ring[i][0], ring[i][1], w, s, e, n)) return true;
      }}
    }}
  }}
  return geomHas(g, (w + e) / 2, (s + n) / 2);
}}
// The map filter while an area search is active.
function inAreaFilter(f) {{
  const a = areaFilter;
  if (f.properties.scanned !== false && !a.scanned) return false;
  const g = f.geometry;
  if (!g || (g.type !== 'Polygon' && g.type !== 'MultiPolygon')) return false;
  const bb = featBBox(f);
  if (!bb || bb[2] < a.w || bb[0] > a.e || bb[3] < a.s || bb[1] > a.n) return false;
  return a.pt ? geomHas(g, a.pt[0], a.pt[1]) : geomHitsRect(g, a.w, a.s, a.e, a.n);
}}
function areaSummary() {{
  const shown = visibleFeats.length;
  const un = visibleFeats.filter(f => f.properties.scanned === false).length;
  return 'Showing ' + shown.toLocaleString() + ' scene' + (shown === 1 ? '' : 's') + ' in this area (' +
         (shown - un).toLocaleString() + ' scanned, ' + un.toLocaleString() + ' unscanned).';
}}

async function areaLoad(w, s, e, n, pt) {{
  const seq = ++areaSeq;   // a newer search (or Clear) overrides one still loading
  if (!window.pmtiles || !window.MVT) {{ areaStatus('The tile reader did not load; reload the page.', 'err'); return; }}
  const [x0, y0] = lonLatToTile(w, n, AREA_Z), [x1, y1] = lonLatToTile(e, s, AREA_Z);
  const jobs = [], tileLon = x => x / 2 ** AREA_Z * 360 - 180;
  const tileLat = y => Math.atan(Math.sinh(Math.PI * (1 - 2 * y / 2 ** AREA_Z))) * 180 / Math.PI;
  for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {{
    jobs.push([x, y]);
  }}
  const count = jobs.length;
  if (count > AREA_MAX_TILES) {{
    areaStatus('That area covers ' + count + ' map tiles (the limit is ' + AREA_MAX_TILES +
               '). Drag the handles to make it smaller, or zoom in and draw again.' +
               (areaFilter ? ' The results still show the previous area.' : ''), 'err');
    return;
  }}
  areaStatus('Loading ' + count + ' tile' + (count === 1 ? '' : 's') + '…');
  areaPM = areaPM || new pmtiles.PMTiles(location.origin + '/data/scenes.pmtiles');
  const found = new Map();
  let dense = 0, failed = 0;
  const work = async () => {{
    while (jobs.length) {{
      const [x, y] = jobs.shift();
      try {{
        const key = x + '/' + y;
        const t = areaTiles.has(key) ? areaTiles.get(key) : await areaPM.getZxy(AREA_Z, x, y);
        areaTiles.set(key, t);
        if (!t) continue;
        if (t.data.byteLength > AREA_DENSE_BYTES) dense++;
        const layer = new MVT.VectorTile(new MVT.PbfReader(new Uint8Array(t.data))).layers.scenes;
        if (!layer) continue;
        for (let i = 0; i < layer.length; i++) {{
          const ft = layer.feature(i), p = ft.properties;
          if (p.scanned !== false) continue;          // scanned scenes are already on the map
          const g = ft.toGeoJSON(x, y, AREA_Z).geometry;
          const rec = found.get(p.entityId);
          if (rec) rec.parts.push(g); else found.set(p.entityId, {{props: Object.assign({{}}, p), parts: [g]}});
        }}
      }} catch (err) {{ failed++; }}
    }}
  }};
  await Promise.all(Array.from({{length: 6}}, work));

  if (seq !== areaSeq) return;
  // Start again from the tiles of this area: footprints kept from the last one may
  // be cut off at its tile edges.
  GEOJSON.features = GEOJSON.features.filter(f => !f.properties._area);
  entityIdx = null;
  // A footprint that crosses a tile edge comes back in pieces; join them again.
  const have = entityIndex(), feats = [], bySat = {{}};
  for (const [id, rec] of found) {{
    if (have.has(id)) continue;
    const polys = [];
    for (const g of rec.parts) {{
      if (g.type === 'Polygon') polys.push(g.coordinates);
      else if (g.type === 'MultiPolygon') for (const c of g.coordinates) polys.push(c);
    }}
    if (!polys.length) continue;
    const geom = polys.length === 1 ? {{type: 'Polygon', coordinates: polys[0]}}
                                    : {{type: 'MultiPolygon', coordinates: polys}};
    if (pt) {{ if (!geomHas(geom, pt[0], pt[1])) continue; }}
    else if (!geomHitsRect(geom, w, s, e, n)) continue;
    rec.props._area = true;
    feats.push({{type: 'Feature', geometry: geom, properties: rec.props}});
    bySat[rec.props.satellite] = (bySat[rec.props.satellite] || 0) + 1;
  }}
  hydrate(feats);
  for (const f of feats) GEOJSON.features.push(f);
  // From here on the map shows only this area (scanned ones optional) until cleared.
  areaFilter = {{w, s, e, n, pt, scanned: document.getElementById('area-scanned').checked}};
  buildLayers();
  if (typeof updateSidebar === 'function') updateSidebar(true);
  document.getElementById('area-clear').style.display = '';

  const parts = Object.entries(bySat).sort((a, b) => b[1] - a[1]).map(([k, v]) => v.toLocaleString() + ' ' + k);
  let msg = areaSummary();
  if (feats.length) msg += ' Loaded ' + feats.length.toLocaleString() + ' more unscanned: ' + parts.join(', ') + '.';
  const off = Object.keys(bySat).filter(k => satActive[k] === false);
  if (off.length) msg += ' ' + off.join(', ') + ' is switched off in the Satellite filter.';
  if (dense) msg += ' Dense area: some footprints may be missing from the busiest tiles.';
  if (failed) msg += ' ' + failed + ' tile(s) failed to load.';
  if (areaShape) msg += ' Drag the handles to adjust the box.';
  areaStatus(msg, feats.length && !failed ? 'ok' : (failed ? 'err' : ''));
}}
function areaOutline(layer) {{
  if (areaLayer) map.removeLayer(areaLayer);
  areaLayer = layer.addTo(map);
}}
const AREA_STYLE = {{color: '#42a5f5', weight: 1.5, fill: false, dashArray: '6 4', interactive: false}};
function areaHideHandles() {{
  if (areaHandles) {{ map.removeLayer(areaHandles); areaHandles = null; }}
}}
function areaForgetShape() {{ areaShape = null; areaHideHandles(); }}
function areaSetBox(pts) {{
  areaShape = {{pts}};
  areaRender();
  areaApply();
}}
// Search whatever the box covers now.
function areaApply() {{
  const b = L.latLngBounds(areaShape.pts);
  areaLoad(b.getWest(), b.getSouth(), b.getEast(), b.getNorth(), null);
}}
function areaHandle(latlng, kind, size, title) {{
  return L.marker(latlng, {{draggable: true, title, keyboard: false, zIndexOffset: 1000,
    icon: L.divIcon({{className: 'area-h ' + kind, iconSize: [size, size]}})}}).addTo(areaHandles);
}}
// The box, with a handle on each corner to resize it and one in the middle to move it.
function areaRender() {{
  areaHideHandles();
  if (!areaShape) return;
  const bounds = () => L.latLngBounds(areaShape.pts);
  const corner4 = () => {{ const b = bounds(); return [b.getNorthWest(), b.getNorthEast(), b.getSouthEast(), b.getSouthWest()]; }};
  const outline = L.rectangle(bounds(), AREA_STYLE);
  areaOutline(outline);
  areaHandles = L.layerGroup().addTo(map);
  // Rebuild after the drag has finished with the marker it is replacing.
  const done = () => setTimeout(() => {{ areaRender(); areaApply(); }}, 0);
  const move = areaHandle(bounds().getCenter(), 'move', 18, 'Drag to move the box');
  const corners = corner4().map((p, i) => {{
    const h = areaHandle(p, 'corner', 14, 'Drag to resize');
    let fixed = null;
    h.on('dragstart', () => {{ fixed = corner4()[(i + 2) % 4]; }});
    h.on('drag', () => {{
      const d = h.getLatLng();
      areaShape.pts = [fixed, d];
      corners[i ^ 1].setLatLng([d.lat, fixed.lng]);
      corners[3 - i].setLatLng([fixed.lat, d.lng]);
      outline.setBounds(bounds());
      move.setLatLng(bounds().getCenter());
    }});
    h.on('dragend', done);
    return h;
  }});
  let from = null, orig = null;
  move.on('dragstart', () => {{
    from = map.project(move.getLatLng());
    orig = areaShape.pts.map(p => map.project(p));
  }});
  move.on('drag', () => {{
    const d = map.project(move.getLatLng()).subtract(from);
    areaShape.pts = orig.map(p => map.unproject(p.add(d)));
    outline.setBounds(bounds());
    corner4().forEach((c, i) => corners[i].setLatLng(c));
  }});
  move.on('dragend', done);
}}
function setAreaMode(m) {{
  areaMode = m;
  document.getElementById('area-box').classList.toggle('on', m === 'box');
  document.getElementById('area-point').classList.toggle('on', m === 'point');
  map.getContainer().style.cursor = m ? 'crosshair' : '';
}}
let areaCancel = null;
function areaStop() {{
  if (areaCancel) {{ areaCancel(); areaCancel = null; }}
  setAreaMode(null);
  if (areaShape && !areaHandles) areaRender();   // a redraw was abandoned
}}
document.getElementById('area-view').addEventListener('click', () => {{
  areaStop();
  const b = map.getBounds();
  const inner = b.pad(-0.02);
  areaSetBox([inner.getSouthWest(), inner.getNorthEast()]);
}});
function areaPointAt(latlng) {{
  const {{lat, lng}} = latlng;
  areaForgetShape();
  areaOutline(L.circleMarker(latlng, {{radius: 7, color: '#42a5f5', weight: 2, fillOpacity: .25, interactive: false}}));
  areaLoad(lng - 0.02, lat - 0.02, lng + 0.02, lat + 0.02, [lng, lat]);
}}
document.getElementById('area-point').addEventListener('click', () => {{
  const was = areaMode === 'point';
  areaStop();
  if (was) {{ areaStatus(''); return; }}
  setAreaMode('point');
  areaStatus('Click the map: scenes covering that spot are loaded.');
  const onClick = e => {{
    areaCancel = null; setAreaMode(null);
    areaPointAt(e.latlng);
  }};
  map.once('click', onClick);
  areaCancel = () => map.off('click', onClick);
}});
document.getElementById('area-box').addEventListener('click', () => {{
  const was = areaMode === 'box';
  areaStop();
  if (was) {{ areaStatus(''); return; }}
  setAreaMode('box');
  areaHideHandles();
  areaStatus('Drag on the map to draw a box.');
  const c = map.getContainer();
  let start = null, rect = null;
  map.dragging.disable();
  c.style.touchAction = 'none';
  const finish = () => {{
    c.removeEventListener('pointerdown', down);
    document.removeEventListener('pointermove', move);
    document.removeEventListener('pointerup', up);
    map.dragging.enable();
    c.style.touchAction = '';
    areaCancel = null;
  }};
  const down = ev => {{
    if (ev.button) return;
    if (ev.target.closest('.leaflet-control, .leaflet-popup, #ov-panel, #area-panel')) return;
    start = map.mouseEventToLatLng(ev);
    rect = L.rectangle([start, start], AREA_STYLE).addTo(map);
    document.addEventListener('pointermove', move);
    document.addEventListener('pointerup', up);
    ev.preventDefault();
  }};
  const move = ev => rect.setBounds(L.latLngBounds(start, map.mouseEventToLatLng(ev)));
  const up = ev => {{
    const b = L.latLngBounds(start, map.mouseEventToLatLng(ev));
    const tiny = map.latLngToContainerPoint(b.getNorthWest()).distanceTo(map.latLngToContainerPoint(b.getSouthEast())) < 12;
    finish(); setAreaMode(null);
    map.removeLayer(rect);
    if (tiny) {{ if (areaShape) areaRender(); areaStatus('Box too small; try again.', 'err'); return; }}
    areaSetBox([b.getSouthWest(), b.getNorthEast()]);
  }};
  c.addEventListener('pointerdown', down);
  areaCancel = () => {{ finish(); if (rect) map.removeLayer(rect); }};
}});
document.addEventListener('keydown', e => {{ if (e.key === 'Escape' && areaMode) {{ areaStop(); areaStatus(''); }} }});
document.getElementById('area-clear').addEventListener('click', () => {{
  areaStop();
  areaForgetShape();
  areaSeq++;
  areaFilter = null;
  GEOJSON.features = GEOJSON.features.filter(f => !f.properties._area);
  if (areaLayer) {{ map.removeLayer(areaLayer); areaLayer = null; }}
  buildLayers();
  if (typeof updateSidebar === 'function') updateSidebar(true);
  document.getElementById('area-clear').style.display = 'none';
  areaStatus('Area search cleared; showing everything again.');
}});
document.getElementById('area-scanned').addEventListener('change', e => {{
  if (!areaFilter) return;
  areaFilter.scanned = e.target.checked;
  buildLayers();
  if (typeof updateSidebar === 'function') updateSidebar(true);
  areaStatus(areaSummary(), 'ok');
}});

// The search has its own toolbar button and panel, so it can be found without
// knowing it lives under Overlays. The button lights up while an area search is limiting the map.
function syncAreaBtn() {{
  const open = document.getElementById('area-panel').classList.contains('open');
  document.getElementById('area-open').classList.toggle('on', open || !!areaFilter);
}}
document.getElementById('area-open').addEventListener('click', () => {{
  const panel = document.getElementById('area-panel');
  panel.classList.toggle('open');
  if (panel.classList.contains('open')) {{
    document.getElementById('ov-panel').classList.remove('open');
    document.getElementById('ov-toggle').classList.remove('open');
    document.body.classList.remove('m-filters-open');   // on a phone the filter sheet would cover it
  }} else {{
    areaStop();
  }}
  syncAreaBtn();
}});
// Run after an area is loaded or cleared (their handlers are defined above).
new MutationObserver(syncAreaBtn).observe(document.getElementById('area-clear'), {{attributes: true, attributeFilter: ['style']}});

// ── Only footprints covering the selected overlay points ─────────────────────
function ovCoverActive() {{ return Object.keys(ovPoints).length > 0; }}
function rebuildOvGrid() {{
  ovCoverMemo = new Map();
  ovGrid = new Map();
  for (const pts of Object.values(ovPoints)) {{
    for (const p of pts) {{
      const k = Math.floor(p.lon) + ',' + Math.floor(p.lat);
      let cell = ovGrid.get(k);
      if (!cell) {{ cell = []; ovGrid.set(k, cell); }}
      cell.push(p);
    }}
  }}
}}
function ringHas(ring, x, y) {{
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {{
    const xi = ring[i][0], yi = ring[i][1], xj = ring[j][0], yj = ring[j][1];
    if (((yi > y) !== (yj > y)) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
  }}
  return inside;
}}
function polyHas(rings, x, y) {{
  if (!ringHas(rings[0], x, y)) return false;
  for (let i = 1; i < rings.length; i++) if (ringHas(rings[i], x, y)) return false;
  return true;
}}
function geomHas(g, x, y) {{
  if (g.type === 'Polygon') return polyHas(g.coordinates, x, y);
  if (g.type === 'MultiPolygon') return g.coordinates.some(r => polyHas(r, x, y));
  return false;
}}
function coversOverlay(f) {{
  const id = f.properties.entityId;
  let v = ovCoverMemo.get(id);
  if (v !== undefined) return v;
  v = false;
  const bb = featBBox(f), g = f.geometry;
  // Footprints without an area (point-only records) can't be said to cover anything;
  // ones spanning the antimeridian have a bounding box too wide to scan cell by cell.
  if (bb && g && g.type !== 'Point' && bb[2] - bb[0] < 180) {{
    scan:
    for (let x = Math.floor(bb[0]); x <= Math.floor(bb[2]); x++) {{
      for (let y = Math.floor(bb[1]); y <= Math.floor(bb[3]); y++) {{
        const pts = ovGrid.get(x + ',' + y);
        if (!pts) continue;
        for (const p of pts) {{
          if (p.lon >= bb[0] && p.lon <= bb[2] && p.lat >= bb[1] && p.lat <= bb[3] &&
              geomHas(g, p.lon, p.lat)) {{ v = true; break scan; }}
        }}
      }}
    }}
  }}
  ovCoverMemo.set(id, v);
  return v;
}}
function updateOvCover() {{
  rebuildOvGrid();
  const btn = document.getElementById('ov-cover');
  if (btn) btn.style.display = ovCoverActive() ? '' : 'none';
  if (ovCoverOnly) {{ buildLayers(); showOvCoverCount(); }}
}}
function showOvCoverCount() {{
  const n = document.getElementById('ov-cover-n');
  if (n) n.textContent = ovCoverOnly ? visibleFeats.length.toLocaleString() : '';
}}
document.getElementById('ov-cover').addEventListener('click', () => {{
  ovCoverOnly = !ovCoverOnly;
  document.getElementById('ov-cover').classList.toggle('on', ovCoverOnly);
  buildLayers();
  showOvCoverCount();
}});

async function toggleOverlay(key) {{
  const btn = document.querySelector(`.ov-btn[data-ov="${{key}}"]`);

  // Toggle off if already showing
  if (ovLayers[key]) {{
    map.removeLayer(ovLayers[key]);
    delete ovLayers[key];
    delete ovPoints[key];
    btn?.classList.remove('on');
    updateOvToggle();
    updateOvCover();
    return;
  }}

  if (btn) {{ btn.disabled = true; btn.style.opacity = '0.5'; }}

  try {{
    const data = await loadOverlayData();
    const points = mergeSites(curatedFor(key), data && data[key]);

    const layer = L.layerGroup(points.map(p => ovMarker(p.lat, p.lon, p.n, key)));
    layer.addTo(map);
    ovLayers[key] = layer;
    ovPoints[key] = points;
    btn?.classList.add('on');
    updateOvToggle();
    updateOvCover();

  }} catch(e) {{
    console.error('Overlay error:', e);
  }}

  if (btn) {{
    btn.disabled = false;
    btn.style.opacity = '';
  }}
  refreshOvBadges();
}}

// Show how many sites each layer holds before it's switched on — an empty
// badge just reads as a broken button.
function refreshOvBadges() {{
  for (const key of OV_CATS) {{
    const badge = document.getElementById(`badge-${{key}}`);
    if (!badge) continue;
    if (ovLayers[key]) {{
      badge.textContent = ovLayers[key].getLayers().length.toLocaleString();
      continue;
    }}
    badge.textContent = overlayCache
      ? mergeSites(curatedFor(key), overlayCache[key]).length.toLocaleString()
      : '·';
  }}
}}

function updateOvToggle() {{
  const tog = document.getElementById('ov-toggle');
  if (tog) tog.classList.toggle('has-active', Object.keys(ovLayers).length > 0);
}}

// ── Published toggle ──────────────────────────────────────────────────────────
document.getElementById('published-toggle').addEventListener('click', () => {{
  hidePublished = !hidePublished;
  const btn = document.getElementById('published-toggle');
  btn.classList.toggle('on', hidePublished);
  btn.childNodes[2].textContent = hidePublished ? 'Show published' : 'Hide published';
  buildLayers();
}});

// ── Unscanned toggle ──────────────────────────────────────────────────────────
document.getElementById('unscanned-toggle').addEventListener('click', () => {{
  showUnscanned = !showUnscanned;
  const btn = document.getElementById('unscanned-toggle');
  btn.classList.toggle('on', showUnscanned);
  btn.childNodes[2].textContent = showUnscanned ? 'Hide unscanned' : 'Show unscanned';
  buildLayers();
}});

document.getElementById('ov-toggle').addEventListener('click', () => {{
  const panel = document.getElementById('ov-panel');
  const tog   = document.getElementById('ov-toggle');
  panel.classList.toggle('open');
  tog.classList.toggle('open');
  // Opening the panel is a good signal the overlays are about to be used —
  // fetch the site list now so the counts are there and the first toggle is
  // instant.
  if (panel.classList.contains('open')) {{
    refreshOvBadges();
    loadOverlayData().then(refreshOvBadges);
  }}
}});
document.querySelectorAll('.ov-btn[data-ov]').forEach(btn =>
  btn.addEventListener('click', () => toggleOverlay(btn.dataset.ov))
);

// ── M2M Download ──────────────────────────────────────────────────────────────
const M2M = '/m2m/';   // same-origin proxy: USGS sends no CORS headers
async function m2mPost(endpoint, body, apiKey) {{
  const headers = {{'Content-Type':'application/json'}};
  if (apiKey) headers['X-Auth-Token'] = apiKey;
  const resp = await fetch(M2M + endpoint, {{method:'POST', headers, body:JSON.stringify(body)}});
  if (!resp.ok) throw new Error(`HTTP ${{resp.status}} on ${{endpoint}}`);
  const data = await resp.json();
  if (data.errorCode) throw new Error(data.errorMessage || data.errorCode);
  return data.data;
}}
let dlEid = null, dlDs = null;
function openDownloadModal(entityId, dataset) {{
  dlEid = entityId; dlDs = dataset;
  document.getElementById('dl-scene-id').textContent = entityId;
  document.getElementById('dl-status').textContent = '';
  document.getElementById('dl-status').className = '';
  document.getElementById('dl-go').disabled = false;
  const saved = JSON.parse(localStorage.getItem('m2m_creds') || 'null');
  if (saved) {{
    document.getElementById('dl-user').value  = saved.user  || '';
    document.getElementById('dl-token').value = saved.token || '';
    document.getElementById('dl-remember').checked = true;
  }}
  document.getElementById('dl-modal').classList.add('open');
}}
document.getElementById('dl-cancel').addEventListener('click', () =>
  document.getElementById('dl-modal').classList.remove('open'));
document.getElementById('dl-modal').addEventListener('click', e => {{
  if (e.target === document.getElementById('dl-modal'))
    document.getElementById('dl-modal').classList.remove('open');
}});
document.getElementById('dl-go').addEventListener('click', async () => {{
  const username = document.getElementById('dl-user').value.trim();
  const token    = document.getElementById('dl-token').value.trim();
  if (!username || !token) {{ setDlStatus('Enter username and token.','err'); return; }}
  if (document.getElementById('dl-remember').checked)
    localStorage.setItem('m2m_creds', JSON.stringify({{user:username, token}}));
  else localStorage.removeItem('m2m_creds');
  const btn = document.getElementById('dl-go');
  btn.disabled = true;
  const setDlStatus = (msg, cls='') => {{
    const el = document.getElementById('dl-status');
    el.textContent = msg; el.className = cls;
  }};
  try {{
    setDlStatus('Logging in…');
    const apiKey = await m2mPost('login-token', {{username, token}});
    try {{
      setDlStatus('Fetching download options…');
      const options = await m2mPost('download-options', {{datasetName:dlDs, entityIds:[dlEid]}}, apiKey);
      const avail = (options||[]).filter(o=>o.available);
      if (!avail.length) throw new Error('No downloadable products for this scene.');
      const product = avail.find(o=>/bundle/i.test(o.productName)) || avail[0];
      setDlStatus('Requesting download URL…');
      const dlResult = await m2mPost('download-request', {{
        downloads:[{{entityId:dlEid, productId:product.id}}], label:'declass_map'
      }}, apiKey);
      let url = dlResult?.availableDownloads?.[0]?.url;
      if (!url && dlResult?.preparingDownloads?.length) {{
        setDlStatus('Staging — polling…');
        const deadline = Date.now() + 120_000;
        while (Date.now() < deadline) {{
          await new Promise(r => setTimeout(r, 5000));
          setDlStatus(`Polling… (${{Math.round((deadline-Date.now())/1000)}}s left)`);
          const ret = await m2mPost('download-retrieve', {{label:'declass_map'}}, apiKey);
          url = ret?.available?.[0]?.url;
          if (url) break;
        }}
      }}
      if (!url) throw new Error('Timed out. Try again shortly.');
      setDlStatus('Starting download…','ok');
      const a = document.createElement('a');
      a.href=url; a.download=''; a.target='_blank';
      document.body.appendChild(a); a.click(); document.body.removeChild(a);
      setDlStatus(`✓ Download started — ${{product.productName}}`,'ok');
    }} finally {{
      try {{ await m2mPost('logout', {{}}, apiKey); }} catch(e) {{}}
    }}
  }} catch(err) {{
    document.getElementById('dl-status').textContent = `Error: ${{err.message}}`;
    document.getElementById('dl-status').className = 'err';
    btn.disabled = false;
  }}
}});

// ── USGS status check ─────────────────────────────────────────────────────────
async function checkUsgsStatus() {{
  const el = document.getElementById('usgs-status');
  const label = document.getElementById('status-label');
  el.className = 'checking'; label.textContent = 'USGS …';
  try {{
    const ctrl = new AbortController();
    const tid  = setTimeout(() => ctrl.abort(), 8000);
    await fetch('https://m2m.cr.usgs.gov/api/api/json/stable/', {{
      method:'GET', signal:ctrl.signal, mode:'no-cors', cache:'no-store'
    }});
    clearTimeout(tid);
    el.className = 'up'; label.textContent = 'USGS Online';
    el.title = `USGS online as of ${{new Date().toLocaleTimeString()}}`;
  }} catch(err) {{
    el.className = 'down';
    label.textContent = err.name === 'AbortError' ? 'USGS Timeout' : 'USGS Down';
    el.title = `USGS unreachable at ${{new Date().toLocaleTimeString()}}`;
  }}
}}
checkUsgsStatus();
setInterval(checkUsgsStatus, 60_000);

// ── Phone layout ──────────────────────────────────────────────────────────────
// CSS does most of it; this moves the view controls to a bottom bar, drives the
// Filters panel and the results sheet, and keeps a tapped footprint in sight.
const phoneMQ = window.matchMedia('(max-width:700px)');
function panForSheet(pt) {{
  if (!phoneMQ.matches) return;
  const h = map.getSize().y;
  // The sheet covers the bottom ~46%; bring a point under it up into the top part.
  if (pt.y > h * 0.5) map.panBy([0, pt.y - h * 0.25], {{animate: true}});
}}
(function () {{
  const vg = document.getElementById('view-group'), filters = document.getElementById('filters');
  const header = document.getElementById('header'), bar = document.createElement('div');
  bar.id = 'm-bar';
  document.body.appendChild(bar);
  const layout = () => {{
    (phoneMQ.matches ? bar : filters).appendChild(vg);
    document.documentElement.style.setProperty('--m-head', header.offsetHeight + 'px');
    setTimeout(() => map.invalidateSize(), 50);
  }};
  phoneMQ.addEventListener('change', layout);
  window.addEventListener('resize', () =>
    document.documentElement.style.setProperty('--m-head', header.offsetHeight + 'px'));
  layout();
  document.getElementById('m-filters').addEventListener('click', () => {{
    document.documentElement.style.setProperty('--m-head', header.offsetHeight + 'px');
    document.body.classList.toggle('m-filters-open');
  }});
  map.on('click', () => document.body.classList.remove('m-filters-open'));
  // Drag the handle to resize the sheet: up to expand, down to shrink or dismiss.
  // A plain tap on it toggles between the two sizes.
  const sheet = document.getElementById('sidebar'), grip = document.getElementById('sb-grip');
  let drag = null;
  grip.addEventListener('pointerdown', e => {{
    drag = {{y: e.clientY, h: sheet.getBoundingClientRect().height, moved: false,
            stage: document.getElementById('stage').getBoundingClientRect().height}};
    sheet.classList.add('dragging');
    grip.setPointerCapture(e.pointerId);
  }});
  grip.addEventListener('pointermove', e => {{
    if (!drag) return;
    const dy = drag.y - e.clientY;
    if (Math.abs(dy) > 6) drag.moved = true;
    if (drag.moved) sheet.style.height = Math.max(60, Math.min(drag.stage * 0.92, drag.h + dy)) + 'px';
  }});
  const endDrag = e => {{
    if (!drag) return;
    const d = drag; drag = null;
    sheet.classList.remove('dragging');
    const frac = sheet.getBoundingClientRect().height / d.stage;
    sheet.style.height = '';
    if (!d.moved) {{ sheet.classList.toggle('tall'); return; }}
    if (frac < 0.22) {{ sheet.classList.remove('tall'); setSidebar(false); }}
    else sheet.classList.toggle('tall', frac > 0.66);
  }};
  grip.addEventListener('pointerup', endDrag);
  grip.addEventListener('pointercancel', endDrag);
}})();

// ── Shareable view in the URL ─────────────────────────────────────────────────
// Keeps position in the address bar so a view can be linked. replaceState, not
// pushState — panning shouldn't fill up the back button. Other params
// (from/to/mmdd) are preserved.
let urlT;
function syncUrl() {{
  clearTimeout(urlT);
  urlT = setTimeout(() => {{
    const p = new URLSearchParams(window.location.search);
    ['lat', 'lon', 'z', 'alt', 'globe'].forEach(k => p.delete(k));
    if (globeMode) {{
      p.set('globe', '1');
      const pov = globeInstance && globeInstance.pointOfView();
      if (pov) {{
        p.set('lat', pov.lat.toFixed(4));
        p.set('lon', pov.lng.toFixed(4));
        p.set('alt', pov.altitude.toFixed(3));
      }}
    }} else {{
      const c = map.getCenter();
      p.set('lat', c.lat.toFixed(4));
      p.set('lon', (((c.lng + 180) % 360 + 360) % 360 - 180).toFixed(4));  // unwrap
      p.set('z', String(map.getZoom()));
    }}
    const qs = p.toString();
    history.replaceState(null, '', qs ? '?' + qs : window.location.pathname);
  }}, 400);
}}
map.on('moveend', syncUrl);

// Defined here but called at the very end of the script: restoring a globe view
// clicks #globe-btn, whose listener is registered further down.
function restoreView() {{
  const p = new URLSearchParams(window.location.search);
  const lat = parseFloat(p.get('lat')), lon = parseFloat(p.get('lon'));
  const hasPos = isFinite(lat) && isFinite(lon);
  if (p.get('globe') === '1') {{
    const alt = parseFloat(p.get('alt'));
    pendingGlobePov = hasPos
      ? {{lat: lat, lng: lon, altitude: isFinite(alt) ? alt : 2.5}} : null;
    document.getElementById('globe-btn').click();
  }} else if (hasPos) {{
    const z = parseInt(p.get('z'), 10);
    map.setView([lat, lon], isFinite(z) ? z : map.getZoom());
  }}
}}

// ── URL param date filter ──────────────────────────────────────────────────────
(function() {{
  const params = new URLSearchParams(window.location.search);
  const from = params.get('from');
  const to   = params.get('to') || params.get('from');
  const mmdd = params.get('mmdd'); // MM-DD only filter e.g. ?mmdd=07-13

  if (mmdd && /^\\d{{2}}-\\d{{2}}$/.test(mmdd)) {{
    filterMMDD = mmdd;
    buildLayers();
    // Open date dropdown so user can see something is active
    const tbDate = document.getElementById('tb-date');
    const ddDate = document.getElementById('dd-date');
    if (tbDate && ddDate) {{
      tbDate.classList.add('active');
      ddDate.classList.add('open');
    }}
    return;
  }}

  if (!from) return;
  const dlo = document.getElementById('date-lo');
  const dhi = document.getElementById('date-hi');
  if (dlo && from >= dlo.min && from <= dlo.max) {{
    dlo.value = from;
    dlo.dispatchEvent(new Event('change'));
  }}
  if (dhi && to >= dhi.min && to <= dhi.max) {{
    dhi.value = to;
    dhi.dispatchEvent(new Event('change'));
  }}
  const tbDate = document.getElementById('tb-date');
  const ddDate = document.getElementById('dd-date');
  if (tbDate && ddDate) {{
    tbDate.classList.add('active');
    ddDate.classList.add('open');
  }}
}})();

// ── Globe view ────────────────────────────────────────────────────────────────
// Footprint polygons are one 3D mesh each, so they're draw-call bound: ~10fps at
// 3,000 and unusable beyond. The heatmap is a single batched layer and holds
// 60fps with the whole archive. So: heatmap while the view is crowded, real
// footprints once few enough are actually on screen.
// Measured: 500 polys ~59fps, 1000 ~28, 1500 ~18, 3000 ~10. 1500 is the point
// where dragging is still usable; past that it turns to slideshow.
const GLOBE_POLY_CAP = 1500;
let globeFeats = [];      // current selection, minus date-line crossers
let globeHeatPts = [];    // [lng, lat] per feature, rebuilt only on filter change
let globeCells = [];      // coarse {{lat,lng,n}} bins, used to build count bubbles
let globeLayerMode = '';

// Single hue ramping through lightness, rather than a rainbow: denser always
// reads as brighter. Low densities fade out so the globe isn't washed in colour.
function heatColor(t) {{
  // globe.gl calls this with no value while the layer initialises
  const raw = isFinite(t) ? Math.max(0, Math.min(1, t)) : 0;
  // Coverage is heavily skewed — a handful of cells dwarf the rest — so a
  // linear ramp leaves most of the map in the near-black end and only the
  // peaks visible. Gamma-lift so moderate density still reads.
  const s = Math.pow(raw, 0.7);
  // Alpha climbs quickly: most cells sit low in the range, so a slow ramp left
  // almost the whole field invisible.
  const stops = [[26,22,70,0.00], [78,40,120,0.62], [168,60,96,0.82],
                 [232,124,46,0.92], [252,204,124,0.97], [255,248,232,1.00]];
  const f = s * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(f)), k = f - i;
  const a = stops[i], b = stops[i + 1];
  const mix = n => Math.round(a[n] + (b[n] - a[n]) * k);
  const alpha = (a[3] + (b[3] - a[3]) * k) * heatDim;
  return 'rgba(' + mix(0) + ',' + mix(1) + ',' + mix(2) + ',' + alpha.toFixed(3) + ')';
}}

// Zoomed right out the heatmap IS the information. Zoomed in, the whole view is
// dense so it just saturates — fade it back there and let the counts carry it.
let heatDim = 1, heatDimApplied = -1;
function heatDimFor(altitude) {{
  const t = Math.max(0, Math.min(1, (altitude - 0.25) / 1.05));
  return 0.3 + 0.7 * t;
}}

// Coarse bins over the current selection; clustered per camera move to make
// the count bubbles. Binning first keeps clustering cheap on 100k+ scenes.
function buildGlobeCells() {{
  const step = 2, m = new Map();
  for (const f of globeFeats) {{
    const c = featCentroid(f);
    if (!c) continue;
    const gx = Math.floor((c[1] + 180) / step), gy = Math.floor((c[0] + 90) / step);
    const k = gx + ',' + gy;
    let e = m.get(k);
    if (!e) m.set(k, e = {{lat: (gy + 0.5) * step - 90, lng: (gx + 0.5) * step - 180, n: 0}});
    e.n++;
  }}
  globeCells = [...m.values()];
}}

// Greedy clustering by angular distance, seeded from the busiest bin. The
// threshold scales with the visible angle, so bubbles stay evenly spaced on
// screen at any zoom — the same idea as screen-space marker clustering.
function clusterCells(maxAngle, pov) {{
  // Only cluster what's on screen. Clustering the whole globe produced
  // thousands of groups when zoomed in, nearly all of them behind the horizon.
  const D = Math.PI / 180;
  // Stop short of the limb: the surface is edge-on there, so bubbles pile up in
  // a crowded rim however well they're spaced in angular terms.
  const cosView = Math.cos(Math.min(Math.PI / 2, (maxAngle / 0.24) * 0.85));
  const vla = pov.lat * D, vlo = pov.lng * D;
  const vs = Math.sin(vla), vc = Math.cos(vla);
  const pts = globeCells.filter(c => {{
    const la = c.lat * D, lo = c.lng * D;
    return vs * Math.sin(la) + vc * Math.cos(la) * Math.cos(lo - vlo) >= cosView;
  }}).sort((a, b) => b.n - a.n);
  const used = new Array(pts.length).fill(false);
  const cosT = Math.cos(maxAngle);
  const out = [];
  for (let i = 0; i < pts.length; i++) {{
    if (used[i]) continue;
    used[i] = true;
    const la1 = pts[i].lat * D, lo1 = pts[i].lng * D;
    const s1 = Math.sin(la1), c1 = Math.cos(la1);
    let sx = 0, sy = 0, sz = 0, tot = 0;
    const add = q => {{
      const la = q.lat * D, lo = q.lng * D, cl = Math.cos(la);
      sx += cl * Math.cos(lo) * q.n; sy += cl * Math.sin(lo) * q.n; sz += Math.sin(la) * q.n;
      tot += q.n;
    }};
    add(pts[i]);
    for (let j = i + 1; j < pts.length; j++) {{
      if (used[j]) continue;
      const la2 = pts[j].lat * D, lo2 = pts[j].lng * D;
      if (s1 * Math.sin(la2) + c1 * Math.cos(la2) * Math.cos(lo2 - lo1) >= cosT) {{
        used[j] = true; add(pts[j]);
      }}
    }}
    const len = Math.sqrt(sx * sx + sy * sy + sz * sz) || 1;
    out.push({{lat: Math.asin(sz / len) / D, lng: Math.atan2(sy, sx) / D, n: tot}});
  }}
  return out;
}}

function featCentroid(f) {{
  if (f._cc !== undefined) return f._cc;
  const bb = featBBox(f);
  return (f._cc = bb ? [(bb[1] + bb[3]) / 2, (bb[0] + bb[2]) / 2] : null);  // [lat, lng]
}}

// Angular radius of what's actually on screen. Two limits apply: the horizon
// (acos(1/d)) and the camera's field of view. Zoomed in the FOV dominates by a
// long way — at altitude 0.08 the horizon is 22 deg but the FOV shows ~2 deg,
// so using the horizon alone kept the view "crowded" no matter how far you zoomed.
function visibleAngle(altitude) {{
  const d = 1 + Math.max(altitude, 0.001);
  const horizon = Math.acos(Math.min(1, 1 / d));
  let fov = 50, aspect = 1.6;
  try {{
    const cam = globeInstance.camera();
    fov = cam.fov || 50;
    aspect = cam.aspect || 1.6;
  }} catch (e) {{}}
  // camera.fov is the VERTICAL angle, but the screen corners reach a good deal
  // further — using the vertical angle alone left the edges of the view empty.
  // Corner half-angle: atan(tan(fov/2) * sqrt(1 + aspect^2)).
  const halfV = (fov / 2) * Math.PI / 180;
  const corner = Math.atan(Math.tan(halfV) * Math.sqrt(1 + aspect * aspect));
  // plus a margin, since a footprint whose centre is off-screen can still have
  // most of its area on-screen
  const a = Math.min(corner * 1.2, Math.PI / 2 - 1e-6);
  const s = d * Math.sin(a);
  if (s >= 1) return horizon;                       // cone overshoots the globe
  const theta = Math.PI - a - (Math.PI - Math.asin(s));
  return Math.max(0, Math.min(theta, horizon));
}}

function globeFeatsInView(pov) {{
  const cosH = Math.cos(visibleAngle(pov.altitude));
  const la1 = pov.lat * Math.PI / 180, lo1 = pov.lng * Math.PI / 180;
  const s1 = Math.sin(la1), c1 = Math.cos(la1);
  const out = [];
  for (const f of globeFeats) {{
    const c = featCentroid(f);
    if (!c) continue;
    const la2 = c[0] * Math.PI / 180, lo2 = c[1] * Math.PI / 180;
    if (s1 * Math.sin(la2) + c1 * Math.cos(la2) * Math.cos(lo2 - lo1) >= cosH) out.push(f);
  }}
  return out;
}}

function refreshGlobeLayers() {{
  if (!globeInstance || !globeMode) return;
  const hud = document.getElementById('globe-count');
  const total = GEOJSON.features.length.toLocaleString();

  if (!globeFeats.length) {{
    if (globeLayerMode !== 'empty') {{
      globeInstance.polygonsData([]).heatmapsData([]).htmlElementsData([]);
      globeLayerMode = 'empty';
    }}
    if (hud) hud.textContent = '0 of ' + total + ' scenes';
    return;
  }}

  const pov = globeInstance.pointOfView();
  const inView = globeFeatsInView(pov);
  if (inView.length <= GLOBE_POLY_CAP) {{
    globeInstance.heatmapsData([]).htmlElementsData([]).polygonsData(inView);
    globeLayerMode = 'polygons';
    if (hud) hud.textContent = inView.length.toLocaleString() + ' of ' + total +
      ' scenes' + (inView.length < globeFeats.length
        ? ' in view · ' + globeFeats.length.toLocaleString() + ' selected' : '');
  }} else {{
    heatDim = heatDimFor(pov.altitude);
    // Re-setting the data is what makes globe.gl re-run the colour function
    const dimChanged = Math.abs(heatDim - heatDimApplied) > 0.04;
    if (globeLayerMode !== 'heatmap' || dimChanged) {{
      globeInstance.polygonsData([]).heatmapsData([]).heatmapsData([{{points: globeHeatPts}}]);
      heatDimApplied = heatDim;
      globeLayerMode = 'heatmap';
    }}
    // Count bubbles on top of the field: the heatmap shows where, these say
    // how many. Re-clustered on every camera move so spacing stays even.
    const clusters = clusterCells(visibleAngle(pov.altitude) * 0.24, pov);
    const peak = clusters.reduce((m, c) => Math.max(m, c.n), 1);
    clusters.forEach(c => {{ c.peak = peak; c.alt = pov.altitude; }});
    globeInstance.htmlElementsData(clusters);
    if (hud) hud.textContent = globeFeats.length.toLocaleString() + ' of ' + total +
      ' scenes · ' + clusters.length + ' groups — zoom in for footprints';
  }}
}}

// three-globe treats a ring's winding as choosing which side of the sphere is
// "inside", and wants exterior rings clockwise — feed it a counter-clockwise
// one and it fills the COMPLEMENT, so a 2° footprint swallows the globe.
//
// The archive is not consistently wound: ~342 of 108k rings are already
// clockwise. Blanket-reversing therefore inverted exactly those, which drew as
// giant overlapping shapes across the oceans. So normalise instead of reverse:
// exterior ring clockwise, holes counter-clockwise. Cached per feature; the
// flat map is unaffected and keeps the original geometry.
function ringIsCW(r) {{
  let s = 0;
  for (let i = 0; i < r.length - 1; i++) s += (r[i+1][0] - r[i][0]) * (r[i+1][1] + r[i][1]);
  return s > 0;
}}
function normRings(rings) {{
  return rings.map((r, i) => {{
    const wantCW = (i === 0);          // exterior CW, holes CCW
    return ringIsCW(r) === wantCW ? r : r.slice().reverse();
  }});
}}
function globeGeom(f) {{
  if (f._gg) return f._gg;
  const g = f.geometry || {{}};
  const out = g.type === 'Polygon'
    ? {{type: 'Polygon', coordinates: normRings(g.coordinates)}}
    : g.type === 'MultiPolygon'
      ? {{type: 'MultiPolygon', coordinates: g.coordinates.map(normRings)}}
      : g;
  return (f._gg = out);
}}

// A footprint crossing the antimeridian has coordinates jumping +179 -> -179,
// which draws as a band right around the globe. They can't be rendered without
// splitting them, so leave them off the globe (~0.3% of scenes).
function globeSafe(f) {{
  if (f._gsafe !== undefined) return f._gsafe;
  const bb = featBBox(f);
  return (f._gsafe = !!bb && (bb[2] - bb[0]) <= 180);
}}

// Called whenever the selection changes; camera moves go straight to
// refreshGlobeLayers() since the underlying set hasn't changed.
function updateGlobe() {{
  if (!globeInstance || !globeMode) return;
  const overlay = document.getElementById('globe-too-many');
  if (overlay) overlay.style.display = 'none';   // no longer a capped view
  globeFeats = visibleFeats.filter(globeSafe);
  globeHeatPts = globeFeats.map(f => {{ const c = featCentroid(f); return [c[1], c[0]]; }});
  buildGlobeCells();
  globeLayerMode = '';                            // force the layer to rebuild
  refreshGlobeLayers();
}}

function _startGlobe() {{
  const el = document.getElementById('globe-container');
  if (!globeInstance) {{
    globeInstance = Globe()
      .backgroundImageUrl('https://unpkg.com/three-globe/example/img/night-sky.png')
      .atmosphereColor('rgba(100,150,255,0.25)')
      .atmosphereAltitude(0.1)
      .polygonGeoJsonGeometry(globeGeom)
      // Unscanned film gets the same dashed-orange treatment as the flat map
      .polygonCapColor(f => f.properties.scanned === false
        ? 'rgba(255,167,38,0.18)'
        : (DS_COLORS[f.properties.dataset] || '#fff') + '55')
      .polygonSideColor(() => 'rgba(0,0,0,0)')
      .polygonStrokeColor(f => f.properties.scanned === false
        ? '#ffa726' : (DS_COLORS[f.properties.dataset] || '#fff'))
      // Flush to the surface. Any real altitude makes footprints parallax
      // against the ground as you orbit, so they look mis-placed; this is just
      // enough to stay off the sphere without being visibly raised.
      .polygonAltitude(0.0004)
      // heatmapPoints defaults to identity, so the points array has to be
      // pulled out explicitly — without this globe.gl throws internally and
      // renders nothing while still reporting a heatmap layer.
      .heatmapPoints(d => d.points)
      .heatmapPointLat(d => d[1])
      .heatmapPointLng(d => d[0])
      .heatmapPointWeight(1)
      // Bandwidth is in degrees and doubles as the smoothing radius — the
      // layer has no resolution setting, so a wider kernel is what removes the
      // blocky look. Below ~2 the density never rises enough to be visible at all.
      .heatmapBandwidth(3.4)
      // Accessor, not the ramp itself: globe.gl calls it with the heatmap datum
      // and expects a colour *function* back (same shape as heatmapPoints).
      .heatmapColorFn(() => heatColor)
      .heatmapColorSaturation(1.2)   // pushes more of the field up into the ramp
      // Painted flat on the globe — equal base and top means no 3D relief
      .heatmapBaseAltitude(0.0008)
      .heatmapTopAltitude(0.0008)
      .heatmapsTransitionDuration(0)
      .htmlLat(d => d.lat)
      .htmlLng(d => d.lng)
      .htmlAltitude(0.02)
      .htmlTransitionDuration(0)
      .htmlElementVisibilityModifier((el, isVisible) => {{
        el.style.opacity = isVisible ? 1 : 0;              // hide the far side
        el.style.pointerEvents = isVisible ? 'auto' : 'none';
      }})
      .htmlElement(d => {{
        const el = document.createElement('div');
        el.className = 'globe-bub';
        el.textContent = d.n >= 1000 ? (d.n / 1000).toFixed(1) + 'k' : d.n;
        const size = Math.round(24 + Math.pow(d.n / d.peak, 0.42) * 34);
        el.style.width = el.style.height = size + 'px';
        el.style.fontSize = Math.max(9, Math.min(13, size * 0.32)) + 'px';
        el.title = d.n.toLocaleString() + ' scenes — click to zoom in';
        el.addEventListener('click', () => {{
          globeInstance.pointOfView(
            {{lat: d.lat, lng: d.lng, altitude: Math.max(0.05, d.alt * 0.42)}}, 800);
        }});
        return el;
      }})
      .polygonLabel(f => {{
        const p = f.properties;
        const date = p.acquisitionDate ? p.acquisitionDate.slice(0,10) : '—';
        return `<div style="background:#111c;padding:6px 10px;border-radius:6px;font-size:12px;color:#eee;line-height:1.5">
          <b>${{p.satellite}}</b> &middot; ${{p.entityId}}<br>📅 ${{date}}
        </div>`;
      }})
      (el);
    applyGlobeBasemap();
    // Swap between heatmap and footprints as the camera moves. Debounced so a
    // drag doesn't rebuild the layer on every frame.
    let zt;
    globeInstance.onZoom(() => {{
      clearTimeout(zt);
      zt = setTimeout(() => {{ refreshGlobeLayers(); syncUrl(); }}, 180);
    }});
    if (pendingGlobePov) {{
      globeInstance.pointOfView(pendingGlobePov, 0);
      pendingGlobePov = null;
    }}
    globeInstance.width(el.clientWidth).height(el.clientHeight);
    new ResizeObserver(() => {{
      globeInstance.width(el.clientWidth).height(el.clientHeight);
    }}).observe(el);
  }}
  updateGlobe();
}}

document.getElementById('globe-btn').addEventListener('click', () => {{
  globeMode = !globeMode;
  const mapEl = document.getElementById('map');
  const btn   = document.getElementById('globe-btn');
  mapEl.style.display = globeMode ? 'none' : '';
  document.getElementById('globe-wrap').classList.toggle('on', globeMode);
  btn.classList.toggle('on', globeMode);
  btn.title = globeMode ? 'Switch to flat map' : 'Switch to globe view';

  syncUrl();
  if (!globeMode) {{
    // Leaflet mis-measures while hidden — re-measure now the map is back
    setTimeout(() => map.invalidateSize(), 0);
    return;
  }}

  if (typeof Globe === 'undefined') {{
    btn.textContent = '🌐 Loading…';
    const s = document.createElement('script');
    s.src = 'https://unpkg.com/globe.gl';
    s.onload = () => {{ btn.textContent = '🌐 Globe'; _startGlobe(); }};
    s.onerror = () => {{
      btn.textContent = '🌐 Globe';
      const o = document.getElementById('globe-too-many');
      if (o) {{
        o.style.display = 'flex';
        o.innerHTML = '<strong>Globe unavailable</strong>' +
          '<p>Could not load the globe library. Check your connection and try again.</p>';
      }}
    }};
    document.head.appendChild(s);
  }} else {{
    _startGlobe();
  }}
}});

// Last: every listener it may need is now registered
restoreView();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

SFS_FOOTPRINTS_URL = "https://raw.githubusercontent.com/harryspacefromspace/sfs-map-data/main/declassified_footprints.geojson"

def fetch_published_ids():
    """Fetch entity IDs already published on SpaceFromSpace."""
    try:
        resp = requests.get(SFS_FOOTPRINTS_URL, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        ids = set()
        for feat in data.get("features", []):
            p = feat.get("properties", {})
            eid = p.get("entity_id") or p.get("entityId") or p.get("imageId") or ""
            # A mosaic is one feature covering several frames, listed in entity_ids
            for one in [eid] + (p.get("entity_ids") or []):
                if one:
                    # Normalise: uppercase, strip hyphens for fuzzy matching
                    ids.add(one.upper().replace("-", ""))
        print(f"  Loaded {len(ids):,} published scene IDs from SpaceFromSpace")
        return ids
    except Exception as e:
        print(f"  WARNING: could not fetch SFS published IDs — {e}")
        return set()


def stamp_availability(features, db_path="scenes.db"):
    """Join scenes.db to stamp each feature with the date it became downloadable.

    - firstSeenAvailable: when the monitor first detected the scene as available
    - publishDate: USGS's own publishDate (filled only if not already set)
    Matches on entityId. Scenes not in the DB (e.g. unscanned film) are left blank.
    """
    if not os.path.exists(db_path):
        print(f"  WARNING: {db_path} not found — skipping availability dates")
        return
    try:
        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT entity_id, publish_date, first_seen_available FROM scenes"
        ).fetchall()
        conn.close()
    except Exception as e:
        print(f"  WARNING: could not read {db_path} — {e}")
        return

    by_id = {r[0]: (r[1], r[2]) for r in rows}
    n = 0
    for f in features:
        rec = by_id.get(f["properties"].get("entityId", ""))
        if not rec:
            continue
        pub, fsa = rec
        if fsa:
            f["properties"]["firstSeenAvailable"] = str(fsa)[:10]
        if pub and not f["properties"].get("publishDate"):
            f["properties"]["publishDate"] = str(pub)[:10]
        n += 1
    print(f"  Stamped availability dates on {n:,} of {len(features):,} features from {db_path}")


def load_previous_features(path="available_scenes.geojson"):
    """Load features from the last successful run, grouped by dataset."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            prev = json.load(f)
        by_dataset = {}
        for feat in prev.get("features", []):
            ds = feat.get("properties", {}).get("dataset")
            if ds:
                by_dataset.setdefault(ds, []).append(feat)
        print(f"  Loaded {sum(len(v) for v in by_dataset.values()):,} features from previous run as fallback")
        return by_dataset
    except Exception as e:
        print(f"  WARNING: could not load previous geojson — {e}")
        return {}


# The unscanned CORONA KH-1..KH-4 frames come to roughly 105,000. The Leaflet page
# downloads its whole scene file before it can draw anything and gives out
# somewhere between 108k and 214k features, so those frames go only to the
# consumers that can cope: the tile map, the frame browser and the facets.
LEAFLET_SKIP_UNSCANNED = {"KH-1", "KH-2", "KH-3", "KH-4"}


# HEXAGON's unscanned frames are in the Leaflet file only while they stay a
# modest number; past this they are tile-map only, like KH-1..KH-4.
LEAFLET_HEXAGON_UNSCANNED_MAX = 10_000


def leaflet_features(features):
    """The subset of features the Leaflet page loads (see above)."""
    skip = set(LEAFLET_SKIP_UNSCANNED)
    hex_unscanned = sum(1 for f in features
                        if f["properties"].get("scanned") is False
                        and f["properties"].get("satellite") == "KH-9 (HEXAGON)")
    if hex_unscanned > LEAFLET_HEXAGON_UNSCANNED_MAX:
        skip.add("KH-9 (HEXAGON)")
    return [f for f in features
            if not (f["properties"].get("scanned") is False
                    and f["properties"].get("satellite") in skip)]


def main():
    username = os.environ.get("M2M_USERNAME")
    token    = os.environ.get("M2M_TOKEN")
    if not username or not token:
        raise RuntimeError("M2M_USERNAME and M2M_TOKEN must be set")

    # Load published scene IDs from SpaceFromSpace
    print("Fetching published scene IDs from SpaceFromSpace...")
    published_ids = fetch_published_ids()

    # Load previous run's features before we start, so we can fall back per-dataset
    print("Loading previous run as fallback...")
    prev_by_dataset = load_previous_features()

    print("Logging in to USGS M2M API...")
    api_key = login(username, token)

    # Hard cap on all M2M fetching so a slow/flaky USGS can't hang the build
    # until CI kills it. Once passed, remaining searches raise and fall back to
    # the previous run's data — the map still gets built. Overridable via env
    # for manual runs; default leaves headroom under the 60-min CI step.
    fetch_budget = int(os.environ.get("FETCH_BUDGET_SECONDS", "2400"))
    deadline = time.time() + fetch_budget
    print(f"  Fetch budget: {fetch_budget // 60} min")

    all_features = []
    failed = []
    try:
        for dataset, filter_id in DATASETS.items():
            print(f"\n  {DATASET_LABELS[dataset]}...")
            try:
                scenes = search_available(api_key, dataset, filter_id, deadline)
                fresh = []
                for scene in scenes:
                    f = scene_to_feature(scene, dataset)
                    if f:
                        fresh.append(f)
                all_features.extend(fresh)
                print(f"  {len(fresh):,} features with spatial bounds")
            except Exception as e:
                print(f"  WARNING: {dataset} failed — {e}")
                fallback = prev_by_dataset.get(dataset, [])
                if fallback:
                    print(f"  Using {len(fallback):,} features from previous run for {dataset}")
                    all_features.extend(fallback)
                else:
                    print(f"  No previous data for {dataset} — skipping")
                failed.append(dataset)

        # Datasets pulled in full (scanned + unscanned). Pulling all three takes
        # the file from ~58 MB to a projected ~280 MB, well past GitHub's 100 MB
        # per-file limit, so this stays on declassii until the scene data is
        # served from object storage. Then: FULL_PULL_DATASETS=corona2,declassii,declassiii
        full_pull = [d for d in os.environ.get("FULL_PULL_DATASETS", "declassii").split(",")
                     if d.strip() in DATASETS]
        print(f"\n  Full pull enabled for: {', '.join(full_pull) or '(none)'}")
        for dataset in full_pull:
            print(f"\n  {DATASET_LABELS[dataset]} — unscanned frames...")
            try:
                scanned_ids = {f["properties"]["entityId"]
                               for f in all_features
                               if f["properties"]["dataset"] == dataset}
                every = search_all(api_key, dataset, deadline)
                unscanned = []
                for scene in every:
                    f = scene_to_feature_unscanned(scene, dataset, scanned_ids)
                    if f:
                        unscanned.append(f)
                all_features.extend(unscanned)
                print(f"  {len(unscanned):,} unscanned features added "
                      f"(from {len(every):,} total in {dataset})")
            except Exception as e:
                # Fall back to the previous run's unscanned frames, the same way
                # the scanned loop does. Without this a timed-out fetch silently
                # dropped tens of thousands of features and still published.
                print(f"  WARNING: unscanned {dataset} fetch failed — {e}")
                keep = [f for f in prev_by_dataset.get(dataset, [])
                        if f["properties"].get("scanned") is False
                        and f["properties"]["entityId"] not in scanned_ids]
                if keep:
                    all_features.extend(keep)
                    print(f"  Reused {len(keep):,} unscanned {dataset} features from previous run")
                else:
                    print(f"  No previous unscanned data for {dataset}")
                failed.append(dataset + " (unscanned)")

        # Per-satellite pulls. A whole dataset doesn't fit in one run with full
        # metadata, but a single satellite does, and it's a unit that means
        # something: "KH-1 to KH-4 complete" is a state you can reason about,
        # unlike a pagination offset. Each satellite's frames are pulled whole
        # (scanned and unscanned) via its mission numbers.
        pull_sats = [s.strip() for s in os.environ.get("PULL_SATELLITES", "").split(",")
                     if s.strip()]
        unknown = [s for s in pull_sats if s not in SATELLITE_MISSIONS]
        if unknown:
            print(f"\n  WARNING: unknown satellite(s) {unknown} — known: {sorted(SATELLITE_MISSIONS)}")
            pull_sats = [s for s in pull_sats if s in SATELLITE_MISSIONS]
        if pull_sats:
            print(f"\n  Per-satellite pull: {', '.join(pull_sats)}")
            # The Mission filter has a different id in each dataset.
            fids = {}
            for ds_name in sorted({SATELLITE_MISSIONS[s][0] for s in pull_sats}):
                try:
                    fids[ds_name] = get_metadata_filter_id(api_key, ds_name, ["mission"], deadline)
                except Exception as e:
                    print(f"  WARNING: could not look up the {ds_name} Mission filter — {e}")
                    fids[ds_name] = None
            if not any(fids.values()):
                print("  Skipping per-satellite pull (no Mission filter)")
            for sat in [s for s in pull_sats if fids.get(SATELLITE_MISSIONS[s][0])]:
                ds, missions = SATELLITE_MISSIONS[sat]
                sat_fid = fids[ds]
                print(f"\n  {sat} — {len(missions)} mission(s) in {ds}...")
                try:
                    scanned_ids = {f["properties"]["entityId"]
                                   for f in all_features
                                   if f["properties"]["dataset"] == ds}
                    if ds in PER_MISSION_DATASETS:
                        scenes = []
                        for m in missions:
                            try:
                                got = search_by_missions(api_key, ds, sat_fid, [m], deadline)
                                print(f"    mission {m}: {len(got):,} scenes")
                                scenes.extend(got)
                            except Exception as e:
                                print(f"    WARNING: mission {m} failed — {e}")
                                failed.append(f"{sat} mission {m}")
                    else:
                        scenes = search_by_missions(api_key, ds, sat_fid, missions, deadline)
                    if not scenes:
                        # Silent zero is the dangerous failure here: it looks the
                        # same as "this satellite has no frames".
                        print(f"  WARNING: {sat} returned NO scenes — check the mission "
                              f"numbers match USGS's Mission Number field")
                        continue
                    added = 0
                    for scene in scenes:
                        f = scene_to_feature_unscanned(scene, ds, scanned_ids)
                        if f and f["properties"].get("satellite") == sat:
                            all_features.append(f)
                            added += 1
                    print(f"  {added:,} unscanned {sat} features added "
                          f"(from {len(scenes):,} returned; "
                          f"{len(scenes) - added:,} already scanned or other satellites)")
                except Exception as e:
                    print(f"  WARNING: {sat} pull failed — {e}")
                    failed.append(sat)

        # KH-6 (LANYARD) unscanned frames, pulled with a server-side mission
        # filter. Redundant once corona2 is in full_pull, but until then it's the
        # only way those 888 frames get on the map without hauling all of corona2.
        if "corona2" not in full_pull and "KH-6 (LANYARD)" not in pull_sats:
            print(f"\n  Declass I — unscanned KH-6 (LANYARD) frames...")
            try:
                mission_fid = get_metadata_filter_id(api_key, "corona2", ["mission"], deadline)
                if not mission_fid:
                    print("  Could not find a Mission filter for corona2 — skipping KH-6")
                else:
                    kh6_scanned = {f["properties"]["entityId"] for f in all_features
                                   if f["properties"]["dataset"] == "corona2"
                                   and f["properties"].get("satellite") == "KH-6 (LANYARD)"}
                    lanyard = search_by_missions(api_key, "corona2", mission_fid,
                                                 LANYARD_MISSIONS, deadline)
                    added = 0
                    for scene in lanyard:
                        f = scene_to_feature_unscanned(scene, "corona2", kh6_scanned)
                        if f and f["properties"].get("satellite") == "KH-6 (LANYARD)":
                            all_features.append(f)
                            added += 1
                    print(f"  {added:,} unscanned KH-6 features added "
                          f"(from {len(lanyard):,} LANYARD scenes returned)")
            except Exception as e:
                print(f"  WARNING: unscanned KH-6 fetch failed — {e}")
                keep = [f for f in prev_by_dataset.get("corona2", [])
                        if f["properties"].get("scanned") is False
                        and f["properties"].get("satellite") == "KH-6 (LANYARD)"]
                if keep:
                    all_features.extend(keep)
                    print(f"  Reused {len(keep):,} unscanned KH-6 features from previous run")

        # Unscanned frames from a satellite pull (PULL_SATELLITES) are not
        # re-fetched on an ordinary run - that takes hours. Carry them over from
        # the previous run for every dataset/satellite not pulled this time, or
        # the next daily build would quietly drop them (and the shrink guard
        # below would then refuse to publish anything at all).
        pulled = {(f["properties"]["dataset"], f["properties"].get("satellite"))
                  for f in all_features if f["properties"].get("scanned") is False}
        have = {f["properties"]["entityId"] for f in all_features}
        carried = {}
        for ds, feats in prev_by_dataset.items():
            for f in feats:
                p = f["properties"]
                if (p.get("scanned") is False and p["entityId"] not in have
                        and (ds, p.get("satellite")) not in pulled):
                    all_features.append(f)
                    carried[p.get("satellite")] = carried.get(p.get("satellite"), 0) + 1
        if carried:
            print("\n  Carried over unscanned frames from the previous run: "
                  + ", ".join(f"{s}: {n:,}" for s, n in sorted(carried.items(), key=str)))

    finally:
        logout(api_key)

    if not all_features:
        raise RuntimeError("All datasets failed and no previous data available — nothing to build")

    # Last line of defence before publishing. A run that loses a large chunk of
    # the archive still looks like a success — it produces a valid, smaller
    # file — and would overwrite good data in R2. This actually happened: three
    # timed-out unscanned fetches published 66,403 features over 108,067.
    prev_total = sum(len(v) for v in prev_by_dataset.values())
    if prev_total:
        kept = len(all_features) / prev_total
        if kept < 0.9 and not os.environ.get("ALLOW_SHRINK"):
            raise RuntimeError(
                f"Refusing to publish: {len(all_features):,} features is only "
                f"{kept:.0%} of the previous run's {prev_total:,}. Something was "
                f"lost rather than genuinely removed. Set ALLOW_SHRINK=1 to override."
            )
        if kept < 1.0:
            print(f"  Note: {len(all_features):,} features vs {prev_total:,} previously "
                  f"({kept:.1%})")

    if failed:
        print(f"\nWARNING: {len(failed)} dataset(s) used fallback data: {', '.join(failed)}")

    # Stamp published property — normalise entity ID same way as fetch_published_ids
    published_count = 0
    for f in all_features:
        eid = f["properties"].get("entityId", "").upper().replace("-", "")
        is_published = eid in published_ids
        f["properties"]["published"] = is_published
        if is_published:
            published_count += 1
    print(f"  {published_count:,} scenes marked as published on SpaceFromSpace")

    # Stamp availability dates (publishDate + first-seen-available) from scenes.db
    print("Stamping availability dates from scenes.db...")
    stamp_availability(all_features)

    # Drop client-derivable properties (also cleans them off fallback features
    # loaded from an older available_scenes.geojson)
    slim_features(all_features)

    counts    = {}
    years     = []
    sat_seen  = []
    # Counts, years and satellites describe what the Leaflet page will load.
    leaflet = leaflet_features(all_features)
    for f in leaflet:
        p  = f["properties"]
        ds = p["dataset"]
        counts[ds] = counts.get(ds, 0) + 1
        y = feat_year(p)
        if y:
            years.append(y)
        st = p.get("satellite", "Unknown")
        if st not in sat_seen:
            sat_seen.append(st)

    sat_seen.sort(key=lambda x: SAT_ORDER.index(x) if x in SAT_ORDER else 99)

    geojson = {
        "type":     "FeatureCollection",
        "features": leaflet,
        "metadata": {
            "generated": datetime.utcnow().isoformat() + "Z",
            "total":     len(leaflet),
            "counts":    counts,
            "year_min":  min(years) if years else 1960,
            "year_max":  max(years) if years else 1984,
            "sat_types": sat_seen,
        },
    }

    print(f"\nTotal features: {len(all_features):,}")
    print(f"Year range: {geojson['metadata']['year_min']}–{geojson['metadata']['year_max']}")
    print(f"Satellite types: {sat_seen}")

    with open("index.html", "w", encoding="utf-8") as f:
        f.write(build_html(geojson))
    print("Saved index.html")

    # available_scenes.geojson is both the fallback cache AND the file the map
    # fetches at runtime (DATA_URL), so keep it in sync with the built HTML.
    # all_features already merges per-dataset fallbacks, so it stays complete
    # even on a partial run. Minified to keep the served file small.
    # The Leaflet page's file is a subset when KH-1..KH-4 unscanned frames are
    # present; the full set stays in available_scenes.geojson for tiles, frames,
    # facets and as the next run's fallback.
    with open("scenes-leaflet.geojson", "w") as f:
        json.dump(geojson, f, separators=(",", ":"))
    full = dict(geojson, features=all_features,
                metadata=dict(geojson["metadata"], total=len(all_features)))
    if len(all_features) != len(leaflet):
        print(f"  {len(all_features) - len(leaflet):,} unscanned CORONA frames kept out of the "
              f"Leaflet file ({len(leaflet):,} of {len(all_features):,})")
    with open("available_scenes.geojson", "w") as f:
        json.dump(full, f, separators=(",", ":"))
    size = os.path.getsize("scenes-leaflet.geojson")
    if failed:
        print(f"Saved available_scenes.geojson (partial run — {', '.join(failed)} used fallback data)")
    else:
        print("Saved available_scenes.geojson (full run)")
    # This now goes to R2, not git, so GitHub's 100 MB file limit no longer
    # applies. What matters instead is that every visitor downloads this file:
    # it compresses to roughly a tenth, so ~10 MB raw is ~1 MB on the wire.
    print(f"  {size/1e6:.1f} MB  (~{size/1e7:.1f} MB compressed on the wire)")
    if size > 150_000_000:
        print("  !! Very large for a single download — visitors fetch all of this")
        print("     before the map draws. Time to move to tiles (PMTiles).")
    elif size > 80_000_000:
        print("  !  Getting heavy for a single download; tiles would serve only"
              " what's in view.")

    print(f"\nDone — {len(all_features):,} scenes mapped.")


def build_only(geojson_path="available_scenes.geojson"):
    """Build index.html from existing geojson without hitting the API."""
    if not os.path.exists(geojson_path):
        raise RuntimeError(f"{geojson_path} not found — run without --build-only first")
    print(f"Loading {geojson_path}...")
    with open(geojson_path) as f:
        geojson = json.load(f)
    n = len(geojson.get("features", []))
    print(f"  {n:,} features loaded")
    # Refresh availability dates from scenes.db on every rebuild
    stamp_availability(geojson["features"])
    slim_features(geojson["features"])
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(build_html(geojson))
    print("Saved index.html")
    # Rewrite the served data file (minified) so the map fetches the freshly
    # stamped data, and so it shrinks from any previously pretty-printed version.
    with open(geojson_path, "w") as f:
        json.dump(geojson, f, separators=(",", ":"))
    print(f"Saved {geojson_path} (served data, minified)")
    print(f"\nDone — {n:,} scenes mapped (build only, no API calls).")


def patch_html_cameras(html_path="index.html"):
    """Fix camera/mission fields for KH-4A/KH-4B in existing index.html (no API needed)."""
    if not os.path.exists(html_path):
        raise RuntimeError(f"{html_path} not found")

    print(f"Reading {html_path}...")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()

    marker = "const GEOJSON   = "
    start = content.index(marker) + len(marker)
    end   = content.index(";\nconst DS_COLORS", start)
    geojson = json.loads(content[start:end])

    n_cam = n_mis = 0
    for feat in geojson["features"]:
        p   = feat["properties"]
        eid = p.get("entityId", "")
        ds  = p.get("dataset", "")
        if p.get("camera") is None:
            cam = get_camera_from_entity(eid, ds)
            if cam:
                p["camera"] = cam
                n_cam += 1
        if p.get("mission") is None:
            mis = get_mission_from_entity(eid, ds)
            if mis:
                p["mission"] = mis
                n_mis += 1

    print(f"Fixed camera for {n_cam:,} features")
    print(f"Fixed mission for {n_mis:,} features")

    with open("index.html", "w", encoding="utf-8") as f:
        f.write(build_html(geojson))
    print("Saved index.html")
    print(f"\nDone — camera/mission fields patched without API calls.")


if __name__ == "__main__":
    import sys
    if "--build-only" in sys.argv:
        build_only()
    elif "--patch" in sys.argv:
        patch_html_cameras()
    else:
        main()
