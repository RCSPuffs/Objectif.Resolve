"""
Phase 5 - Copy

COPIES (never moves, never deletes) every surviving file into:
    OUTPUT/Photos/YYYY/MM/filename
    OUTPUT/Videos/YYYY/MM/filename
    OUTPUT/Photos/Unsorted/filename        <- photo, no date resolved
    OUTPUT/Videos/Unsorted/filename        <- video, no date resolved
    OUTPUT/Videos/Unsorted_Large/NAME-1... <- large videos skipped at hashing,
                                              suspected duplicates, kept for you
                                              to review/dedupe by hand

Near-duplicate members marked 'skip' are left out. A manifest CSV logs every
source->destination decision so nothing is a mystery before you touch originals.

NEW in v0.9.2: files whose date the app had to ASSIGN (Takeout JSON sidecar,
filename pattern, filesystem mtime, or a manual edit in the review screen) get
that date written into the COPY's embedded metadata via exiftool, so the
organized library is self-describing in any photo app. Files whose date came
from real embedded EXIF/container metadata are copied byte-identical, exactly
as before. Source files are never modified.
"""
import csv
import json
import os
import shutil
from collections import defaultdict  # noqa: used for name groups + copy histogram
from datetime import datetime
from pathlib import Path

from .database import get_db
from .metadata import find_json_sidecar
from .dedupe import compute_full_hash

# date_source values that mean "the app assigned this date" — these copies get
# the date embedded. 'exif' is deliberately absent: those files already carry
# their date and are copied untouched.
STAMP_SOURCES = {"json", "filename", "filesystem", "manual"}

# Written at noon so viewers that reinterpret the timestamp across timezones
# (QuickTime dates are nominally UTC) can't roll the DATE to the previous or
# next day. We only ever resolved a date, not a time, so noon loses nothing.
_STAMP_TIME = "12:00:00"

_PHOTO_TAGS = ("AllDates",)  # -> DateTimeOriginal + CreateDate + ModifyDate
_VIDEO_TAGS = ("CreateDate", "MediaCreateDate", "TrackCreateDate")
_VIDEO_TAGS_FALLBACK = ("CreateDate",)  # containers without per-track atoms


def _same_content(target: Path, src: Path, src_size: int) -> bool:
    """Cheap check for 'is the file already at this destination path the same
    file we're about to copy' — size first (free), full SHA-256 only if sizes
    match. Used only for the normal dated-folder path, NOT for oversize/parked
    videos, since those are deliberately never full-hashed (that's the whole
    point of the large-video hashing cap) and forcing one here on every name
    collision would defeat it."""
    try:
        if target.stat().st_size != src_size:
            return False
    except OSError:
        return False
    try:
        return compute_full_hash(str(target)) == compute_full_hash(str(src))
    except OSError:
        return False


def _open_stamper(exiftool_path):
    """One persistent exiftool process for the whole copy run (stay-open mode,
    so stamping costs milliseconds per file, not a process launch)."""
    try:
        from exiftool import ExifToolHelper
        kwargs = {"executable": exiftool_path} if exiftool_path else {}
        et = ExifToolHelper(**kwargs)
        et.__enter__()
        return et
    except Exception:
        return None


def _json_meta_tags(sidecar: str, category: str):
    """Extract embeddable metadata from a Takeout sidecar -> exiftool tags.

    GPS (geoData / geoDataExif — Takeout writes 0.0,0.0 when there is no fix,
    which we must NOT stamp), the free-text description, and people names as
    keywords. Returns {} when the sidecar has nothing worth writing.
    """
    try:
        with open(sidecar, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    tags = {}

    geo = data.get("geoDataExif") or data.get("geoData") or {}
    lat, lng = geo.get("latitude"), geo.get("longitude")
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)) \
            and not (lat == 0 and lng == 0):
        if category == "photo":
            tags["GPSLatitude"] = abs(lat)
            tags["GPSLatitudeRef"] = "N" if lat >= 0 else "S"
            tags["GPSLongitude"] = abs(lng)
            tags["GPSLongitudeRef"] = "E" if lng >= 0 else "W"
            alt = geo.get("altitude")
            if isinstance(alt, (int, float)) and alt:
                tags["GPSAltitude"] = abs(alt)
                tags["GPSAltitudeRef"] = 0 if alt >= 0 else 1
        else:
            # QuickTime containers carry one combined coordinate atom.
            tags["Keys:GPSCoordinates"] = f"{lat:+.6f}{lng:+.6f}/"

    desc = (data.get("description") or "").strip()
    if desc:
        tags["XMP:Description" if category == "photo" else "Comment"] = desc
        if category == "photo":
            tags["ImageDescription"] = desc

    people = [p.get("name", "").strip() for p in data.get("people", [])
              if isinstance(p, dict) and p.get("name", "").strip()]
    if people and category == "photo":
        tags["XMP:Subject"] = people

    return tags


