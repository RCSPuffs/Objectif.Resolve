"""
Objectif.Resolve - local GUI server.
Resolve decades of scattered, copied, and duplicated photos into one
organized directory structure.

Run with:  python app.py
Then open: http://127.0.0.1:5151

Everything runs locally. Nothing is uploaded anywhere. Your original files
are never modified or deleted - this tool only ever COPIES into the output
folder you choose. "Duplicates" are only flagged so they aren't re-copied.
"""
import io
import json
import shutil
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from pathlib import Path

import subprocess
import sys

from flask import Flask, render_template, request, jsonify, send_file, abort, redirect

from logic.database import (get_db, add_source_dir, get_source_dirs, counts,
                            set_state, get_state, library_stats, date_histogram,
                            review_counts, PIPELINE_STEPS, STEP_LABELS,
                            reset_preview, reset_from_step, reset_verify_edits)
from logic.indexer import index_directories
from logic.dedupe import run_exact_dedupe, run_near_dup_scan
from logic.metadata import resolve_dates
from logic.copier import run_copy
from logic.thumbs import (build_thumbnails, cache_info, thumb_path,
                          THUMB_SIZES)
from logic import tools_bootstrap
from logic.tools_bootstrap import add_tools_to_path, start_install

VERSION = "0.9.13"

# Windows consoles often default to a legacy codepage that can't print the
# ✓/⚠/⬇ characters used in the log — reconfigure stdout/stderr so a log line
# can never crash on an emoji (unprintable characters degrade to '?').
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

APP_DIR = Path(__file__).parent
PROJECTS_DIR = APP_DIR / "projects"
DEFAULT_PROJECT = "Default"

app = Flask(__name__)


@app.before_request
def _local_only_guard():
    """The server binds to 127.0.0.1, but a malicious web page in the same
    browser can still fire requests at localhost (DNS rebinding / cross-site
    POSTs). Two cheap checks close that off: the Host header must actually be
    this app, and browser-flagged cross-site requests are rejected."""
    host = (request.host or "").split(":")[0].lower()
    if host not in ("127.0.0.1", "localhost", "[::1]", "::1"):
        abort(403)
    sec = request.headers.get("Sec-Fetch-Site")
    if sec and sec not in ("same-origin", "none"):
        abort(403)


# --- projects (separate databases for separate photo batches) ---------------
# Each project is its own folder under projects/<name>/ holding its own
# organizer.db (+ WAL files), Thumbnails cache, and run.log. Switching
# projects just repoints the module-level DB_PATH / THUMB_DIR / LOG_PATH
# globals below — every route already reads those fresh on each request.

def _safe_project_slug(name: str) -> str:
    slug = "".join(c if (c.isalnum() or c in " _-") else "_" for c in name).strip()
    return slug or "Project"


def _project_dir(name: str) -> Path:
    return PROJECTS_DIR / _safe_project_slug(name)


def _project_paths(name: str) -> dict:
    d = _project_dir(name)
    return {"dir": d, "db": str(d / "organizer.db"),
            "thumbs": str(d / "Thumbnails"), "log": str(d / "run.log")}


def _migrate_legacy_layout():
    """One-time upgrade: pre-0.9.9.1 installs kept a single organizer.db (and
    Thumbnails/) next to app.py. If that layout is found and no projects/
    folder exists yet, move it into projects/Default/ so existing work
    becomes the first project instead of silently vanishing."""
    legacy_db = APP_DIR / "organizer.db"
    if not legacy_db.exists() or PROJECTS_DIR.exists():
        return
    target = _project_dir(DEFAULT_PROJECT)
    target.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        src = APP_DIR / f"organizer.db{suffix}"
        if src.exists():
            shutil.move(str(src), str(target / f"organizer.db{suffix}"))
    legacy_thumbs = APP_DIR / "Thumbnails"
    if legacy_thumbs.exists():
        shutil.move(str(legacy_thumbs), str(target / "Thumbnails"))


def list_projects() -> list:
    """Every project with an organizer.db, most-recently-active first."""
    if not PROJECTS_DIR.exists():
        return []
    out = []
    for d in PROJECTS_DIR.iterdir():
        db = d / "organizer.db"
        if d.is_dir() and db.exists():
            out.append({"name": d.name, "db_path": str(db), "mtime": db.stat().st_mtime})
    out.sort(key=lambda p: -p["mtime"])
    return out


_migrate_legacy_layout()
CURRENT_PROJECT = DEFAULT_PROJECT
_paths = _project_paths(CURRENT_PROJECT)
_paths["dir"].mkdir(parents=True, exist_ok=True)
DB_PATH = _paths["db"]
THUMB_DIR = _paths["thumbs"]
LOG_PATH = _paths["log"]


def _switch_project(name: str):
    """Point the whole app at a different project. Caller must already have
    confirmed no job is running."""
    global DB_PATH, THUMB_DIR, LOG_PATH, CURRENT_PROJECT
    paths = _project_paths(name)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    DB_PATH, THUMB_DIR, LOG_PATH = paths["db"], paths["thumbs"], paths["log"]
    CURRENT_PROJECT = name
    get_db(DB_PATH)          # ensure schema exists for a brand-new project
    _job_log.clear()         # live console is per-project; full history is in LOG_PATH
    _log(f"📁 Switched to project '{name}'.")

PHASE_FUNCS = {
    "index": index_directories,
    "exact_dedupe": run_exact_dedupe,
    "dates": resolve_dates,
    "near_dup": run_near_dup_scan,
    "copy": run_copy,
    "thumbs": build_thumbnails,
}
AUTO_SEQUENCE = ["index", "exact_dedupe", "dates", "near_dup"]  # copy stays manual
ALL_PHASES = AUTO_SEQUENCE + ["copy", "thumbs"]

# --- background job plumbing ------------------------------------------------
_job_state = {"running": False, "phase": None, "progress": {},
              "result": None, "error": None,
              "auto": False, "auto_index": 0, "auto_total": 0}
# Live scrollback shown in the console panel — generous, so a big run doesn't
# roll history off the visible buffer. The COMPLETE record isn't bounded by
# this at all: every line is also appended to the project's run.log on disk
# (see _log below), which is the real "keep everything that's happened" copy.
_job_log = deque(maxlen=5000)
_cancel_event = threading.Event()


def _log(msg: str):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    _job_log.append(line)
    print(line, flush=True)     # cmd window mirror
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _progress_cb(info: dict):
    _job_state["progress"] = info


def _workers():
    try:
        return max(1, min(32, int(get_state(DB_PATH, "workers", "8"))))
    except (TypeError, ValueError):
        return 8


def _video_limit():
    try:
        return float(get_state(DB_PATH, "video_hash_limit_gb", "0"))
    except (TypeError, ValueError):
        return 0.0


def _stamp_sources() -> list:
    """Which assigned-date sources get embedded into copies. Stored as a
    comma-separated list; default = all of them (v0.9.2 behavior)."""
    raw = get_state(DB_PATH, "stamp_sources")
    if raw is None:
        return ["json", "filename", "filesystem", "manual"]
    return [s for s in raw.split(",") if s]


def _near_dup_threshold():
    try:
        return int(get_state(DB_PATH, "near_dup_threshold", "8"))
    except (TypeError, ValueError):
        return 8


