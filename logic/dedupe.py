"""
Phase 2 - Exact duplicate detection (content-hash based, zero ambiguity)
Phase 4 - Near-duplicate photo grouping (perceptual, whole-library, resumable)

Exact dedup runs in three tiers, cheapest first:
   size  ->  head hash (first 256KB, sequential, NO end-seek)  ->  full SHA-256
Only a matching full SHA-256 ever flags a file as a duplicate, and even then
nothing is deleted or moved - the redundant copy is just left out of the copy
step. Hashes are stored in the database as they are computed, so a run that is
stopped or interrupted resumes instead of starting over.
"""
import hashlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from .database import get_db, get_state, set_state
from .metadata import parse_date_from_filename

CHUNK = 1024 * 1024
HEAD = 256 * 1024   # head-only quick hash. Sequential read from byte 0 - no seek.
HEAD_ALGO = "head256-v1"   # bump if HEAD size/method changes, to invalidate old hashes


def _noop(*a, **k):
    pass


class HashCancelled(Exception):
    """Raised inside a worker when Stop is pressed mid-file, so a half-read
    multi-GB video aborts within one chunk instead of blocking the shutdown."""


def compute_head_hash(path: str, cancel_event=None) -> str:
    """SHA-256 of the first 256KB only. Sequential read, no seek-to-end, so it
    stays fast even for multi-GB videos on a slow/external/network drive."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read(HEAD))
    return h.hexdigest()


def compute_full_hash(path: str, cancel_event=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise HashCancelled(path)
            chunk = f.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _short(path):
    return path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]


def _parallel_hash(conn, rows, hash_fn, column, max_workers, total_label,
                   progress_cb, log, stage, cancel_event=None, ext_seed=None):
    """Hash `rows` in a thread pool, storing results into `column` in batches so
    progress survives an interruption. Workers only read+hash (no DB access).
    `ext_seed` pre-loads the live per-file-type counters with work done in
    previous (interrupted) runs, so resumed totals read cumulatively."""
    total = len(rows)
    ext_done = defaultdict(int)
    for k, v in (ext_seed or {}).items():
        ext_done[k] = v
    if total == 0:
        progress_cb({"phase": "exact_dedupe", "hashed": 0, "total": 0,
                     "stage": stage, "by_ext": dict(ext_done)})
        return True
    done = 0
    batch = []
    cancelled = False
    progress_cb({"phase": "exact_dedupe", "hashed": 0, "total": total,
                 "stage": stage, "by_ext": dict(ext_done)})
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(hash_fn, r["path"], cancel_event): r for r in rows}
        for fut in as_completed(futs):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                ex.shutdown(wait=False, cancel_futures=True)
                break
            r = futs[fut]
            try:
                batch.append((fut.result(), r["id"]))
                ext_done[r["ext"]] += 1
            except HashCancelled:
                cancelled = True
                ex.shutdown(wait=False, cancel_futures=True)
                break
            except OSError as e:
                conn.execute("UPDATE files SET status='error', error=? WHERE id=?",
                             (str(e), r["id"]))
            done += 1
            if len(batch) >= 500:
                conn.executemany(f"UPDATE files SET {column}=? WHERE id=?", batch)
                conn.commit()
                batch = []
            if done % 25 == 0 or done == total:
                progress_cb({"phase": "exact_dedupe", "hashed": done, "total": total,
                             "stage": stage, "current": _short(r["path"]),
                             "by_ext": dict(ext_done)})
            if done % 2000 == 0:
                log(f"  {stage}: {done:,}/{total:,} … last: {_short(r['path'])}")
    if batch:
        conn.executemany(f"UPDATE files SET {column}=? WHERE id=?", batch)
        conn.commit()
    return not cancelled


def run_exact_dedupe(db_path: str, max_workers: int = 8, video_limit_gb: float = 0,
                     progress_cb=None, log_cb=None, cancel_event=None):
    conn = get_db(db_path)
    progress_cb = progress_cb or _noop
    log = log_cb or _noop

    # If the head-hash method changed since last run (e.g. upgrading from an
    # older version), clear stale head hashes on unresolved files so tier 2
    # regroups everything with one consistent algorithm - otherwise identical
    # files hashed two different ways would fail to match.
    if get_state(db_path, "head_algo") != HEAD_ALGO:
        conn.execute("UPDATE files SET partial_hash=NULL WHERE status='indexed'")
        conn.commit()
        set_state(db_path, "head_algo", HEAD_ALGO)

    limit_bytes = int(video_limit_gb * 1_000_000_000) if video_limit_gb and video_limit_gb > 0 else None
    if limit_bytes:
        log(f"Large-video cap: videos over {video_limit_gb} GB won't be full-hashed; "
            f"suspected-duplicate large videos will be parked for manual review.")

    # Tier 1: a file whose size is unique in the whole set cannot have an
    # identical twin. Marked unique instantly, nothing read.
    conn.execute(
        "UPDATE files SET status='unique' WHERE status='indexed' AND size IN ("
        "  SELECT size FROM files WHERE status='indexed' GROUP BY size HAVING COUNT(*)=1)"
    )
    conn.commit()

    def _ext_counts(where: str) -> dict:
        return {r["ext"]: r["n"] for r in conn.execute(
            f"SELECT ext, COUNT(*) n FROM files WHERE {where} GROUP BY ext")}

    # Tier 2: head-only hash for any unresolved file that doesn't have one yet
    # (so a resumed run skips what it already hashed).
    need_head = conn.execute(
        "SELECT id, path, ext FROM files WHERE status='indexed' AND partial_hash IS NULL"
    ).fetchall()
    log(f"Tier 2: quick head-scan of {len(need_head):,} files "
        f"(first 256KB each, no slow end-seeks).")
    log("  Note: the 'unique' number stays flat during hashing and jumps when "
        "each tier finishes — watch the progress bar / this log for live activity.")
    completed = _parallel_hash(conn, need_head, compute_head_hash, "partial_hash",
                               max_workers, "files", progress_cb, log, "quick-scan",
                               cancel_event, ext_seed=_ext_counts("partial_hash IS NOT NULL"))
    if not completed:
        log("⏹ Stopped during quick-scan. All hashes so far are saved — "
            "run this step again to resume where it left off.")
        progress_cb({"phase": "exact_dedupe", "done": True})
        return {"cancelled": True}

    # Group unresolved files by (size, head-hash); anything alone is unique.
    rows = conn.execute(
        "SELECT id, size, category, partial_hash FROM files "
        "WHERE status='indexed' AND partial_hash IS NOT NULL"
    ).fetchall()
    groups = defaultdict(list)
    for r in rows:
        groups[(r["size"], r["partial_hash"])].append(r)
    uniq2 = 0
    parked = 0
    for members in groups.values():
        if len(members) == 1:
            conn.execute("UPDATE files SET status='unique' WHERE id=?", (members[0]["id"],))
            uniq2 += 1
        elif limit_bytes and all(m["category"] == "video" and m["size"] > limit_bytes
                                 for m in members):
            # Suspected-duplicate large videos (same size + same first 256KB):
            # skip the multi-GB full read, keep EVERY copy, and park them for
            # manual review rather than auto-deduping something unconfirmed.
            for m in members:
                conn.execute("UPDATE files SET status='unique', oversize=1 WHERE id=?",
                             (m["id"],))
                parked += 1
    conn.commit()
    log(f"  {uniq2:,} files were unique on size+head (no full read needed).")
    if parked:
        log(f"  {parked:,} large-video copies parked for manual review "
            f"(→ Videos/Unsorted_Large, skipped the slow full hash).")

    # Tier 3: full SHA-256 for the remaining collision candidates (resumable).
    need_full = conn.execute(
        "SELECT id, path, ext FROM files WHERE status='indexed' AND full_hash IS NULL"
    ).fetchall()
    log(f"Tier 3: full hashing {len(need_full):,} files that still match on "
        f"size+head — the only way to be certain they're byte-identical. "
        f"(Large duplicate videos make this the slow part; it's disk-bound.)")
    completed = _parallel_hash(conn, need_full, compute_full_hash, "full_hash",
                               max_workers, "files", progress_cb, log, "full-hash",
                               cancel_event, ext_seed=_ext_counts("full_hash IS NOT NULL"))
    if not completed:
        log("⏹ Stopped during full-hash. All hashes so far are saved — "
            "run this step again to resume where it left off.")
        progress_cb({"phase": "exact_dedupe", "done": True})
        return {"cancelled": True}

    # Resolve identical-content groups: keep one canonical, flag the rest.
    frows = conn.execute(
        "SELECT id, path, mtime, full_hash FROM files "
        "WHERE status='indexed' AND full_hash IS NOT NULL"
    ).fetchall()
    fgroups = defaultdict(list)
    for r in frows:
        fgroups[r["full_hash"]].append(r)

    dup_count = 0
    for fh, members in fgroups.items():
        if not fh:
            continue

        def rank(r):
            has_date = parse_date_from_filename(_short(r["path"])) is not None
            return (not has_date, r["mtime"] or 0, len(r["path"]))

        members_sorted = sorted(members, key=rank)
        conn.execute("UPDATE files SET status='unique' WHERE id=?",
                     (members_sorted[0]["id"],))
        for dup in members_sorted[1:]:
            conn.execute("UPDATE files SET status='duplicate', duplicate_of=? WHERE id=?",
                         (members_sorted[0]["id"], dup["id"]))
            dup_count += 1
    conn.commit()

    total_unique = conn.execute(
        "SELECT COUNT(*) n FROM files WHERE status='unique'"
    ).fetchone()["n"]
    dup_bytes = conn.execute(
        "SELECT COALESCE(SUM(size),0) b FROM files WHERE status='duplicate'"
    ).fetchone()["b"]
    log(f"Done. {dup_count:,} redundant copies flagged (kept on disk, just not "
        f"re-copied) — {dup_bytes / 1e9:.1f} GB of reclaimable space. "
        f"{total_unique:,} unique files carry forward.")
    progress_cb({"phase": "exact_dedupe", "hashed": len(need_full),
                 "total": len(need_full), "done": True})
    return {"unique": total_unique, "duplicates_found": dup_count,
            "head_hashed": len(need_head), "full_hashed": len(need_full),
            "duplicate_bytes": dup_bytes}


# ---------------------------------------------------------------------------
# Near-duplicate photo grouping - WHOLE LIBRARY, date/folder/name agnostic
# ---------------------------------------------------------------------------

def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


class _BKTree:
    def __init__(self):
        self.tree = None

    def add(self, item):
        if self.tree is None:
            self.tree = [item, {}]
            return
        node = self.tree
        while True:
            d = _hamming(item[1], node[0][1])
            child = node[1].get(d)
            if child is None:
                node[1][d] = [item, {}]
                return
            node = child

    def query(self, item, threshold):
        if self.tree is None:
            return []
        results = []
        stack = [self.tree]
        while stack:
            node = stack.pop()
            d = _hamming(item[1], node[0][1])
            if d <= threshold:
                results.append(node[0])
            lo, hi = d - threshold, d + threshold
            for edge, child in node[1].items():
                if lo <= edge <= hi:
                    stack.append(child)
        return results


class _UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _compute_phash(path: str) -> str:
    from PIL import Image
    import imagehash
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(path) as img:
        return str(imagehash.phash(img))


def run_near_dup_scan(db_path: str, max_hamming_distance: int = 8,
                      max_workers: int = 8, progress_cb=None, log_cb=None,
                      cancel_event=None):
    conn = get_db(db_path)
    progress_cb = progress_cb or _noop
    log = log_cb or _noop

    todo = conn.execute(
        "SELECT id, path, resolved_date FROM files WHERE status='unique' "
        "AND category='photo' AND phash IS NULL"
    ).fetchall()
    total_hash = len(todo)
    log(f"Fingerprinting {total_hash:,} photos (perceptual hash)…")

    # Live per-year/month "scanned" counters, seeded with photos already
    # fingerprinted in earlier (interrupted) runs so a resume reads cumulatively.
    scan_hist = defaultdict(int)
    for r in conn.execute(
        "SELECT COALESCE(substr(resolved_date,1,7),'Unsorted') ym, COUNT(*) n "
        "FROM files WHERE status='unique' AND category='photo' "
        "AND phash IS NOT NULL GROUP BY ym"
    ):
        scan_hist[r["ym"]] = r["n"]
    progress_cb({"phase": "near_dup", "processed": 0, "total": total_hash,
                 "stage": "fingerprinting", "scan_histogram": dict(scan_hist)})

    done = 0
    cancelled = False
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(_compute_phash, r["path"]): r for r in todo}
        for fut in as_completed(futs):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                ex.shutdown(wait=False, cancel_futures=True)
                break
            r = futs[fut]
            try:
                conn.execute("UPDATE files SET phash=? WHERE id=?", (fut.result(), r["id"]))
            except Exception:
                conn.execute("UPDATE files SET phash='ERR' WHERE id=?", (r["id"],))
            scan_hist[(r["resolved_date"] or "")[:7] or "Unsorted"] += 1
            done += 1
            if done % 25 == 0 or done == total_hash:
                progress_cb({"phase": "near_dup", "processed": done, "total": total_hash,
                             "stage": "fingerprinting", "current": _short(r["path"]),
                             "scan_histogram": dict(scan_hist)})
            if done % 500 == 0:
                conn.commit()
                log(f"  fingerprinted {done:,}/{total_hash:,}")
    conn.commit()
    if cancelled:
        log("⏹ Stopped during fingerprinting. Fingerprints so far are saved — "
            "run this step again to resume.")
        progress_cb({"phase": "near_dup", "done": True})
        return {"cancelled": True}

    rows = conn.execute(
        "SELECT id, phash FROM files WHERE status='unique' AND category='photo' "
        "AND phash IS NOT NULL AND phash != 'ERR' AND length(phash)=16"
    ).fetchall()

    items = []
    for r in rows:
        try:
            items.append((r["id"], int(r["phash"], 16)))
        except ValueError:
            continue

    log(f"Matching {len(items):,} photos across the whole library (threshold {max_hamming_distance})…")
    tree = _BKTree()
    for it in items:
        tree.add(it)

    uf = _UnionFind()
    for idx, it in enumerate(items):
        if cancel_event is not None and cancel_event.is_set() and idx % 200 == 0:
            log("⏹ Stopped during matching. Fingerprints are saved; groups were "
                "not written — run this step again to finish matching.")
            progress_cb({"phase": "near_dup", "done": True})
            return {"cancelled": True}
        for neighbour in tree.query(it, max_hamming_distance):
            if neighbour[0] != it[0]:
                uf.union(it[0], neighbour[0])
        if idx % 200 == 0:
            progress_cb({"phase": "near_dup", "processed": idx, "total": len(items),
                         "stage": "matching"})

    components = defaultdict(list)
    for fid, _ in items:
        components[uf.find(fid)].append(fid)

    conn.execute("UPDATE files SET near_dup_group=NULL, near_dup_decision=NULL "
                 "WHERE near_dup_group IS NOT NULL")
    # Group ids are reassigned from scratch below, so 'decided' marks from a
    # previous grouping no longer point at the same photos - clear them.
    conn.execute("DELETE FROM nd_reviewed")
    group_id = 0
    for members in components.values():
        if len(members) < 2:
            continue
        group_id += 1
        # KEEP every member by default; nothing is skipped unless you uncheck it.
        for m in members:
            conn.execute(
                "UPDATE files SET near_dup_group=?, near_dup_decision='keep' WHERE id=?",
                (group_id, m))
    conn.commit()

    members_flagged = conn.execute(
        "SELECT COUNT(*) n FROM files WHERE near_dup_group IS NOT NULL"
    ).fetchone()["n"]
    log(f"Done. Found {group_id:,} near-duplicate groups covering "
        f"{members_flagged:,} photos (all members kept by default).")
    progress_cb({"phase": "near_dup", "processed": len(items), "total": len(items), "done": True})
    return {"fingerprinted": total_hash, "groups_found": group_id,
            "members": members_flagged}
