"""
Phase 3 - Date resolution

Priority order (highest confidence first):
  1. Embedded metadata  - EXIF (photos) / container metadata (video), via exiftool
  2. Google Takeout JSON sidecar - photoTakenTime.timestamp
  3. Filename date pattern - IMG_20180304_..., PXL_..., Screenshot_2019-06-01...
  4. Filesystem modified time (least reliable - resets on copy/export)
  5. None -> Unsorted (never guessed at)

Runs multiple exiftool worker processes in parallel (one per thread) so a
single slow or broken file can only stall one lane, commits results as it
goes (fully resumable), and streams a live year/month histogram to the UI.
"""
import json
import os
import queue
import re
import threading
from collections import defaultdict
from datetime import datetime, timezone

from .database import get_db

EXIF_DATE_TAGS = [
    "EXIF:DateTimeOriginal",
    "EXIF:CreateDate",
    "XMP:DateTimeOriginal",
    "QuickTime:CreationDate",
    "QuickTime:CreateDate",
    "QuickTime:MediaCreateDate",
    "RIFF:DateTimeOriginal",
    "Composite:DateTimeOriginal",
    "IPTC:DateCreated",
]

FILENAME_PATTERNS = [
    re.compile(r"(?P<y>19\d{2}|20\d{2})[-_.]?(?P<m>0[1-9]|1[0-2])[-_.]?(?P<d>[0-3]\d)[-_ ]?\d{6}"),
    re.compile(r"(?P<y>19\d{2}|20\d{2})[-_.](?P<m>0[1-9]|1[0-2])[-_.](?P<d>[0-3]\d)"),
    re.compile(r"(?P<y>19\d{2}|20\d{2})(?P<m>0[1-9]|1[0-2])(?P<d>[0-3]\d)"),
]


def _valid_date(y, m, d):
    try:
        dt = datetime(int(y), int(m), int(d))
        if dt > datetime.now():
            return None
        if dt.year < 1990:
            return None
        return dt.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return None


def parse_date_from_filename(name: str):
    for pattern in FILENAME_PATTERNS:
        m = pattern.search(name)
        if m:
            d = _valid_date(m.group("y"), m.group("m"), m.group("d"))
            if d:
                return d
    return None


def _parse_exif_value(value):
    if not value:
        return None
    value = str(value).strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(value[:19], fmt)
            return _valid_date(dt.year, dt.month, dt.day)
        except ValueError:
            continue
    return None


def _normkey(p: str) -> str:
    """exiftool reports SourceFile with forward slashes even on Windows, while
    our stored paths use backslashes. Normalize both sides for matching."""
    return p.replace("\\", "/")


# --- Google Takeout JSON sidecar matching --------------------------------

_DUP_MARKER = re.compile(r"\(\d+\)")


def _normalize(s: str) -> str:
    return _DUP_MARKER.sub("", s.lower())


def find_json_sidecar(media_path: str):
    directory, base = os.path.split(media_path)
    try:
        entries = os.listdir(directory)
    except OSError:
        return None
    jsons = [e for e in entries if e.lower().endswith(".json")]
    if not jsons:
        return None

    base_l = base.lower()
    nbase = _normalize(base)
    fuzzy_hit = None

    for j in jsons:
        core = j[:-5].lower()
        core = re.sub(r"\.supplement.*$", "", core)
        core = re.sub(r"\.suppl.*$", "", core)

        if core == base_l:
            return os.path.join(directory, j)

        ncore = _normalize(core)
        if ncore == nbase:
            fuzzy_hit = fuzzy_hit or j
        elif len(ncore) >= 8 and nbase.startswith(ncore):
            fuzzy_hit = fuzzy_hit or j

    return os.path.join(directory, fuzzy_hit) if fuzzy_hit else None


