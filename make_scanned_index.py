#!/usr/bin/env python3
"""Publish the IDs of every frame with a download, for sfs-admin's Scan Shortlist and Archive Tracker.

scenes.db records each frame the monitor has found downloadable and when it first saw it.
  scenes: {ID uppercase without hyphens: date first seen}          (shortlist)
  frames: [ID as USGS writes it, acquired, USGS publish date, first seen with time]   (tracker)
"""
import gzip
import json
import sqlite3
import sys


def main():
    db = sys.argv[1] if len(sys.argv) > 1 else "scenes.db"
    dest = sys.argv[2] if len(sys.argv) > 2 else "scanned-index.json.gz"

    conn = sqlite3.connect(db)
    frames = [[entity, (acquired or "")[:10].replace("/", "-"), (published or "")[:10].replace("/", "-"), seen or ""]
              for entity, acquired, published, seen in conn.execute(
                  "SELECT entity_id, acquisition_date, publish_date, first_seen_available "
                  "FROM scenes ORDER BY entity_id")]
    conn.close()
    scenes = {f[0].upper().replace("-", ""): f[3][:10] for f in frames}

    if not scenes:
        print("scanned index: no scenes found — refusing to publish an empty index")
        sys.exit(1)

    raw = json.dumps({"version": 2, "scenes": scenes, "frames": frames}, separators=(",", ":")).encode("utf-8")
    # mtime=0 so an unchanged list produces a byte-identical file.
    with gzip.GzipFile(dest, "wb", compresslevel=9, mtime=0) as out:
        out.write(raw)
    print(f"scanned index: {len(scenes):,} scenes -> {dest}")


if __name__ == "__main__":
    main()
