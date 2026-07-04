"""
Thumbnail cache builder.

Pre-renders small JPEG thumbnails for EVERY indexed file (not just keepers)
into <app dir>/Thumbnails/<size>/<file id>.jpg so pages like the
verification tree can show hundreds or thousands of rows without touching
the (usually slow / USB) source drives. The app directory is expected to
live on the fastest disk in the machine, so serving these is near-instant.

Sizes are the LONGEST EDGE in pixels - aspect ratio is always preserved
(PIL's Image.thumbnail only ever shrinks to fit inside the box; nothing is
cropped or stretched). A 4:3 photo at size 300 comes out 300x225.

Video thumbnails are grabbed with ffmpeg (one frame at ~1s in). If ffmpeg
isn't on PATH, videos are skipped with a log message and photos still build.

Resumable: files whose thumbnail already exists on disk are skipped, so
re-running after a stop (or after indexing more sources) only does new work.
"""
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .database import get_db

THUMB_SIZES = (150,)     # longest-edge px — kept to one size: fine for list rows,
                         # and lightbox / lightbox-scale requests fall through to
                         # a live render from the source file for photos anyway.
JPEG_QUALITY = 80
FFMPEG_TIMEOUT = 30             # seconds per video frame grab


def _noop(*a, **k):
    pass


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def thumb_path(thumb_dir: str, size: int, file_id: int) -> Path:
    return Path(thumb_dir) / str(size) / f"{file_id}.jpg"


def _build_photo(src: str, dest: Path, size: int) -> None:
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(src) as img:
        img.thumbnail((size, size))          # fits inside box, keeps aspect
        img.convert("RGB").save(dest, format="JPEG", quality=JPEG_QUALITY)


def _build_video(src: str, dest: Path, size: int) -> None:
    # One frame ~1s in, scaled to fit inside size x size (aspect preserved).
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", "1", "-i", src,
           "-frames:v", "1",
           "-vf", f"scale=w={size}:h={size}:force_original_aspect_ratio=decrease",
           "-q:v", "4", str(dest)]
    r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT)
    if r.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        # Some clips are shorter than 1s - retry from frame 0.
        cmd[5] = "0"
        r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode(errors="replace")[-200:]
                               or "ffmpeg failed")


def build_thumbnails(db_path: str, thumb_dir: str, size: int = 150,
                     do_photos: bool = True, do_videos: bool = False,
                     max_workers: int = 6,
                     progress_cb=_noop, log_cb=_noop, cancel_event=None):
    """Build the cache for one size. Returns metrics like the other phases."""
    size = size if size in THUMB_SIZES else 150
    conn = get_db(db_path)

    cats = []
    if do_photos:
        cats.append("photo")
    if do_videos:
        if ffmpeg_available():
            cats.append("video")
        else:
            log_cb("⚠ ffmpeg not found on PATH — video thumbnails skipped "
                   "(photos will still build). Install ffmpeg and re-run to "
                   "add videos; existing thumbnails are kept.")
    if not cats:
        return {"built": 0, "skipped_existing": 0, "errors": 0}

    out_dir = Path(thumb_dir) / str(size)
    out_dir.mkdir(parents=True, exist_ok=True)

    qmarks = ",".join("?" * len(cats))
    rows = conn.execute(
        f"SELECT id, path, category FROM files "
        f"WHERE category IN ({qmarks}) AND status != 'error'", cats).fetchall()

    todo = [(r["id"], r["path"], r["category"]) for r in rows
            if not thumb_path(thumb_dir, size, r["id"]).exists()]
    skipped = len(rows) - len(todo)
    total = len(todo)
    log_cb(f"▶ Thumbnail cache @{size}px: {total:,} to build, "
           f"{skipped:,} already cached ({' + '.join(cats)}).")
    progress_cb({"phase": "thumbs", "done": 0, "total": total,
                 "errors": 0, "size": size})
    if not total:
        return {"built": 0, "skipped_existing": skipped, "errors": 0,
                "size": size}

    done = errors = 0

    def work(item):
        fid, path, cat = item
        dest = thumb_path(thumb_dir, size, fid)
        if cat == "photo":
            _build_photo(path, dest, size)
        else:
            _build_video(path, dest, size)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(work, it): it for it in todo}
        for fut in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                for f in futures:
                    f.cancel()
                log_cb(f"⏹ Thumbnail build stopped at {done:,}/{total:,} — "
                       f"re-run to continue where it left off.")
                return {"built": done, "skipped_existing": skipped,
                        "errors": errors, "cancelled": True, "size": size}
            try:
                fut.result()
                done += 1
            except Exception as exc:                       # noqa: BLE001
                errors += 1
                it = futures[fut]
                # Half-written files must not poison the cache.
                thumb_path(thumb_dir, size, it[0]).unlink(missing_ok=True)
                if errors <= 20:
                    log_cb(f"  ✖ thumb failed: {it[1]} — {exc}")
                elif errors == 21:
                    log_cb("  … further thumbnail errors suppressed in log.")
            if (done + errors) % 200 == 0 or done + errors == total:
                progress_cb({"phase": "thumbs", "done": done + errors,
                             "total": total, "errors": errors, "size": size})

    log_cb(f"✔ Thumbnail cache @{size}px: {done:,} built, {errors:,} errors, "
           f"{skipped:,} were already cached.")
    return {"built": done, "skipped_existing": skipped, "errors": errors,
            "size": size}


def cache_info(db_path: str, thumb_dir: str) -> dict:
    """Counts + disk usage per size, for the settings panel."""
    conn = get_db(db_path)
    totals = {c: n for c, n in conn.execute(
        "SELECT category, COUNT(*) FROM files WHERE status != 'error' "
        "GROUP BY category")}
    sizes = {}
    for s in THUMB_SIZES:
        d = Path(thumb_dir) / str(s)
        if d.is_dir():
            files = list(d.glob("*.jpg"))
            sizes[str(s)] = {"count": len(files),
                             "bytes": sum(f.stat().st_size for f in files)}
        else:
            sizes[str(s)] = {"count": 0, "bytes": 0}
    return {"sizes": sizes,
            "total_photos": totals.get("photo", 0),
            "total_videos": totals.get("video", 0),
            "ffmpeg": ffmpeg_available()}