def date_from_json_sidecar(media_path: str):
    sidecar = find_json_sidecar(media_path)
    if not sidecar:
        return None
    try:
        with open(sidecar, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None

    taken = data.get("photoTakenTime")
    if isinstance(taken, dict) and taken.get("timestamp"):
        try:
            dt = datetime.fromtimestamp(int(taken["timestamp"]), tz=timezone.utc)
            return _valid_date(dt.year, dt.month, dt.day)
        except (ValueError, OSError, OverflowError):
            return None
    return None


# -------------------------------------------------------------------------

_SENTINEL = object()
_EXIF_BATCH = 20   # small batches: a bad file only poisons 20, not 200


def _exif_worker(rows, exiftool_path, results_q, cancel_event=None):
    """One thread = one dedicated exiftool process. Reads metadata for its
    slice of files and pushes per-file results onto the queue. If a batch
    fails, falls back to file-by-file so one broken file can't sink 19 others."""
    et = None
    try:
        from exiftool import ExifToolHelper
        kwargs = {"executable": exiftool_path} if exiftool_path else {}
        et = ExifToolHelper(**kwargs)
        et.__enter__()
    except Exception:
        et = None  # no exiftool - fall through to non-EXIF sources

    try:
        for i in range(0, len(rows), _EXIF_BATCH):
            if cancel_event is not None and cancel_event.is_set():
                break
            batch = rows[i:i + _EXIF_BATCH]
            meta_by_key = {}
            if et:
                paths = [r["path"] for r in batch
                         if not os.path.basename(r["path"]).startswith("._")]
                if paths:
                    try:
                        for m in et.get_tags(paths, tags=EXIF_DATE_TAGS):
                            meta_by_key[_normkey(m.get("SourceFile", ""))] = m
                    except Exception:
                        for p in paths:  # batch failed - isolate the bad file
                            try:
                                for m in et.get_tags([p], tags=EXIF_DATE_TAGS):
                                    meta_by_key[_normkey(m.get("SourceFile", ""))] = m
                            except Exception:
                                pass
            for r in batch:
                results_q.put((r, meta_by_key.get(_normkey(r["path"]))))
    finally:
        if et:
            try:
                et.__exit__(None, None, None)
            except Exception:
                pass
        results_q.put(_SENTINEL)


def resolve_dates(db_path: str, exiftool_path: str = None, max_workers: int = 4,
                  progress_cb=None, log_cb=None, cancel_event=None):
    conn = get_db(db_path)
    log = log_cb or (lambda *a, **k: None)
    progress_cb = progress_cb or (lambda *a, **k: None)

    # Resumable: only files with no date decision yet.
    rows = conn.execute(
        "SELECT id, path, mtime, category FROM files "
        "WHERE status='unique' AND date_source IS NULL"
    ).fetchall()
    total = len(rows)

    # Seed the live histograms (photos and videos tracked separately) with
    # anything already resolved (e.g. resuming an interrupted run).
    histogram = {"photo": defaultdict(int), "video": defaultdict(int)}
    for r in conn.execute(
        "SELECT substr(resolved_date,1,7) ym, category, COUNT(*) n FROM files "
        "WHERE status='unique' AND resolved_date IS NOT NULL GROUP BY ym, category"
    ):
        if r["category"] in histogram:
            histogram[r["category"]][r["ym"]] = r["n"]

    def _hist():
        return {k: dict(v) for k, v in histogram.items()}

    if total == 0:
        log("All unique files already have a date decision — nothing to do.")
        progress_cb({"phase": "dates", "processed": 0, "total": 0, "done": True,
                     "histogram": _hist()})
        return {"processed": 0}

    workers = max(1, min(max_workers, 12))
    log(f"Resolving dates for {total:,} files using {workers} exiftool workers…")
    # Push the (possibly seeded) histogram right away so the date panels
    # appear the moment the phase starts, not after the first N files.
    progress_cb({"phase": "dates", "processed": 0, "total": total,
                 "stage": "starting", "histogram": _hist()})

    # Split rows into contiguous slices, one per worker.
    slices = [rows[i::workers] for i in range(workers)]
    results_q = queue.Queue(maxsize=2000)
    threads = []
    for s in slices:
        t = threading.Thread(target=_exif_worker,
                             args=(s, exiftool_path, results_q, cancel_event), daemon=True)
        t.start()
        threads.append(t)

    src_counts = {"exif": 0, "json": 0, "filename": 0, "filesystem": 0, "none": 0}
    processed = 0
    finished_workers = 0
    pending_updates = []

    while finished_workers < len(threads):
        try:
            item = results_q.get(timeout=120)
        except queue.Empty:
            log("⚠ No progress for 2 minutes — a file may be stalling exiftool. "
                "Still waiting; if this persists, note the last file shown and "
                "consider excluding that folder.")
            continue
        if item is _SENTINEL:
            finished_workers += 1
            continue

        r, meta = item
        resolved = source = confidence = None

        if meta:
            for tag in EXIF_DATE_TAGS:
                if tag in meta:
                    d = _parse_exif_value(meta[tag])
                    if d:
                        resolved, source, confidence = d, "exif", "high"
                        break

        if not resolved:
            d = date_from_json_sidecar(r["path"])
            if d:
                resolved, source, confidence = d, "json", "high"

        if not resolved:
            d = parse_date_from_filename(os.path.basename(r["path"]))
            if d:
                resolved, source, confidence = d, "filename", "medium"

        if not resolved and r["mtime"]:
            resolved = datetime.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d")
            source, confidence = "filesystem", "low"

        if not resolved:
            source, confidence = "none", "low"

        pending_updates.append((resolved, source, confidence, r["id"]))
        src_counts[source] = src_counts.get(source, 0) + 1
        if resolved and r["category"] in histogram:
            histogram[r["category"]][resolved[:7]] += 1
        processed += 1

        if len(pending_updates) >= 200:
            conn.executemany(
                "UPDATE files SET resolved_date=?, date_source=?, date_confidence=? WHERE id=?",
                pending_updates)
            conn.commit()
            pending_updates = []

        if processed % 25 == 0 or processed == total:
            progress_cb({"phase": "dates", "processed": processed, "total": total,
                         "stage": "resolving", "current": os.path.basename(r["path"]),
                         "histogram": _hist()})
        if processed % 1000 == 0:
            log(f"  dates: {processed:,}/{total:,} — EXIF {src_counts['exif']:,} · "
                f"JSON {src_counts['json']:,} · filename {src_counts['filename']:,} · "
                f"filesystem {src_counts['filesystem']:,} · none {src_counts['none']:,} "
                f"… last: {os.path.basename(r['path'])}")

    if pending_updates:
        conn.executemany(
            "UPDATE files SET resolved_date=?, date_source=?, date_confidence=? WHERE id=?",
            pending_updates)
        conn.commit()

    cancelled = cancel_event is not None and cancel_event.is_set()
    if cancelled:
        log(f"⏹ Stopped. {processed:,} date decisions saved — resume to "
            f"continue with the remaining files.")
    log(f"Dates resolved — EXIF: {src_counts['exif']:,} · JSON: {src_counts['json']:,} · "
        f"filename: {src_counts['filename']:,} · filesystem: {src_counts['filesystem']:,} · "
        f"none/unsorted: {src_counts['none']:,}")
    progress_cb({"phase": "dates", "processed": processed, "total": total,
                 "done": True, "histogram": _hist()})
    yms = sorted(k for cat in histogram.values() for k in cat if k[:4].isdigit())
    result = {"processed": processed, "sources": src_counts}
    if cancelled:
        result["cancelled"] = True
    if yms:
        result["years_from"], result["years_to"] = yms[0][:4], yms[-1][:4]
    return result