def _phase_kwargs(phase: str) -> dict:
    if phase == "index":
        return {"db_path": DB_PATH, "directories": get_source_dirs(DB_PATH)}
    if phase == "exact_dedupe":
        return {"db_path": DB_PATH, "max_workers": _workers(),
                "video_limit_gb": _video_limit()}
    if phase == "dates":
        return {"db_path": DB_PATH, "max_workers": _workers(),
                "exiftool_path": get_state(DB_PATH, "exiftool_path") or None}
    if phase == "near_dup":
        return {"db_path": DB_PATH, "max_workers": _workers(),
                "max_hamming_distance": _near_dup_threshold()}
    if phase == "copy":
        return {"db_path": DB_PATH,
                "output_dir": get_state(DB_PATH, "output_dir", ""),
                "exiftool_path": get_state(DB_PATH, "exiftool_path") or None,
                "stamp_sources": _stamp_sources(),
                "json_full_meta": get_state(DB_PATH, "json_full_meta", "0") == "1",
                "copy_sidecars": get_state(DB_PATH, "copy_sidecars", "0") == "1"}
    if phase == "thumbs":
        return {"db_path": DB_PATH, "thumb_dir": THUMB_DIR,
                "max_workers": _workers()}
    raise ValueError(phase)


def _pre_phase(phase: str):
    """Housekeeping that must happen just before a phase runs."""
    if phase == "dates":
        # Retire macOS '._*' AppleDouble stubs that older versions indexed -
        # junk metadata files, not photos, and known exiftool-stallers.
        conn = get_db(DB_PATH)
        conn.execute(
            "UPDATE files SET status='error', error='AppleDouble stub (._*) - skipped' "
            "WHERE status IN ('unique','indexed') "
            "AND (path LIKE '%/._%' OR path LIKE '%' || x'5C' || '._%')"
        )
        conn.commit()


def _start(phases: list, first_phase_extra: dict = None):
    """Run one or more phases sequentially in a background thread. Every
    successful (non-cancelled) phase records a completion timestamp and its
    result metrics, which persist across restarts. Interrupted phases (stop
    button, error, or the app being closed mid-run) are flagged in the
    database so the UI can offer a Resume button.

    Returns (started: bool, error: str|None)."""
    if _job_state["running"]:
        return False, ("A job is still running (or winding down after a stop). "
                       "Wait for the banner to clear, then try again.")
    is_auto = len(phases) > 1
    _job_state.update(running=True, phase=phases[0], progress={}, result=None,
                      error=None, auto=is_auto, auto_index=1,
                      auto_total=len(phases))
    _cancel_event.clear()
    if is_auto:
        set_state(DB_PATH, "auto_pending", json.dumps(phases))

    def worker():
        try:
            for i, phase in enumerate(phases):
                if _cancel_event.is_set():
                    _log("⏹ Auto run stopped before " + phase + ".")
                    break
                _job_state.update(phase=phase, auto_index=i + 1, progress={})
                tag = f" (auto {i + 1}/{len(phases)})" if is_auto else ""
                _log(f"▶ Starting: {phase}{tag}")
                # Crash marker: if the app dies mid-phase this key survives,
                # and the next launch flags the phase as resumable.
                set_state(DB_PATH, "active_phase", phase)
                _pre_phase(phase)
                kwargs = _phase_kwargs(phase)
                if first_phase_extra and i == 0:
                    kwargs.update(first_phase_extra)
                t0 = time.time()
                result = PHASE_FUNCS[phase](progress_cb=_progress_cb, log_cb=_log,
                                            cancel_event=_cancel_event, **kwargs)
                result = dict(result or {})
                result["elapsed_s"] = round(time.time() - t0, 1)
                _job_state["result"] = result
                set_state(DB_PATH, "active_phase", "")
                if result.get("cancelled"):
                    set_state(DB_PATH, f"interrupted_{phase}", "1")
                    if is_auto:  # remember what's left, current phase included
                        set_state(DB_PATH, "auto_pending", json.dumps(phases[i:]))
                    _log(f"⏹ {phase} stopped — progress saved; use Resume to continue.")
                    break
                set_state(DB_PATH, f"interrupted_{phase}", "")
                set_state(DB_PATH, f"done_{phase}",
                          datetime.now().isoformat(timespec="seconds"))
                set_state(DB_PATH, f"result_{phase}", json.dumps(result))
                if is_auto:
                    set_state(DB_PATH, "auto_pending", json.dumps(phases[i + 1:]))
                else:
                    # A solo run that finished also clears it from any pending
                    # auto sequence it was the next step of.
                    try:
                        pending = json.loads(get_state(DB_PATH, "auto_pending") or "[]")
                    except ValueError:
                        pending = []
                    if pending and pending[0] == phase:
                        set_state(DB_PATH, "auto_pending", json.dumps(pending[1:]))
                _log(f"✔ Finished: {phase} in {result['elapsed_s']}s")
            else:
                if is_auto:
                    set_state(DB_PATH, "auto_pending", "")
                    _log("★ Auto run complete — review dates and near-duplicate "
                         "groups, then run the copy step when you're ready.")
        except Exception as e:
            _job_state["error"] = str(e)
            set_state(DB_PATH, f"interrupted_{_job_state['phase']}", "1")
            set_state(DB_PATH, "active_phase", "")
            _log(f"✖ ERROR in {_job_state['phase']}: {e}")
        finally:
            _job_state["running"] = False
            _job_state["auto"] = False

    threading.Thread(target=worker, daemon=True).start()
    return True, None


def _startup_recovery():
    """If a previous session was killed while a phase was running, the
    'active_phase' marker survives in the DB. Flag that phase as interrupted
    so the UI shows a Resume button instead of pretending nothing happened."""
    stale = get_state(DB_PATH, "active_phase")
    if stale:
        set_state(DB_PATH, f"interrupted_{stale}", "1")
        set_state(DB_PATH, "active_phase", "")
        _log(f"⚠ Last session ended while '{stale}' was still running. "
             f"All progress up to that point is saved — press Resume on that "
             f"step (or Resume Auto Run) to continue.")


def _auto_pending() -> list:
    try:
        pending = json.loads(get_state(DB_PATH, "auto_pending") or "[]")
    except ValueError:
        return []
    return [p for p in pending if p in AUTO_SEQUENCE]


def _phases_info() -> dict:
    out = {}
    for ph in ALL_PHASES:
        raw = get_state(DB_PATH, f"result_{ph}")
        out[ph] = {
            "done_at": get_state(DB_PATH, f"done_{ph}") or None,
            "last_result": json.loads(raw) if raw else None,
            "interrupted": bool(get_state(DB_PATH, f"interrupted_{ph}")),
        }
    return out


# --- pages ------------------------------------------------------------------

@app.route("/")
def home():
    get_db(DB_PATH)
    return render_template(
        "index.html",
        source_dirs=get_source_dirs(DB_PATH),
        counts=counts(DB_PATH),
        stats=library_stats(DB_PATH),
        review=review_counts(DB_PATH),
        breakdown=_copy_breakdown(get_db(DB_PATH)),
        json_full_meta=get_state(DB_PATH, "json_full_meta", "0") == "1",
        copy_sidecars=get_state(DB_PATH, "copy_sidecars", "0") == "1",
        output_dir=get_state(DB_PATH, "output_dir", ""),
        workers=_workers(),
        video_limit=_video_limit(),
        stamp_sources=_stamp_sources(),
        version=VERSION,
        project=CURRENT_PROJECT,
    )


@app.route("/help")
def help_page():
    # The full guide — everything the main interface only summarizes.
    return render_template("help.html", version=VERSION)


@app.route("/review")
def review():
    # The single review screen split into two dedicated pages in v0.9.
    return redirect("/review/dates")


_DATE_POOL = "status='unique' AND date_confidence IN ('low','medium')"


