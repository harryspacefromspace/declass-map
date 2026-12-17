#!/usr/bin/env python3
"""Publish the one part of a DECLASS II browse image address that can't be worked out from the frame ID.

CORONA and HEXAGON browse addresses follow from the ID alone. DECLASS II adds a per-frame number on the
end, so sfs-admin needs it to show thumbnails: {ID uppercase without hyphens: that number}.
"""
import gzip
import json
import re
import sys


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "available_scenes.geojson"
    dest = sys.argv[2] if len(sys.argv) > 2 else "browse-suffix.json.gz"

    with open(src, encoding="utf-8") as fh:
        features = json.load(fh).get("features") or []

    frames = {}
    for feat in features:
        props = feat.get("properties") or {}
        entity = props.get("entityId") or ""
        match = re.search(r"/declassii/.*/" + re.escape(entity) + r"-(\d+)\.jpg$", props.get("browse") or "")
        if entity and match:
            frames[entity.upper().replace("-", "")] = match.group(1)

    if not frames:
        print("browse suffixes: none found — refusing to publish an empty list")
        sys.exit(1)

    raw = json.dumps({"version": 1, "frames": dict(sorted(frames.items()))}, separators=(",", ":")).encode("utf-8")
    # mtime=0 so an unchanged list produces a byte-identical file.
    with gzip.GzipFile(dest, "wb", compresslevel=9, mtime=0) as out:
        out.write(raw)
    print(f"browse suffixes: {len(frames):,} frames -> {dest}")


if __name__ == "__main__":
    main()
