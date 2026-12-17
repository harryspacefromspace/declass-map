#!/usr/bin/env python3
"""Publish the IDs of every frame with a download, for sfs-admin's Scan Shortlist.

scenes.db records each frame the monitor has found downloadable and when it first saw it. The admin only
needs those two things, keyed the way it normalises IDs (uppercase, hyphens stripped).
"""
import gzip
import json
import sqlite3
import sys


def main():
    db = sys.argv[1] if len(sys.argv) > 1 else "scenes.db"
    dest = sys.argv[2] if len(sys.argv) > 2 else "scanned-index.json.gz"

    conn = sqlite3.connect(db)
    scenes = {
        entity.upper().replace("-", ""): (seen or "")[:10]
        for entity, seen in conn.execute(
            "SELECT entity_id, first_seen_available FROM scenes ORDER BY entity_id")
    }
    conn.close()

    if not scenes:
        print("scanned index: no scenes found — refusing to publish an empty index")
        sys.exit(1)

    raw = json.dumps({"version": 1, "scenes": scenes}, separators=(",", ":")).encode("utf-8")
    # mtime=0 so an unchanged list produces a byte-identical file.
    with gzip.GzipFile(dest, "wb", compresslevel=9, mtime=0) as out:
        out.write(raw)
    print(f"scanned index: {len(scenes):,} scenes -> {dest}")


if __name__ == "__main__":
    main()