@app.route("/review/dates")
def review_dates():
    conn = get_db(DB_PATH)
    per = max(50, min(int(request.args.get("per", 500)), 5000))
    page = max(1, int(request.args.get("page", 1)))
    conf = request.args.get("conf", "all")           # all | medium | low
    hide_done = request.args.get("hide_done", "0") == "1"

    where = _DATE_POOL
    if conf in ("medium", "low"):
        where += f" AND date_confidence='{conf}'"
    if hide_done:
        where += " AND date_reviewed=0"

    total = conn.execute(f"SELECT COUNT(*) n FROM files WHERE {where}").fetchone()["n"]
    pages = max(1, (total + per - 1) // per)
    page = min(page, pages)
    rows = conn.execute(
        f"SELECT id, path, ext, category, resolved_date, date_source, "
        f"date_confidence, date_reviewed FROM files WHERE {where} "
        # Filename-guessed dates (medium) first, then filesystem fallbacks (low),
        # so shift-click ranges stay homogeneous.
        "ORDER BY CASE date_confidence WHEN 'medium' THEN 0 ELSE 1 END, path "
        "LIMIT ? OFFSET ?", (per, (page - 1) * per)
    ).fetchall()

    return render_template(
        "review_dates.html", rows=rows, rc=review_counts(DB_PATH),
        page=page, pages=pages, per=per, conf=conf, hide_done=hide_done,
        filtered_total=total, version=VERSION,
    )


def _sorted_dup_groups(conn):
    """All near-dup groups sorted smallest-first, with stable display ordinals.

    Returns a list of dicts: {ordinal, group_id, n, undecided}.
    Ordinals are assigned over the FULL sorted list (before any hide/paging
    filters), so 'group 17' means the same thing on every visit and in
    range operations.
    """
    rows = conn.execute(
        "SELECT near_dup_group AS gid, COUNT(*) AS n, "
        "SUM(CASE WHEN near_dup_decision IS NULL THEN 1 ELSE 0 END) AS undecided, "
        "MAX(r.gid IS NOT NULL) AS reviewed "
        "FROM files LEFT JOIN nd_reviewed r ON r.gid = near_dup_group "
        "WHERE near_dup_group IS NOT NULL "
        "GROUP BY near_dup_group ORDER BY n ASC, near_dup_group ASC"
    ).fetchall()
    return [{"ordinal": i + 1, "gid": r["gid"], "n": r["n"],
             "undecided": r["undecided"], "reviewed": bool(r["reviewed"])}
            for i, r in enumerate(rows)]


@app.route("/review/dups")
def review_dups():
    conn = get_db(DB_PATH)
    per = max(20, min(int(request.args.get("per", 100)), 500))
    page = max(1, int(request.args.get("page", 1)))
    hide_done = request.args.get("hide_done", "0") == "1"

    all_groups = _sorted_dup_groups(conn)
    visible = [g for g in all_groups if not (hide_done and g["reviewed"])]
    pages = max(1, (len(visible) + per - 1) // per)
    page = min(page, pages)
    page_groups = visible[(page - 1) * per: page * per]

    members = {}
    if page_groups:
        placeholders = ",".join("?" * len(page_groups))
        rows = conn.execute(
            f"SELECT id, path, size, near_dup_group, near_dup_decision, "
            f"resolved_date, category FROM files "
            f"WHERE near_dup_group IN ({placeholders}) "
            "ORDER BY near_dup_group, size DESC, path",   # biggest first, always
            [g["gid"] for g in page_groups],
        ).fetchall()
        for r in rows:
            members.setdefault(r["near_dup_group"], []).append(r)

    return render_template(
        "review_dups.html", groups=page_groups, members=members,
        rc=review_counts(DB_PATH), page=page, pages=pages, per=per,
        hide_done=hide_done, total_groups=len(all_groups),
        visible_groups=len(visible), version=VERSION,
    )


# --- projects -----------------------------------------------------------------

@app.route("/api/projects")
def api_projects_list():
    projects = []
    for p in list_projects():
        try:
            n = counts(p["db_path"]).get("total", 0)
        except Exception:
            n = None
        projects.append({
            "name": p["name"], "files": n, "current": p["name"] == CURRENT_PROJECT,
            "modified": datetime.fromtimestamp(p["mtime"]).isoformat(timespec="seconds"),
        })
    return jsonify({"current": CURRENT_PROJECT, "projects": projects})


@app.route("/api/projects/create", methods=["POST"])
def api_projects_create():
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before creating a project."}), 409
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not name:
        return jsonify({"error": "Project name required."}), 400
    if _project_dir(name).exists():
        return jsonify({"error": f"A project named '{name}' already exists."}), 400
    _switch_project(name)
    return jsonify({"ok": True, "current": CURRENT_PROJECT})


@app.route("/api/projects/switch", methods=["POST"])
def api_projects_switch():
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before switching projects."}), 409
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not _project_dir(name).exists():
        return jsonify({"error": f"No project named '{name}'."}), 404
    _switch_project(name)
    return jsonify({"ok": True, "current": CURRENT_PROJECT})


@app.route("/api/projects/rename", methods=["POST"])
def api_projects_rename():
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before renaming a project."}), 409
    body = request.get_json(silent=True) or {}
    old, new = (body.get("old") or "").strip(), (body.get("new") or "").strip()
    if not old or not new:
        return jsonify({"error": "Both names required."}), 400
    old_dir, new_dir = _project_dir(old), _project_dir(new)
    if not old_dir.exists():
        return jsonify({"error": f"No project named '{old}'."}), 404
    if new_dir.exists():
        return jsonify({"error": f"A project named '{new}' already exists."}), 400
    old_dir.rename(new_dir)
    if CURRENT_PROJECT == old:
        _switch_project(new)
    return jsonify({"ok": True, "current": CURRENT_PROJECT})


@app.route("/api/projects/delete", methods=["POST"])
def api_projects_delete():
    """Deletes only this project's tracking database/thumbnails/log — never
    touches source photos or anything already copied to an output folder,
    since neither ever lives inside the projects/ folder."""
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before deleting a project."}), 409
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if name == CURRENT_PROJECT:
        return jsonify({"error": "Switch to a different project before deleting this one."}), 400
    d = _project_dir(name)
    if not d.exists():
        return jsonify({"error": f"No project named '{name}'."}), 404
    shutil.rmtree(d)
    return jsonify({"ok": True})


@app.route("/api/projects/import", methods=["POST"])
def api_projects_import():
    """Restore a previously-saved DB snapshot (or any organizer.db) as a new
    project, alongside — not instead of — whatever's currently open."""
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before importing a project."}), 409
    body = request.get_json(silent=True) or {}
    src = (body.get("path") or "").strip()
    if not src or not Path(src).is_file():
        return jsonify({"error": "That database file wasn't found."}), 400
    name = (body.get("name") or "").strip() or Path(src).stem
    if _project_dir(name).exists():
        return jsonify({"error": f"A project named '{name}' already exists."}), 400
    d = _project_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, d / "organizer.db")
    return jsonify({"ok": True, "name": name})


@app.route("/api/db/snapshot", methods=["POST"])
def api_db_snapshot():
    """Copy a consistent point-in-time snapshot of the CURRENT project's
    database to a folder — defaults to the copy step's output folder so a
    restore point travels with the organized library, but any folder works.
    Read-only: the live database is untouched, just checkpointed and copied."""
    body = request.get_json(silent=True) or {}
    dest_dir = (body.get("dir") or get_state(DB_PATH, "output_dir", "")).strip()
    if not dest_dir:
        return jsonify({"error": "No destination folder given (and no output "
                        "folder set yet — pass one, or set an output folder first)."}), 400
    try:
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        conn = get_db(DB_PATH)
        conn.execute("PRAGMA wal_checkpoint(FULL)")  # fold the WAL in before copying
        snap_path = dest / f"organizer_{_safe_project_slug(CURRENT_PROJECT)}_{datetime.now():%Y%m%d_%H%M%S}.db"
        shutil.copy2(DB_PATH, snap_path)
    except OSError as e:
        return jsonify({"error": str(e)}), 500
    _log(f"💾 Saved a database snapshot to {snap_path}")
    return jsonify({"ok": True, "path": str(snap_path)})


@app.route("/api/log/download")
def api_log_download():
    if not Path(LOG_PATH).exists():
        return jsonify({"error": "No log file yet for this project."}), 404
    return send_file(LOG_PATH, as_attachment=True,
                     download_name=f"objectif_resolve_{_safe_project_slug(CURRENT_PROJECT)}.log")


@app.route("/api/tools/status")
def api_tools_status():
    """Live per-tool state: on PATH, downloading (with %), installed, or
    failed (with the error) — plus whether auto-install is available here."""
    st = tools_bootstrap.status()
    # A PATH check is authoritative over any stale bootstrap state.
    for exe in ("exiftool", "ffmpeg"):
        path = shutil.which(exe)
        if path and st[exe]["state"] not in ("downloading",):
            st[exe].update(state=st[exe]["state"]
                           if st[exe]["state"] == "installed" else "found",
                           path=path)
    return jsonify(st)


@app.route("/api/tools/install", methods=["POST"])
def api_tools_install():
    """Re-run the tool download (the pills' Retry action). No-op with a 409
    if a download pass is already in flight."""
    if not start_install(APP_DIR, _log):
        return jsonify({"error": "A tool download is already running."}), 409
    _log("⟳ Tool download requested from the interface…")
    return jsonify({"ok": True})


# --- resetting pipeline steps -------------------------------------------------

@app.route("/api/reset/preview")
def api_reset_preview():
    step = request.args.get("step", "")
    if step not in PIPELINE_STEPS:
        return jsonify({"error": "unknown step"}), 400
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before resetting."}), 409
    out = reset_preview(DB_PATH, step)
    out["labels"] = {s: STEP_LABELS[s] for s in out["affected_steps"]}
    return jsonify(out)


@app.route("/api/reset", methods=["POST"])
def api_reset_step():
    body = request.get_json(silent=True) or {}
    step = body.get("step", "")
    if step not in PIPELINE_STEPS:
        return jsonify({"error": "unknown step"}), 400
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before resetting."}), 409
    if not body.get("confirm"):
        return jsonify({"error": "confirmation required"}), 400
    reset_from_step(DB_PATH, step)
    affected = ", ".join(STEP_LABELS[s] for s in PIPELINE_STEPS[PIPELINE_STEPS.index(step):])
    _log(f"↺ Reset: {affected}. Nothing on disk was touched — only the tracking database.")
    return jsonify({"ok": True})


@app.route("/api/verify/reset_edits", methods=["POST"])
def api_verify_reset_edits():
    """Undo every manual Verify-tree edit (excludes + promotions) without
    resetting any computed pipeline data."""
    if _job_state["running"]:
        return jsonify({"error": "A job is running — stop it before resetting."}), 409
    result = reset_verify_edits(DB_PATH)
    _log(f"↺ Verify tree: restored {result['restored_excludes']:,} excluded file(s) "
         f"and {result['restored_promotions']:,} promotion(s) to their computed state.")
    return jsonify({"ok": True, **result})


# --- settings & directories ---------------------------------------------------

@app.route("/api/directories/add", methods=["POST"])
def api_add_directories():
    dirs = [d.strip() for d in request.json.get("directories", "").splitlines() if d.strip()]
    added = []
    for d in dirs:
        p = Path(d)
        if p.exists() and p.is_dir():
            add_source_dir(DB_PATH, str(p))
            added.append(str(p))
    if added:
        # New sources invalidate the "indexing complete" state.
        set_state(DB_PATH, "done_index", "")
    return jsonify({"added": added, "all": get_source_dirs(DB_PATH)})


@app.route("/api/settings/workers", methods=["POST"])
def api_set_workers():
    n = request.json.get("workers", 8)
    set_state(DB_PATH, "workers", str(int(n)))
    return jsonify({"workers": _workers()})


@app.route("/api/settings/stamp_sources", methods=["POST"])
def api_set_stamp_sources():
    body = request.get_json(silent=True) or {}
    allowed = {"json", "filename", "filesystem", "manual"}
    sources = [s for s in body.get("sources", []) if s in allowed]
    set_state(DB_PATH, "stamp_sources", ",".join(sources))
    return jsonify({"ok": True, "sources": sources})


@app.route("/api/settings/copy_opts", methods=["POST"])
def api_set_copy_opts():
    """The two Takeout-sidecar extras for the copy step."""
    body = request.get_json(silent=True) or {}
    if "json_full_meta" in body:
        set_state(DB_PATH, "json_full_meta", "1" if body["json_full_meta"] else "0")
    if "copy_sidecars" in body:
        set_state(DB_PATH, "copy_sidecars", "1" if body["copy_sidecars"] else "0")
    return jsonify({"ok": True})


@app.route("/api/settings/video_limit", methods=["POST"])
def api_set_video_limit():
    gb = request.json.get("gb", 0)
    try:
        set_state(DB_PATH, "video_hash_limit_gb", str(max(0.0, float(gb))))
    except (TypeError, ValueError):
        pass
    return jsonify({"gb": _video_limit()})


# --- phase starters -----------------------------------------------------------

def _start_response(phases, extra=None):
    started, err = _start(phases, extra)
    if not started:
        return jsonify({"started": False, "error": err}), 409
    return jsonify({"started": True})


@app.route("/api/auto/start", methods=["POST"])
def api_auto_start():
    if not get_source_dirs(DB_PATH):
        return jsonify({"started": False, "error": "Add source directories first."}), 400
    body = request.get_json(silent=True) or {}
    phases = AUTO_SEQUENCE
    if body.get("resume"):
        pending = _auto_pending()
        if pending:
            phases = pending
    return _start_response(phases)


@app.route("/api/index/start", methods=["POST"])
def api_index_start():
    if not get_source_dirs(DB_PATH):
        return jsonify({"started": False, "error": "No source directories added yet."}), 400
    return _start_response(["index"])


@app.route("/api/dedupe/start", methods=["POST"])
def api_dedupe_start():
    return _start_response(["exact_dedupe"])


@app.route("/api/dates/start", methods=["POST"])
def api_dates_start():
    body = request.get_json(silent=True) or {}
    if body.get("exiftool_path"):
        set_state(DB_PATH, "exiftool_path", body["exiftool_path"])
    return _start_response(["dates"])


@app.route("/api/near_dup/start", methods=["POST"])
def api_near_dup_start():
    body = request.get_json(silent=True) or {}
    if "threshold" in body:
        try:
            set_state(DB_PATH, "near_dup_threshold", str(int(body["threshold"])))
        except (TypeError, ValueError):
            pass
    return _start_response(["near_dup"])


@app.route("/api/copy/start", methods=["POST"])
def api_copy_start():
    body = request.get_json(silent=True) or {}
    # Resume can omit the field; fall back to the saved output directory.
    output_dir = (body.get("output_dir") or "").strip() or get_state(DB_PATH, "output_dir", "")
    if not output_dir:
        return jsonify({"started": False, "error": "Output directory required."}), 400
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    set_state(DB_PATH, "output_dir", output_dir)
    return _start_response(["copy"])


@app.route("/api/job/cancel", methods=["POST"])
def api_job_cancel():
    if _job_state["running"]:
        _cancel_event.set()
        _log("⏹ Stop requested — finishing in-flight files and saving progress…")
    return jsonify({"ok": True})


@app.route("/api/status")
def api_status():
    return jsonify({
        "running": _job_state["running"],
        "phase": _job_state["phase"],
        "progress": _job_state["progress"],
        "result": _job_state["result"],
        "error": _job_state["error"],
        "auto": _job_state["auto"],
        "auto_index": _job_state["auto_index"],
        "auto_total": _job_state["auto_total"],
        "counts": counts(DB_PATH),
        "stats": library_stats(DB_PATH),
        "review": review_counts(DB_PATH),
        "phases": _phases_info(),
        "auto_pending": _auto_pending(),
        "log": list(_job_log),
        "tools": tools_bootstrap.status(),
        "version": VERSION,
        "project": CURRENT_PROJECT,
    })


@app.route("/api/date_histogram")
def api_date_histogram():
    return jsonify(date_histogram(DB_PATH))


@app.route("/api/panels")
def api_panels():
    """Persistent state for the live panels, rebuilt from the database.

    The per-file-type grids and the sidebar hashed/copied columns used to
    exist only while their phase was streaming progress events — reloading
    the page (or visiting the review screens) lost them. Everything they
    show is derivable from the DB, so this endpoint recomputes it on page
    load. Re-running a phase naturally updates these numbers.
    """
    conn = get_db(DB_PATH)

    def by_ext(where):
        return {r["ext"]: r["n"] for r in conn.execute(
            f"SELECT ext, COUNT(*) n FROM files WHERE {where} GROUP BY ext")}

    scan = {r["ym"]: r["n"] for r in conn.execute(
        "SELECT COALESCE(substr(resolved_date,1,7),'Unsorted') ym, COUNT(*) n "
        "FROM files WHERE status='unique' AND category='photo' "
        "AND phash IS NOT NULL GROUP BY ym")}

    copy_hist = {"photo": {}, "video": {}}
    for r in conn.execute(
        "SELECT category, COALESCE(substr(resolved_date,1,7),'Unsorted') ym, "
        "COUNT(*) n FROM files WHERE copied=1 GROUP BY category, ym"):
        if r["category"] in copy_hist:
            copy_hist[r["category"]][r["ym"]] = r["n"]

    try:
        ignored = json.loads(get_state(DB_PATH, "ignored_exts") or "{}")
    except ValueError:
        ignored = {}

    return jsonify({
        "ext_index": by_ext("status != 'error'"),
        "ignored": ignored,
        "hash_quick": by_ext("partial_hash IS NOT NULL"),
        "hash_full": by_ext("full_hash IS NOT NULL"),
        "scan_histogram": scan,
        "copy_histogram": copy_hist,
    })


# --- review decisions -------------------------------------------------------

@app.route("/api/review/date", methods=["POST"])
def api_review_date():
    data = request.json
    conn = get_db(DB_PATH)
    conn.execute(
        # Confidence is left untouched so the file stays in the review pool
        # and the done/total counters stay honest.
        "UPDATE files SET resolved_date=?, date_source='manual', date_reviewed=1 "
        "WHERE id=?",
        (data["date"], data["id"]),
    )
    conn.commit()
    return jsonify({"ok": True, "review": review_counts(DB_PATH)})


@app.route("/api/review/dates/accept", methods=["POST"])
def api_review_dates_accept():
    """Bulk-accept the proposed date for a set of files (range selection)."""
    ids = [int(i) for i in (request.get_json(silent=True) or {}).get("ids", [])]
    if not ids:
        return jsonify({"error": "no ids"}), 400
    conn = get_db(DB_PATH)
    for chunk_start in range(0, len(ids), 900):        # SQLite variable limit
        chunk = ids[chunk_start:chunk_start + 900]
        conn.execute(
            f"UPDATE files SET date_reviewed=1 "
            f"WHERE id IN ({','.join('?' * len(chunk))})", chunk)
    conn.commit()
    return jsonify({"ok": True, "accepted": len(ids),
                    "review": review_counts(DB_PATH)})


@app.route("/api/review/near_dup", methods=["POST"])
def api_review_near_dup():
    data = request.json
    conn = get_db(DB_PATH)
    ids = []
    for file_id, decision in data.get("decisions", {}).items():
        conn.execute(
            "UPDATE files SET near_dup_decision=? WHERE id=?", (decision, int(file_id))
        )
        ids.append(int(file_id))
    # Touching a group's checkboxes IS reviewing it — mark it decided.
    if ids:
        conn.execute(
            f"INSERT OR IGNORE INTO nd_reviewed(gid) "
            f"SELECT DISTINCT near_dup_group FROM files "
            f"WHERE id IN ({','.join('?' * len(ids))}) "
            f"AND near_dup_group IS NOT NULL", ids)
    conn.commit()
    return jsonify({"ok": True, "review": review_counts(DB_PATH)})


@app.route("/api/review/dups/mark", methods=["POST"])
def api_review_dups_mark():
    """Mark groups decided (or undo that) WITHOUT changing any keep/skip —
    the 'I've been through these, here's where I left off' bookmark.

    Targets: {"group_ids": [...]} or {"range": {"from": 1, "to": 310}}
    (display ordinals, same ordering as the page). {"decided": true|false}.
    """
    body = request.get_json(silent=True) or {}
    decided = bool(body.get("decided", True))
    conn = get_db(DB_PATH)
    if "range" in body:
        lo = int(body["range"].get("from", 0))
        hi = int(body["range"].get("to", 0))
        if lo < 1 or hi < lo:
            return jsonify({"error": "bad range"}), 400
        gids = [g["gid"] for g in _sorted_dup_groups(conn)
                if lo <= g["ordinal"] <= hi]
    else:
        gids = [int(g) for g in body.get("group_ids", [])]
    if not gids:
        return jsonify({"error": "no groups matched"}), 400
    for gid in gids:
        if decided:
            conn.execute("INSERT OR IGNORE INTO nd_reviewed(gid) VALUES (?)", (gid,))
        else:
            conn.execute("DELETE FROM nd_reviewed WHERE gid=?", (gid,))
    conn.commit()
    return jsonify({"ok": True, "groups": len(gids),
                    "review": review_counts(DB_PATH)})


@app.route("/api/review/dups/apply", methods=["POST"])
def api_review_dups_apply():
    """Apply keep_biggest / keep_two / keep_all to many groups at once.

    Targets come either as explicit group ids ({"group_ids": [...]}) or as a
    display-ordinal range ({"range": {"from": 1, "to": 310}}) over the same
    smallest-group-first ordering the page uses.
    """
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    if action not in ("keep_biggest", "keep_two", "keep_all"):
        return jsonify({"error": "unknown action"}), 400

    conn = get_db(DB_PATH)
    if "range" in body:
        lo = int(body["range"].get("from", 0))
        hi = int(body["range"].get("to", 0))
        if lo < 1 or hi < lo:
            return jsonify({"error": "bad range"}), 400
        gids = [g["gid"] for g in _sorted_dup_groups(conn)
                if lo <= g["ordinal"] <= hi]
    else:
        gids = [int(g) for g in body.get("group_ids", [])]
    if not gids:
        return jsonify({"error": "no groups matched"}), 400

    keep_n = {"keep_biggest": 1, "keep_two": 2}.get(action)   # None = keep all
    touched = 0
    for gid in gids:
        rows = conn.execute(
            "SELECT id FROM files WHERE near_dup_group=? "
            "ORDER BY size DESC, path", (gid,)
        ).fetchall()
        for i, r in enumerate(rows):
            decision = "keep" if (keep_n is None or i < keep_n) else "skip"
            conn.execute("UPDATE files SET near_dup_decision=? WHERE id=?",
                         (decision, r["id"]))
        # Applying a keep action to a group is deciding it.
        conn.execute("INSERT OR IGNORE INTO nd_reviewed(gid) VALUES (?)", (gid,))
        touched += 1
    conn.commit()
    return jsonify({"ok": True, "groups": touched,
                    "review": review_counts(DB_PATH)})


# --- date-source breakdown & browser (step 7) --------------------------------

# Every file that will be copied has exactly ONE date source, resolved by
# highest-confidence-wins: embedded EXIF > Takeout JSON sidecar > filename
# pattern > filesystem mtime; 'manual' overrides all (set in review), 'none'
# means no date was found (file lands in Unsorted).
DATE_SOURCES = ["exif", "json", "filename", "filesystem", "manual", "none"]


def _copy_breakdown(conn) -> dict:
    """Per-source counts over the files the copy step will write."""
    out = {s: {"pending": 0, "copied": 0} for s in DATE_SOURCES}
    for r in conn.execute(
        "SELECT COALESCE(NULLIF(date_source,''),'none') src, copied, COUNT(*) n "
        "FROM files WHERE status='unique' "
        "AND (near_dup_decision IS NULL OR near_dup_decision != 'skip') "
        "AND (manual_exclude IS NULL OR manual_exclude = 0) "
        "GROUP BY src, copied"
    ):
        src = r["src"] if r["src"] in out else "none"
        out[src]["copied" if r["copied"] else "pending"] += r["n"]
    return out


@app.route("/api/copy/breakdown")
def api_copy_breakdown():
    return jsonify(_copy_breakdown(get_db(DB_PATH)))


@app.route("/browse/source/<source>")
def browse_source(source):
    if source not in DATE_SOURCES:
        return redirect("/")
    return render_template("browse_source.html", source=source)


@app.route("/api/files/by_source")
def api_files_by_source():
    """Every will-copy file whose date came from one source — the drill-down
    behind the clickable counts on the copy step."""
    source = request.args.get("source", "none")
    cat = request.args.get("cat", "all")
    q = (request.args.get("q") or "").strip()
    try:
        per = min(1000, max(10, int(request.args.get("per", 200))))
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        per, page = 200, 1
    conn = get_db(DB_PATH)

    where = ["status='unique'",
             "(near_dup_decision IS NULL OR near_dup_decision != 'skip')",
             "(manual_exclude IS NULL OR manual_exclude = 0)"]
    params = []
    if source == "none":
        where.append("(date_source IS NULL OR date_source='' OR date_source='none')")
    else:
        where.append("date_source=?")
        params.append(source)
    if cat in ("photo", "video"):
        where.append("category=?")
        params.append(cat)
    if q:
        where.append("path LIKE ?")
        params.append(f"%{q}%")
    wsql = " AND ".join(where)

    total = conn.execute(f"SELECT COUNT(*) FROM files WHERE {wsql}",
                         params).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM files WHERE {wsql} "
        f"ORDER BY resolved_date IS NULL, resolved_date, path LIMIT ? OFFSET ?",
        [*params, per, (page - 1) * per]).fetchall()

    files = []
    for r in rows:
        e = _file_json(r)
        e["category"] = r["category"]
        e["confidence"] = r["date_confidence"]
        e["dest"] = _dest_preview(r)
        files.append(e)
    return jsonify({"files": files, "total": total, "page": page,
                    "pages": max(1, -(-total // per)), "per": per})


# --- verification tree (step 6) ---------------------------------------------

# Family key for a unique file: its near-dup group if it has one; the group of
# the canonical it was promoted from (duplicate_of survives promotion); else
# itself. Every source file rolls up to exactly one family.
_FAM_EXPR = (
    "CASE WHEN f.near_dup_group IS NOT NULL THEN 'g'||f.near_dup_group "
    "WHEN f.duplicate_of IS NOT NULL THEN "
    "  (SELECT CASE WHEN c.near_dup_group IS NOT NULL THEN 'g'||c.near_dup_group "
    "   ELSE 'u'||c.id END FROM files c WHERE c.id=f.duplicate_of) "
    "ELSE 'u'||f.id END"
)


def _file_json(r):
    p = Path(r["path"])
    return {"id": r["id"], "name": p.name, "dir": str(p.parent),
            "path": r["path"], "size": r["size"],
            "date": r["resolved_date"], "source": r["date_source"],
            "copied": bool(r["copied"])}


def _dest_preview(r):
    folder = "Photos" if r["category"] == "photo" else "Videos"
    if r["resolved_date"]:
        return f"{folder}/{r['resolved_date'][:4]}/{r['resolved_date'][5:7]}/{Path(r['path']).name}"
    return f"{folder}/Unsorted/{Path(r['path']).name}"


@app.route("/verify")
def verify():
    return render_template("verify.html")


@app.route("/api/verify/recon")
def api_verify_recon():
    """The accounting that has to balance: every indexed file of the category
    lands in exactly one bucket, and the buckets must sum to the total."""
    cat = request.args.get("cat", "photo")
    conn = get_db(DB_PATH)

    def n(sql, *a):
        return conn.execute(sql, a).fetchone()[0]

    total = n("SELECT COUNT(*) FROM files WHERE category=?", cat)
    will_copy = n("SELECT COUNT(*) FROM files WHERE category=? AND status='unique' "
                  "AND (near_dup_decision IS NULL OR near_dup_decision!='skip') "
                  "AND (manual_exclude IS NULL OR manual_exclude=0)", cat)
    nd_skips = n("SELECT COUNT(*) FROM files WHERE category=? AND status='unique' "
                 "AND near_dup_decision='skip'", cat)
    manual_excludes = n(
        "SELECT COUNT(*) FROM files WHERE category=? AND status='unique' "
        "AND manual_exclude=1 AND (near_dup_decision IS NULL OR near_dup_decision!='skip')", cat)
    exact = n("SELECT COUNT(*) FROM files WHERE category=? AND status='duplicate'", cat)
    errs = n("SELECT COUNT(*) FROM files WHERE category=? AND status='error'", cat)
    unproc = n("SELECT COUNT(*) FROM files WHERE category=? AND status='indexed'", cat)
    undecided = n("SELECT COUNT(*) FROM files WHERE category=? AND status='unique' "
                  "AND near_dup_group IS NOT NULL AND near_dup_decision IS NULL", cat)
    return jsonify({"total": total, "will_copy": will_copy, "nd_skips": nd_skips,
                    "manual_excludes": manual_excludes,
                    "exact_dups": exact, "errors": errs, "unprocessed": unproc,
                    "undecided": undecided,
                    "balances": total == will_copy + nd_skips + manual_excludes
                               + exact + errs + unproc})


@app.route("/api/verify/families")
def api_verify_families():
    """One 'family' per file (or near-dup group) that will be copied, with
    every source file that rolls up to it: the keeper(s) themselves, skipped
    near-dup members, and all byte-identical exact duplicates."""
    cat = request.args.get("cat", "photo")
    # sources filter: all | single | multi (legacy only_dups=1 -> multi)
    src_mode = request.args.get("sources")
    if src_mode not in ("all", "single", "multi"):
        src_mode = "multi" if request.args.get("only_dups", "1") == "1" else "all"
    q = (request.args.get("q") or "").strip()
    sort = request.args.get("sort", "sources")
    fam_filter = request.args.get("fam")  # refresh a single family in place
    try:
        per = min(1000, max(10, int(request.args.get("per", 100))))
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        per, page = 100, 1
    conn = get_db(DB_PATH)

    # Materialize the family assignment once per request. CTEs are re-evaluated
    # per reference in SQLite, which is quadratic at 90k rows; two indexed temp
    # tables keep every following step a single linear pass.
    conn.executescript("DROP TABLE IF EXISTS temp.vt_uniq; "
                       "DROP TABLE IF EXISTS temp.vt_fams;")
    conn.execute(
        f"CREATE TEMP TABLE vt_uniq AS "
        f"SELECT f.id, f.path, f.resolved_date, {_FAM_EXPR} fam "
        f"FROM files f WHERE f.status='unique' AND f.category=?", (cat,))
    conn.execute("CREATE INDEX temp.idx_vt_uniq_fam ON vt_uniq(fam)")
    conn.execute("CREATE INDEX temp.idx_vt_uniq_id ON vt_uniq(id)")
    conn.execute(
        "CREATE TEMP TABLE vt_fams AS "
        "SELECT u.fam, COUNT(*) members, MIN(u.id) first_id, "
        "MIN(u.resolved_date) fdate, 0 ndup "
        "FROM vt_uniq u GROUP BY u.fam")
    conn.execute("CREATE UNIQUE INDEX temp.idx_vt_fams_fam ON vt_fams(fam)")
    conn.execute(
        "UPDATE vt_fams SET ndup = COALESCE((SELECT COUNT(*) FROM files d "
        "JOIN vt_uniq u ON d.duplicate_of = u.id "
        "WHERE d.status='duplicate' AND u.fam = vt_fams.fam), 0)")

    src_clause = {"all": "1=1",
                  "single": "members + ndup = 1",
                  "multi": "members + ndup > 1"}[src_mode]
    where = [src_clause, "(:fam='' OR fam=:fam)"]
    params = {"fam": fam_filter or ""}
    if q:
        # One linear pass over uniques + one over duplicates; per-family EXISTS
        # with LIKE degrades badly at 90k rows.
        conn.execute("DROP TABLE IF EXISTS temp.vt_match")
        conn.execute(
            "CREATE TEMP TABLE vt_match AS "
            "SELECT DISTINCT fam FROM vt_uniq WHERE path LIKE :like "
            "UNION SELECT DISTINCT u.fam FROM files d "
            "JOIN vt_uniq u ON d.duplicate_of=u.id "
            "WHERE d.status='duplicate' AND d.path LIKE :like",
            {"like": f"%{q}%"})
        where.append("fam IN (SELECT fam FROM vt_match)")
    wsql = " AND ".join(where)

    total_fams = conn.execute(
        f"SELECT COUNT(*) FROM vt_fams WHERE {wsql}", params).fetchone()[0]
    order = {
        "sources":     "ORDER BY members + ndup DESC, first_id",
        "sources_asc": "ORDER BY members + ndup ASC, first_id",
        "id":          "ORDER BY first_id",
        # NULL dates always sink to the bottom so real dates stay scannable
        "date_asc":    "ORDER BY fdate IS NULL, fdate ASC, first_id",
        "date_desc":   "ORDER BY fdate IS NULL, fdate DESC, first_id",
    }.get(sort, "ORDER BY members + ndup DESC, first_id")
    fam_rows = conn.execute(
        f"SELECT fam, members, ndup, first_id FROM vt_fams WHERE {wsql} "
        f"{order} LIMIT :lim OFFSET :off",
        {**params, "lim": per, "off": (page - 1) * per}).fetchall()

    gids = [int(f["fam"][1:]) for f in fam_rows if f["fam"].startswith("g")]
    uids = [int(f["fam"][1:]) for f in fam_rows if f["fam"].startswith("u")]

    def _in(ids):
        return ",".join("?" * len(ids))

    members = []
    if gids or uids:
        members = conn.execute(
            f"SELECT f.*, {_FAM_EXPR} fam FROM files f "
            f"WHERE f.status='unique' AND f.category=? AND ("
            f"  f.near_dup_group IN ({_in(gids) or 'NULL'}) "
            f"  OR f.id IN ({_in(uids) or 'NULL'}) "
            f"  OR f.duplicate_of IN ({_in(uids) or 'NULL'}))",
            [cat, *gids, *uids, *uids]).fetchall()
        # promoted copies whose canonical sits inside one of the page's groups
        if gids:
            members += conn.execute(
                f"SELECT f.*, {_FAM_EXPR} fam FROM files f WHERE f.status='unique' "
                f"AND f.category=? AND f.duplicate_of IN ("
                f"  SELECT id FROM files WHERE near_dup_group IN ({_in(gids)}))",
                [cat, *gids]).fetchall()
    member_ids = [m["id"] for m in members]
    dups = conn.execute(
        f"SELECT * FROM files WHERE status='duplicate' "
        f"AND duplicate_of IN ({_in(member_ids) or 'NULL'})",
        member_ids).fetchall() if member_ids else []

    fam_map = {}
    for m in members:
        e = _file_json(m)
        e["promoted"] = m["duplicate_of"] is not None
        fam = fam_map.setdefault(m["fam"], {"keepers": [], "skipped": [],
                                            "dups": [], "removed": []})
        if m["manual_exclude"]:
            if m["copied"]:
                e["dest"] = _dest_preview(m)
            fam["removed"].append(e)
        elif m["near_dup_group"] is not None and m["near_dup_decision"] == "skip":
            fam["skipped"].append(e)
        else:
            e["undecided"] = (m["near_dup_group"] is not None
                              and m["near_dup_decision"] is None)
            e["dest"] = _dest_preview(m)
            fam["keepers"].append(e)
    by_id = {m["id"]: m for m in members}
    for d in dups:
        canon = by_id.get(d["duplicate_of"])
        fam_key = canon["fam"] if canon else None
        if fam_key in fam_map:
            e = _file_json(d)
            e["dup_of"] = d["duplicate_of"]
            fam_map[fam_key]["dups"].append(e)

    families = []
    for fr in fam_rows:
        f = fam_map.get(fr["fam"], {"keepers": [], "skipped": [], "dups": [], "removed": []})
        f["key"] = fr["fam"]
        f["sources"] = (len(f["keepers"]) + len(f["skipped"])
                       + len(f["dups"]) + len(f["removed"]))
        for lst in ("keepers", "skipped", "dups", "removed"):
            f[lst].sort(key=lambda x: -(x["size"] or 0))
        families.append(f)

    return jsonify({"families": families, "total_families": total_fams,
                    "page": page, "pages": max(1, -(-total_fams // per)),
                    "per": per})


@app.route("/api/verify/keep", methods=["POST"])
def api_verify_keep():
    """Change a file's fate in the copy plan from the verification tree,
    without redoing any earlier phase. Never touches files on disk — only
    the plan. Four actions:

    - keep   -> restores a file to the copy plan. Promotes an exact
                duplicate to 'unique' (inheriting the canonical's date);
                flips a skipped near-dup member back to 'keep'; clears a
                manual exclude. Whichever of these apply, all get applied.
    - skip   -> a near-dup member: kept on disk, not copied (near_dup_decision).
    - exclude-> the one-size-fits-all "don't copy this" for any file
                currently in the copy plan (standalone keepers included —
                near-dup members and promoted duplicates have their own
                dedicated undo/skip, but this covers the file types that
                had no other way out of the plan). 'keep' undoes it.
                Allowed even after the file has already been copied — that
                only updates the PLAN; the existing copy in the output
                folder is left alone and the response says so.
    - undo   -> reverts a promoted exact duplicate back to 'duplicate'.
    """
    body = request.get_json(silent=True) or {}
    fid = int(body.get("id", 0))
    action = body.get("action", "keep")
    conn = get_db(DB_PATH)
    r = conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    if not r:
        return jsonify({"error": "unknown file"}), 404
    # exclude/keep are pure plan-level bookkeeping (no substitute file has to
    # take this one's place), so — unlike skip/undo — they're safe to allow
    # even after copying; the file on disk is never touched either way.
    if r["copied"] and action not in ("exclude", "keep"):
        return jsonify({"error": "already copied — changes would not be "
                        "reflected in the output folder"}), 409

    if action == "exclude":
        if r["status"] != "unique":
            return jsonify({"error": "only files currently set to copy can be excluded"}), 400
        conn.execute("UPDATE files SET manual_exclude=1 WHERE id=?", (fid,))
        conn.commit()
        resp = {"ok": True}
        if r["copied"]:
            resp["warning"] = ("already copied to " + (_dest_preview(r) or "the output folder")
                               + " — this only updates the plan; delete that "
                               "file yourself if you don't want it")
        return jsonify(resp)

    if action == "keep":
        if r["status"] == "duplicate":
            canon = conn.execute("SELECT * FROM files WHERE id=?",
                                 (r["duplicate_of"],)).fetchone()
            conn.execute(
                "UPDATE files SET status='unique', resolved_date=?, date_source=?, "
                "date_confidence=?, date_reviewed=1, manual_exclude=0 WHERE id=?",
                (canon["resolved_date"] if canon else None,
                 canon["date_source"] if canon else "manual",
                 canon["date_confidence"] if canon else "high", fid))
            conn.commit()
            return jsonify({"ok": True})
        if r["status"] == "unique":
            did_something = False
            if r["near_dup_group"] is not None:
                conn.execute("UPDATE files SET near_dup_decision='keep' WHERE id=?", (fid,))
                did_something = True
            if r["manual_exclude"]:
                conn.execute("UPDATE files SET manual_exclude=0 WHERE id=?", (fid,))
                did_something = True
            if not did_something:
                return jsonify({"error": "file is already a standalone keeper"}), 400
            conn.commit()
            return jsonify({"ok": True})
        return jsonify({"error": "unexpected file state"}), 400

    if action == "skip":
        if r["status"] == "unique" and r["near_dup_group"] is not None:
            conn.execute("UPDATE files SET near_dup_decision='skip' WHERE id=?", (fid,))
            conn.commit()
            return jsonify({"ok": True})
        return jsonify({"error": "only near-duplicate members can be skipped this way"}), 400

    if action == "undo":
        if r["status"] == "unique" and r["duplicate_of"] is not None:
            conn.execute("UPDATE files SET status='duplicate' WHERE id=?", (fid,))
            conn.commit()
            return jsonify({"ok": True})
        return jsonify({"error": "nothing to undo"}), 400

    return jsonify({"error": "unknown action"}), 400


@app.route("/api/open_location", methods=["POST"])
def api_open_location():
    """Open the file's folder in the OS file manager with the file selected."""
    body = request.get_json(silent=True) or {}
    conn = get_db(DB_PATH)
    row = conn.execute("SELECT path FROM files WHERE id=?",
                       (int(body.get("id", 0)),)).fetchone()
    if not row:
        return jsonify({"error": "unknown file"}), 404
    p = Path(row["path"])
    if not p.exists():
        return jsonify({"error": "file no longer exists at " + str(p)}), 404
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(p)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p.parent)])
    except Exception as exc:                          # noqa: BLE001
        return jsonify({"error": str(exc)}), 500
    return jsonify({"ok": True})


# --- thumbnails -------------------------------------------------------------

def _cached_thumb(file_id: int, s: int):
    """Best cached thumbnail for a requested size: the smallest cached size
    that is >= the request, else the biggest one available (browser will
    scale it down/up; still far better than hitting the source drive)."""
    have = [sz for sz in THUMB_SIZES
            if thumb_path(THUMB_DIR, sz, file_id).exists()]
    if not have:
        return None
    fits = [sz for sz in have if sz >= s]
    return thumb_path(THUMB_DIR, fits[0] if fits else have[-1], file_id)


@app.route("/api/thumbnail/<int:file_id>")
def api_thumbnail(file_id):
    conn = get_db(DB_PATH)
    row = conn.execute("SELECT path, category FROM files WHERE id=?", (file_id,)).fetchone()
    if not row:
        abort(404)
    try:
        s = min(1600, max(64, int(request.args.get("s", 240))))
    except ValueError:
        s = 240
    # Cache first: pre-built thumbnails live on the app drive (fast), the
    # source files usually don't. For big requests (lightbox) a photo still
    # renders full-size from the original; a video falls back to its cache.
    cached = _cached_thumb(file_id, s)
    if cached and (s <= max(THUMB_SIZES) or row["category"] != "photo"):
        resp = send_file(str(cached), mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp
    if row["category"] != "photo":
        return send_file(io.BytesIO(_VIDEO_PLACEHOLDER), mimetype="image/png")
    try:
        from PIL import Image
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        with Image.open(row["path"]) as img:
            img.thumbnail((s, s))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=80)
            buf.seek(0)
            resp = send_file(buf, mimetype="image/jpeg")
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp
    except Exception:
        abort(404)


@app.route("/api/thumbs/start", methods=["POST"])
def api_thumbs_start():
    """Kick off a bulk thumbnail-cache build as a background job (same
    runner as the pipeline phases: shows in the log, Stop works, resumable)."""
    body = request.get_json(silent=True) or {}
    try:
        size = int(body.get("size", 150))
    except (TypeError, ValueError):
        size = 150
    if size not in THUMB_SIZES:
        size = 150
    do_photos = bool(body.get("photos", True))
    do_videos = bool(body.get("videos", False))
    if not do_photos and not do_videos:
        return jsonify({"error": "select photos, videos, or both"}), 400
    set_state(DB_PATH, "thumb_size", str(size))
    ok, err = _start(["thumbs"], first_phase_extra={
        "size": size, "do_photos": do_photos, "do_videos": do_videos})
    if not ok:
        return jsonify({"error": err}), 409
    return jsonify({"ok": True})


@app.route("/api/thumbs/info")
def api_thumbs_info():
    info = cache_info(DB_PATH, THUMB_DIR)
    info["active_size"] = int(get_state(DB_PATH, "thumb_size", "150") or 150)
    info["dir"] = THUMB_DIR
    return jsonify(info)


_VIDEO_PLACEHOLDER = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415408d763f8cfc0c0c000000600018eb47c630000000049454e44ae426082"
)


if __name__ == "__main__":
    get_db(DB_PATH)
    _startup_recovery()
    # Make tools/ (exiftool, ffmpeg) visible immediately, then fetch anything
    # missing in the background — first-run installs need zero command line.
    add_tools_to_path(APP_DIR)
    _log(f"Objectif.Resolve v{VERSION} — http://127.0.0.1:5151 (local only)")
    _log("Checking helper tools (ExifTool / FFmpeg)…")
    start_install(APP_DIR, _log)
    url = "http://127.0.0.1:5151"
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=5151, debug=False)