def _stamp_json_meta(et, target: Path, tags: dict):
    """Write sidecar-derived tags into the COPY. None on success, else reason."""
    try:
        et.set_tags([str(target)], tags=tags,
                    params=["-overwrite_original", "-P"])
        return None
    except Exception as e:
        return str(e).splitlines()[0][:120]


def _stamp_date(et, target: Path, category: str, resolved_date: str):
    """Write resolved_date into the copied file's embedded metadata.

    Returns None on success, or a short reason string on failure. Only ever
    called on the DESTINATION copy. '-overwrite_original' stops exiftool
    leaving a *_original backup next to the copy; '-P' preserves the file's
    modification time so nothing else about the copy changes.
    """
    ts = f"{resolved_date.replace('-', ':')} {_STAMP_TIME}"
    params = ["-overwrite_original", "-P"]
    tag_sets = ((_PHOTO_TAGS,) if category == "photo"
                else (_VIDEO_TAGS, _VIDEO_TAGS_FALLBACK))
    err = None
    for tags in tag_sets:
        try:
            et.set_tags([str(target)], tags={t: ts for t in tags}, params=params)
            return None
        except Exception as e:
            err = e
    return str(err).splitlines()[0][:120] if err else "unknown"


def run_copy(db_path: str, output_dir: str, exiftool_path: str = None,
             stamp_sources=None, json_full_meta: bool = False,
             copy_sidecars: bool = False, progress_cb=None, log_cb=None,
             cancel_event=None):
    conn = get_db(db_path)
    log = log_cb or (lambda *a, **k: None)
    # Which assigned-date sources get embedded into copies (user setting).
    # None -> all of them; empty set -> embedding fully off.
    stamp_sources = (STAMP_SOURCES if stamp_sources is None
                     else set(stamp_sources) & STAMP_SOURCES)
    rows = conn.execute(
        "SELECT id, path, size, category, resolved_date, date_source, ext, "
        "near_dup_group, near_dup_decision, oversize, manual_exclude "
        "FROM files WHERE status='unique' AND copied=0"
    ).fetchall()

    # Persistent exiftool for stamping assigned dates into copies.
    needs_stamper = any(
        r["resolved_date"] and not r["oversize"]
        and (r["date_source"] in stamp_sources
             or (json_full_meta and r["date_source"] == "json"))
        for r in rows)
    stamper = _open_stamper(exiftool_path) if needs_stamper else None
    if needs_stamper and stamper is None:
        log("⚠ exiftool not available — assigned dates (and JSON metadata) "
            "will NOT be embedded in the copies this run (files still copy and "
            "sort normally). Set the exiftool path in Settings and re-run "
            "later if you want them stamped.")

    out_base = Path(output_dir)
    out_base.mkdir(parents=True, exist_ok=True)
    manifest_path = out_base / f"manifest_{datetime.now():%Y%m%d_%H%M%S}.csv"

    # Pre-pass: for parked large videos, group by basename so same-named copies
    # get -1/-2/... suffixes (all kept; disambiguated for manual review).
    oversize_index = {}
    name_groups = defaultdict(list)
    for r in rows:
        if r["oversize"]:
            name_groups[os.path.basename(r["path"]).lower()].append(r["id"])
    for ids in name_groups.values():
        for i, fid in enumerate(ids, 1):
            oversize_index[fid] = (i, len(ids))

    total = len(rows)
    copied = skipped_near_dup = manually_excluded = parked = errors = 0
    dates_written = date_write_failures = 0
    meta_written = meta_write_failures = sidecars_copied = 0
    renamed_collisions = already_present = 0
    copied_bytes = 0
    cancelled = False

    # Live per-year/month "copied" counters, seeded with files copied in
    # earlier (interrupted) runs so a resume reads cumulatively.
    copy_hist = {"photo": defaultdict(int), "video": defaultdict(int)}
    for r in conn.execute(
        "SELECT category, COALESCE(substr(resolved_date,1,7),'Unsorted') ym, "
        "COUNT(*) n FROM files WHERE copied=1 GROUP BY category, ym"
    ):
        if r["category"] in copy_hist:
            copy_hist[r["category"]][r["ym"]] = r["n"]

    def _chist():
        return {k: dict(v) for k, v in copy_hist.items()}

    if progress_cb:
        progress_cb({"phase": "copy", "copied": 0, "total": total,
                     "copy_histogram": _chist()})

    try:
        with open(manifest_path, "w", newline="", encoding="utf-8") as mf:
            writer = csv.writer(mf)
            writer.writerow(["source", "destination", "date", "date_source",
                             "near_dup_group", "action"])

            for i, r in enumerate(rows):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    log(f"⏹ Copy stopped after {copied + parked:,} files — already-copied "
                        f"files are recorded; resume to copy the rest.")
                    break
                src = Path(r["path"])

                if r["manual_exclude"]:
                    manually_excluded += 1
                    writer.writerow([r["path"], "", r["resolved_date"] or "",
                                     r["date_source"] or "", r["near_dup_group"] or "",
                                     "skipped (manually removed in verification tree)"])
                    continue

                if r["near_dup_group"] is not None and r["near_dup_decision"] == "skip":
                    skipped_near_dup += 1
                    writer.writerow([r["path"], "", r["resolved_date"] or "",
                                     r["date_source"] or "", r["near_dup_group"],
                                     "skipped (near-duplicate)"])
                    continue

                reused_existing = False   # only ever set True on the non-oversize path below
                if r["oversize"]:
                    target_dir = out_base / "Videos" / "Unsorted_Large"
                    target_dir.mkdir(parents=True, exist_ok=True)
                    idx, cnt = oversize_index.get(r["id"], (1, 1))
                    name = f"{src.stem}-{idx}{src.suffix}" if cnt > 1 else src.name
                    target = target_dir / name
                    k = 1
                    while target.exists():
                        target = target_dir / f"{src.stem}-{idx}_{k}{src.suffix}"
                        k += 1
                    action = "parked (large video — manual review)"
                else:
                    category_folder = "Photos" if r["category"] == "photo" else "Videos"
                    if r["resolved_date"]:
                        year, month = r["resolved_date"][:4], r["resolved_date"][5:7]
                        target_dir = out_base / category_folder / year / month
                    else:
                        target_dir = out_base / category_folder / "Unsorted"
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target = target_dir / src.name
                    counter = 1
                    while target.exists():
                        # Same name AND same bytes already sitting at the
                        # destination — most likely this exact file from an
                        # earlier (or reset-and-rerun) copy. Recognize it
                        # instead of writing a spurious _1 duplicate.
                        if _same_content(target, src, r["size"]):
                            reused_existing = True
                            break
                        target = target_dir / f"{src.stem}_{counter}{src.suffix}"
                        counter += 1
                    if reused_existing:
                        already_present += 1
                    elif counter > 1:
                        renamed_collisions += 1
                    action = "copied"

                try:
                    if not r["oversize"] and reused_existing:
                        action = "already present at destination (identical file — not re-copied)"
                    else:
                        shutil.copy2(src, target)

                        # Embed the assigned date into the COPY (never the source).
                        # Only for dates the app assigned — files with genuine
                        # embedded EXIF dates stay byte-identical to their source.
                        if (stamper and not r["oversize"] and r["resolved_date"]
                                and r["date_source"] in stamp_sources):
                            fail = _stamp_date(stamper, target, r["category"],
                                               r["resolved_date"])
                            if fail is None:
                                dates_written += 1
                                action = "copied + date embedded"
                            else:
                                date_write_failures += 1
                                action = f"copied (date embed failed: {fail})"

                        # Full sidecar metadata (GPS, description, people) and/or
                        # a copy of the .json itself — only for files whose date
                        # came from a Takeout sidecar, since that proves one exists.
                        if ((json_full_meta or copy_sidecars)
                                and not r["oversize"] and r["date_source"] == "json"):
                            sidecar = find_json_sidecar(r["path"])
                            if sidecar and json_full_meta and stamper:
                                tags = _json_meta_tags(sidecar, r["category"])
                                if tags:
                                    fail = _stamp_json_meta(stamper, target, tags)
                                    if fail is None:
                                        meta_written += 1
                                        action += " + json metadata"
                                    else:
                                        meta_write_failures += 1
                                        action += f" (json meta failed: {fail})"
                            if sidecar and copy_sidecars:
                                try:
                                    # Takeout convention: IMG_123.jpg.json — keep it,
                                    # following any _1 rename the target received.
                                    shutil.copy2(sidecar,
                                                 target.parent / (target.name + ".json"))
                                    sidecars_copied += 1
                                except OSError:
                                    pass  # sidecar copy is best-effort

                    conn.execute("UPDATE files SET copied=1 WHERE id=?", (r["id"],))
                    if r["oversize"]:
                        parked += 1
                    else:
                        copied += 1
                    copied_bytes += r["size"] or 0
                    if r["category"] in copy_hist:
                        ym = (r["resolved_date"] or "")[:7] or "Unsorted"
                        copy_hist[r["category"]][ym] += 1
                    writer.writerow([str(src), str(target), r["resolved_date"] or "",
                                     r["date_source"] or "", r["near_dup_group"] or "", action])
                except OSError as e:
                    conn.execute("UPDATE files SET error=? WHERE id=?", (str(e), r["id"]))
                    errors += 1
                    writer.writerow([str(src), "", r["resolved_date"] or "",
                                     r["date_source"] or "", r["near_dup_group"] or "",
                                     f"error: {e}"])

                if progress_cb and i % 25 == 0:
                    progress_cb({"phase": "copy", "copied": copied + parked, "total": total,
                                 "current": src.name, "copy_histogram": _chist(),
                                 "copied_bytes": copied_bytes})
                if i % 200 == 0:
                    conn.commit()
    finally:
        if stamper:
            try:
                stamper.__exit__(None, None, None)
            except Exception:
                pass

    conn.commit()
    log(f"Copied {copied:,} sorted files, parked {parked:,} large videos for review, "
        f"skipped {skipped_near_dup:,} near-duplicates, "
        f"{manually_excluded:,} manually removed, {errors:,} errors.")
    if dates_written or date_write_failures:
        log(f"Embedded assigned dates into {dates_written:,} copies"
            + (f" ({date_write_failures:,} "
               f"{'file' if date_write_failures == 1 else 'files'} had a format "
               f"that doesn't support a date tag — see manifest; those copied "
               f"fine and still sort by folder)." if date_write_failures else "."))
    if meta_written or meta_write_failures:
        log(f"Embedded JSON metadata (GPS/description/people) into "
            f"{meta_written:,} copies"
            + (f" ({meta_write_failures:,} failed — see manifest)."
               if meta_write_failures else "."))
    if sidecars_copied:
        log(f"Copied {sidecars_copied:,} .json sidecar files alongside their photos.")
    if renamed_collisions or already_present:
        parts = []
        if already_present:
            parts.append(f"{already_present:,} were already sitting at their destination "
                         f"path as the identical file and were not re-copied (normal after "
                         f"a Reset Copy + re-run, or overlapping source libraries)")
        if renamed_collisions:
            parts.append(f"{renamed_collisions:,} had a filename collision with a "
                         f"DIFFERENT file already at that destination and were renamed "
                         f"with a _1/_2/... suffix — see the manifest for exactly which")
        log("Destination name conflicts: " + "; ".join(parts) + ".")
    if progress_cb:
        progress_cb({"phase": "copy", "copied": copied + parked, "total": total,
                     "done": True, "copy_histogram": _chist(),
                     "dates_written": dates_written})
    result = {"copied": copied, "parked_large_videos": parked,
              "skipped_near_dup": skipped_near_dup,
              "manually_excluded": manually_excluded, "errors": errors,
              "dates_written": dates_written,
              "date_write_failures": date_write_failures,
              "json_meta_written": meta_written,
              "json_meta_failures": meta_write_failures,
              "sidecars_copied": sidecars_copied,
              "renamed_collisions": renamed_collisions,
              "already_present": already_present,
              "copied_bytes": copied_bytes, "manifest": str(manifest_path)}
    if cancelled:
        result["cancelled"] = True
    return result
