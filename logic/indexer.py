"""
Phase 1 - Index

Walks every source directory recursively, records every photo/video file's
path, size and mtime into the database. Cheap and fast - no hashing yet.
Safe to re-run: existing unchanged paths are skipped.
"""
import os
import sqlite3
from pathlib import Path

import json

from .database import get_db, set_state
from .mediatypes import categorize, SKIP_NAMES


def index_directories(db_path: str, directories: list[str], progress_cb=None, log_cb=None,
                      cancel_event=None):
    """
    progress_cb(dict) is called periodically with:
      {"phase": "index", "scanned": int, "added": int, "current_dir": str}
    """
    conn = get_db(db_path)
    log = log_cb or (lambda *a, **k: None)
    scanned = 0
    added = 0
    by_ext = {}          # live per-file-type counts, e.g. {".jpg": 1234}
    ignored = {}         # census of everything we deliberately DON'T index,
    stopped = False      # e.g. {".json": 12400, "(._ AppleDouble)": 300}

    for base_dir in directories:
        if stopped:
            break
        base = Path(base_dir)
        if not base.exists():
            log(f"Skipping missing directory: {base_dir}")
            continue
        log(f"Scanning {base_dir} …")
        for root, dirs, filenames in os.walk(base):
            if cancel_event is not None and cancel_event.is_set():
                conn.commit()
                stopped = True
                log("⏹ Indexing stopped — files found so far are saved; "
                    "resume to continue.")
                break
            # skip obviously irrelevant system/cache folders
            dirs[:] = [d for d in dirs if d.lower() not in
                       (".git", "node_modules", "$recycle.bin", "system volume information")]

            if progress_cb and scanned % 200 == 0:
                progress_cb({"phase": "index", "scanned": scanned,
                             "added": added, "current_dir": root,
                             "by_ext": dict(by_ext),
                             "ignored_by_ext": dict(ignored)})
            if scanned and scanned % 5000 == 0:
                log(f"  {scanned:,} media files seen so far … in {root}")

            for name in filenames:
                if name.startswith("._"):
                    # '._*' are macOS AppleDouble resource-fork stubs - junk
                    # metadata, not real photos, and notorious tool-breakers.
                    ignored["(._ AppleDouble)"] = ignored.get("(._ AppleDouble)", 0) + 1
                    continue
                if name.lower() in SKIP_NAMES:
                    ignored["(system junk)"] = ignored.get("(system junk)", 0) + 1
                    continue
                ext = Path(name).suffix.lower()
                category = categorize(ext)
                if category is None:
                    key = ext if ext else "(no extension)"
                    ignored[key] = ignored.get(key, 0) + 1
                    continue

                full_path = str(Path(root) / name)
                scanned += 1
                by_ext[ext] = by_ext.get(ext, 0) + 1
                try:
                    st = os.stat(full_path)
                except OSError as e:
                    _insert_error(conn, full_path, str(e))
                    continue

                try:
                    cur = conn.execute(
                        "INSERT INTO files (path, size, mtime, ext, category, status) "
                        "VALUES (?, ?, ?, ?, ?, 'indexed') "
                        "ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime "
                        "WHERE files.size != excluded.size OR files.mtime != excluded.mtime",
                        (full_path, st.st_size, st.st_mtime, ext, category),
                    )
                    if cur.rowcount:
                        added += 1
                except sqlite3.Error as e:
                    _insert_error(conn, full_path, str(e))

        conn.commit()

    # Persist the ignored census so the panel survives page reloads. A re-run
    # replaces it wholesale — the census always reflects the latest full walk.
    set_state(db_path, "ignored_exts", json.dumps(ignored))

    from .database import library_stats
    st = library_stats(db_path)
    if not stopped:
        top = sorted(by_ext.items(), key=lambda kv: -kv[1])
        log(f"Indexing complete: {st['photo']['count']:,} photos, "
            f"{st['video']['count']:,} videos, "
            f"{st['total_bytes'] / 1e9:.1f} GB total.")
        if top:
            log("  By type: " + " · ".join(f"{e} {n:,}" for e, n in top))
        if ignored:
            itop = sorted(ignored.items(), key=lambda kv: -kv[1])
            itotal = sum(ignored.values())
            log(f"  Ignored {itotal:,} non-media files: "
                + " · ".join(f"{e} {n:,}" for e, n in itop[:8])
                + (" · …" if len(itop) > 8 else ""))
    if progress_cb:
        progress_cb({"phase": "index", "scanned": scanned, "added": added,
                     "current_dir": "", "done": True, "by_ext": dict(by_ext),
                     "ignored_by_ext": dict(ignored)})
    result = {"scanned": scanned, "added": added, "by_ext": dict(by_ext),
              "ignored_by_ext": dict(ignored),
              "ignored_total": sum(ignored.values())}
    if stopped:
        result["cancelled"] = True
    return result


def _insert_error(conn, path, err):
    conn.execute(
        "INSERT INTO files (path, size, mtime, ext, category, status, error) "
        "VALUES (?, 0, 0, '', 'unknown', 'error', ?) "
        "ON CONFLICT(path) DO UPDATE SET status='error', error=excluded.error",
        (path, err),
    )
