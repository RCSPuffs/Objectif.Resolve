"""
SQLite database layer for the photo/video organizer.

Everything about the run lives in one SQLite file so the whole pipeline
is resumable: you can close the app mid-hash and pick back up later.
"""
import sqlite3
import threading
from pathlib import Path

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    ext TEXT NOT NULL,
    category TEXT NOT NULL,               -- 'photo' | 'video'
    full_hash TEXT,
    status TEXT NOT NULL DEFAULT 'indexed',-- indexed|unique|duplicate|error
    duplicate_of INTEGER,                  -- id of the canonical file
    resolved_date TEXT,                    -- YYYY-MM-DD
    date_source TEXT,                      -- exif|filename|filesystem|none|manual
    date_confidence TEXT,                  -- high|medium|low
    phash TEXT,
    near_dup_group INTEGER,
    near_dup_decision TEXT,                -- keep|skip (only set for near-dup members)
    copied INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_files_size ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_category ON files(category);
CREATE INDEX IF NOT EXISTS idx_files_near_dup_group ON files(near_dup_group);
CREATE INDEX IF NOT EXISTS idx_files_full_hash ON files(full_hash);

CREATE TABLE IF NOT EXISTS source_dirs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS run_state (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Near-dup groups the user has explicitly marked as decided/reviewed.
-- Separate from per-file keep/skip decisions: the scan defaults every member
-- to 'keep', so member decisions alone can't tell "reviewed" from "untouched".
CREATE TABLE IF NOT EXISTS nd_reviewed (
    gid INTEGER PRIMARY KEY
);
"""


def get_db(db_path: str) -> sqlite3.Connection:
    """One connection per thread (Flask dev server + background worker thread)."""
    if not hasattr(_local, "conn") or getattr(_local, "db_path", None) != db_path:
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.commit()
        # Lightweight migrations: add columns that may be missing on older DBs.
        existing = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        for col, decl in [("partial_hash", "TEXT"), ("oversize", "INTEGER DEFAULT 0"),
                          ("date_reviewed", "INTEGER DEFAULT 0"),
                          ("manual_exclude", "INTEGER DEFAULT 0")]:
            if col not in existing:
                conn.execute(f"ALTER TABLE files ADD COLUMN {col} {decl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_partial_hash "
                     "ON files(partial_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_duplicate_of "
                     "ON files(duplicate_of)")
        conn.commit()
        _local.conn = conn
        _local.db_path = db_path
    return _local.conn


def set_state(db_path: str, key: str, value: str):
    conn = get_db(db_path)
    conn.execute(
        "INSERT INTO run_state(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def get_state(db_path: str, key: str, default=None):
    conn = get_db(db_path)
    row = conn.execute("SELECT value FROM run_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def add_source_dir(db_path: str, path: str):
    conn = get_db(db_path)
    conn.execute(
        "INSERT OR IGNORE INTO source_dirs(path) VALUES (?)", (str(Path(path)),)
    )
    conn.commit()


def get_source_dirs(db_path: str):
    conn = get_db(db_path)
    return [r["path"] for r in conn.execute("SELECT path FROM source_dirs")]


def counts(db_path: str) -> dict:
    conn = get_db(db_path)
    out = {}
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM files GROUP BY status"):
        out[row["status"]] = row["n"]
    out["total"] = sum(out.values())
    for row in conn.execute(
        "SELECT date_source, COUNT(*) AS n FROM files "
        "WHERE status='unique' GROUP BY date_source"
    ):
        out[f"date_{row['date_source'] or 'none'}"] = row["n"]
    out["near_dup_groups"] = conn.execute(
        "SELECT COUNT(DISTINCT near_dup_group) AS n FROM files "
        "WHERE near_dup_group IS NOT NULL"
    ).fetchone()["n"]
    out["copied"] = conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE copied=1"
    ).fetchone()["n"]
    out["oversize"] = conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE oversize=1"
    ).fetchone()["n"]
    out["duplicate_bytes"] = conn.execute(
        "SELECT COALESCE(SUM(size),0) AS b FROM files WHERE status='duplicate'"
    ).fetchone()["b"]
    out["unique_bytes"] = conn.execute(
        "SELECT COALESCE(SUM(size),0) AS b FROM files WHERE status='unique'"
    ).fetchone()["b"]
    return out


def review_counts(db_path: str) -> dict:
    """Progress numbers for the two review screens (shown under Step 5).

    A date row counts as done once its ``date_reviewed`` flag is set —
    either by an individual save or a bulk accept.  A near-dup group counts
    as done once the user has explicitly marked it decided (any keep action,
    per-file toggle, or Mark-decided sets that flag) — NOT merely because
    every member carries the scan's default 'keep'.
    """
    conn = get_db(db_path)
    d = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(date_reviewed), 0) AS done "
        "FROM files WHERE status='unique' AND date_confidence IN ('low','medium')"
    ).fetchone()
    g = conn.execute(
        "SELECT COUNT(DISTINCT near_dup_group) AS total, "
        "COUNT(DISTINCT CASE WHEN r.gid IS NOT NULL "
        "      THEN near_dup_group END) AS done "
        "FROM files LEFT JOIN nd_reviewed r ON r.gid = near_dup_group "
        "WHERE near_dup_group IS NOT NULL"
    ).fetchone()
    return {
        "dates_total": d["total"], "dates_done": d["done"],
        "dup_groups_total": g["total"], "dup_groups_done": g["done"],
    }


def library_stats(db_path: str) -> dict:
    """Per-type counts and total size - shown after indexing so you can
    confirm the scan actually covered everything."""
    conn = get_db(db_path)
    stats = {
        "photo": {"count": 0, "bytes": 0},
        "video": {"count": 0, "bytes": 0},
    }
    for r in conn.execute(
        "SELECT category, COUNT(*) n, COALESCE(SUM(size),0) b "
        "FROM files WHERE status != 'error' GROUP BY category"
    ):
        if r["category"] in stats:
            stats[r["category"]] = {"count": r["n"], "bytes": r["b"]}
    stats["total_count"] = stats["photo"]["count"] + stats["video"]["count"]
    stats["total_bytes"] = stats["photo"]["bytes"] + stats["video"]["bytes"]
    stats["errors"] = conn.execute(
        "SELECT COUNT(*) n FROM files WHERE status='error'"
    ).fetchone()["n"]
    return stats


# --- resettable pipeline steps ----------------------------------------------
# Fixed pipeline order. Resetting a step resets it AND every step after it —
# deliberately by pipeline position, not by fine-grained data dependency, so
# the mental model stays simple: "redo this and everything downstream of it."
# Nothing here ever touches a file on disk — source files are never modified,
# and copied output files are left exactly where they are; only the DB's
# tracking of what's been done is cleared.
PIPELINE_STEPS = ["index", "exact_dedupe", "dates", "near_dup", "copy"]

STEP_LABELS = {
    "index": "Source directories & indexing",
    "exact_dedupe": "Exact duplicates",
    "dates": "Resolve dates",
    "near_dup": "Near-duplicate scan",
    "copy": "Copy to sorted structure",
}


def _reset_index(conn):
    conn.execute("DELETE FROM files")
    conn.execute("DELETE FROM nd_reviewed")
    conn.execute("DELETE FROM run_state WHERE key='ignored_exts'")


def _reset_exact_dedupe(conn):
    conn.execute(
        "UPDATE files SET status='indexed', full_hash=NULL, partial_hash=NULL, "
        "duplicate_of=NULL, oversize=0 WHERE status != 'error'")


def _reset_dates(conn):
    # Not filtered by status — a prior step in the same cascade may already
    # have reset status back to 'indexed', and stale date columns must not
    # survive to confuse a future re-run.
    conn.execute("UPDATE files SET resolved_date=NULL, date_source=NULL, "
                 "date_confidence=NULL, date_reviewed=0")


def _reset_near_dup(conn):
    conn.execute("UPDATE files SET near_dup_group=NULL, near_dup_decision=NULL")
    conn.execute("DELETE FROM nd_reviewed")


def _reset_copy(conn):
    # Also undoes Verify-tree manual edits (excludes + promotions): Copy is
    # the last pipeline step, so anything downstream of an earlier reset
    # includes the copy plan itself.
    conn.execute("UPDATE files SET copied=0, manual_exclude=0")
    conn.execute("UPDATE files SET status='duplicate' "
                 "WHERE status='unique' AND duplicate_of IS NOT NULL")


_RESET_FUNCS = {"index": _reset_index, "exact_dedupe": _reset_exact_dedupe,
                "dates": _reset_dates, "near_dup": _reset_near_dup,
                "copy": _reset_copy}


def reset_preview(db_path: str, step: str) -> dict:
    """Counts for the confirmation dialog — what a reset of this step (and
    everything after it) would discard."""
    if step not in PIPELINE_STEPS:
        raise ValueError(step)
    conn = get_db(db_path)
    idx = PIPELINE_STEPS.index(step)
    affected = PIPELINE_STEPS[idx:]
    total_files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    out = {"step": step, "affected_steps": affected, "total_files": total_files,
           "manual_dates_reviewed": 0, "near_dup_groups_reviewed": 0,
           "manual_verify_edits": 0, "copied_files": 0}
    if "dates" in affected:
        out["manual_dates_reviewed"] = conn.execute(
            "SELECT COUNT(*) FROM files WHERE date_reviewed=1").fetchone()[0]
    if "near_dup" in affected:
        out["near_dup_groups_reviewed"] = conn.execute(
            "SELECT COUNT(*) FROM nd_reviewed").fetchone()[0]
    if "copy" in affected:
        out["manual_verify_edits"] = conn.execute(
            "SELECT COUNT(*) FROM files WHERE manual_exclude=1 "
            "OR (status='unique' AND duplicate_of IS NOT NULL)").fetchone()[0]
        out["copied_files"] = conn.execute(
            "SELECT COUNT(*) FROM files WHERE copied=1").fetchone()[0]
    return out


def reset_from_step(db_path: str, step: str):
    """Reset `step` and every step after it in the fixed pipeline order.
    Never touches anything on disk — only the DB's tracking columns and the
    run_state bookkeeping (done/result/interrupted markers, active-phase and
    auto-run resume markers) for the affected steps."""
    if step not in PIPELINE_STEPS:
        raise ValueError(step)
    conn = get_db(db_path)
    idx = PIPELINE_STEPS.index(step)
    affected = PIPELINE_STEPS[idx:]
    for s in affected:
        _RESET_FUNCS[s](conn)
    for s in affected:
        for prefix in ("done_", "result_", "interrupted_"):
            conn.execute("DELETE FROM run_state WHERE key=?", (f"{prefix}{s}",))
    conn.execute("DELETE FROM run_state WHERE key='active_phase'")
    conn.execute("DELETE FROM run_state WHERE key='auto_pending'")
    conn.commit()


def reset_verify_edits(db_path: str) -> dict:
    """Undo every manual Verify-tree edit (excludes + promotions) WITHOUT
    touching any computed data — hashes, dates, near-dup groups, and copy
    status are all left exactly as they were. Distinct from reset_from_step:
    this only reverts manual overrides layered on top of the plan."""
    conn = get_db(db_path)
    n_excludes = conn.execute(
        "SELECT COUNT(*) FROM files WHERE manual_exclude=1").fetchone()[0]
    n_promotions = conn.execute(
        "SELECT COUNT(*) FROM files WHERE status='unique' "
        "AND duplicate_of IS NOT NULL").fetchone()[0]
    conn.execute("UPDATE files SET manual_exclude=0 WHERE manual_exclude=1")
    conn.execute("UPDATE files SET status='duplicate' "
                 "WHERE status='unique' AND duplicate_of IS NOT NULL")
    conn.commit()
    return {"restored_excludes": n_excludes, "restored_promotions": n_promotions}


def date_histogram(db_path: str) -> dict:
    """Counts of unique files per year-month (and an 'unsorted' bucket for
    files with no resolved date), split by photo/video."""
    conn = get_db(db_path)
    buckets = {}
    for r in conn.execute(
        "SELECT substr(resolved_date,1,7) ym, category, COUNT(*) n "
        "FROM files WHERE status='unique' AND resolved_date IS NOT NULL "
        "GROUP BY ym, category ORDER BY ym"
    ):
        b = buckets.setdefault(r["ym"], {"photo": 0, "video": 0})
        b[r["category"]] = r["n"]
    undated = conn.execute(
        "SELECT category, COUNT(*) n FROM files "
        "WHERE status='unique' AND resolved_date IS NULL GROUP BY category"
    ).fetchall()
    if undated:
        b = buckets.setdefault("Unsorted", {"photo": 0, "video": 0})
        for r in undated:
            b[r["category"]] = r["n"]
    return buckets
