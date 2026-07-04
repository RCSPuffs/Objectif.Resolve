"""
First-run tool bootstrap - exiftool and ffmpeg without the command line.

Objectif.Resolve depends on two external programs that aren't Python
packages and therefore can't come in through requirements.txt:

  - exiftool  (required for the date-resolution step and date stamping)
  - ffmpeg    (optional - video thumbnails in the Verification Tree)

On Windows, this module downloads official builds of both into a local
`tools/` folder next to app.py the first time the app starts, then prepends
that folder to PATH for the running process - so `shutil.which("ffmpeg")`
and PyExifTool's default lookup both find them with zero user setup.

Nothing is installed system-wide, no admin rights are needed, and deleting
the `tools/` folder fully removes them. If the download fails (offline,
firewall), the app still runs - the console explains what's missing and
the in-app Help page has manual install instructions.

Every step is visible in three places at once:
  - the cmd window (app.py mirrors _log to stdout),
  - the in-page console (log lines ride along on /api/status),
  - the header pills (live per-tool state from status(), below).

Each download has a primary and a fallback mirror, gets up to two attempts
per mirror, and retries once without TLS certificate verification if the
machine's certificate store is the thing that's broken (a stock-Windows
Python classic) - with a clear warning in the log when that happens.

On macOS/Linux the module only checks PATH and prints the one-line
brew/apt command if something is missing.
"""
import io
import os
import shutil
import ssl
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# Official sources. exiftool publishes its current version number as plain
# text at exiftool.org/ver.txt; the zips themselves are served from
# SourceForge (exiftool.org's own download links point there).
_EXIFTOOL_VER_URL = "https://exiftool.org/ver.txt"


def _exiftool_urls(ver: str) -> list:
    return [
        # Primary: the canonical SourceForge download link (302s to a mirror).
        f"https://sourceforge.net/projects/exiftool/files/exiftool-{ver}_64.zip/download",
        # Fallback: the direct downloads host, skipping the redirect page.
        f"https://downloads.sourceforge.net/project/exiftool/exiftool-{ver}_64.zip",
    ]


_FFMPEG_URLS = [
    # Primary: gyan.dev "release essentials" - the de-facto Windows build.
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    # Fallback: BtbN's GitHub builds behind a stable "latest" URL.
    "https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/"
    "ffmpeg-master-latest-win64-gpl.zip",
]

# Some CDNs refuse obviously non-browser agents; identify as a plain client.
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "Objectif.Resolve/tool-bootstrap"}

# ---------------------------------------------------------------------------
# Live status - the single source of truth for the header pills and the
# /api/tools endpoints. States per tool:
#   checking | found | downloading | installed | failed | missing
# ("found" = already on PATH; "installed" = we just downloaded it;
#  "missing" = not present and auto-install isn't available/failed silently.)
_lock = threading.Lock()
_status = {
    "active": False,          # a bootstrap/install pass is running right now
    "can_install": sys.platform == "win32",
    "exiftool": {"state": "checking", "detail": "", "path": "", "pct": None},
    "ffmpeg":   {"state": "checking", "detail": "", "path": "", "pct": None},
}


def _set(tool: str, **kw):
    with _lock:
        _status[tool].update(kw)


def status() -> dict:
    """Snapshot of bootstrap state, safe to jsonify."""
    with _lock:
        return {
            "active": _status["active"],
            "can_install": _status["can_install"],
            "exiftool": dict(_status["exiftool"]),
            "ffmpeg": dict(_status["ffmpeg"]),
        }


# ---------------------------------------------------------------------------

def tools_dir(app_dir: Path) -> Path:
    return Path(app_dir) / "tools"


def _have(exe: str) -> bool:
    return shutil.which(exe) is not None


def add_tools_to_path(app_dir: Path):
    """Prepend tools/ to PATH for this process (safe to call every launch)."""
    d = tools_dir(app_dir)
    if d.is_dir():
        os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")


def _open_url(url: str, timeout: int, verify: bool):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers=_UA)
    return urllib.request.urlopen(req, timeout=timeout, context=ctx)


def _is_cert_error(exc: Exception) -> bool:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    # urllib wraps SSL errors in URLError(reason=...)
    reason = getattr(exc, "reason", None)
    return isinstance(reason, ssl.SSLCertVerificationError) or \
        "CERTIFICATE_VERIFY_FAILED" in str(exc)


def _fetch_text(url: str, log, timeout: int = 30) -> str:
    try:
        with _open_url(url, timeout, verify=True) as r:
            return r.read().decode().strip()
    except Exception as e:                            # noqa: BLE001
        if _is_cert_error(e):
            log("⚠ TLS certificate check failed (broken Windows cert store?) — "
                "retrying this request without verification.")
            with _open_url(url, timeout, verify=False) as r:
                return r.read().decode().strip()
        raise


def _download(tool: str, url: str, log, timeout: int = 300) -> bytes:
    """Download *url* with progress reported to both the log and the live
    status (drives the pill's percentage). SourceForge routes through a
    couple of 302 hops before landing on a mirror; urllib follows those
    automatically. The timeout is per-read, not overall, so a slow mirror
    that IS sending bytes never trips it."""
    host = url.split("/")[2]
    log(f"   Connecting to {host} …")

    def _run(verify: bool) -> bytes:
        with _open_url(url, timeout, verify=verify) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            if total:
                log(f"   Downloading {total / 1e6:.0f} MB …")
            buf = io.BytesIO()
            read, last_pct, last_mb = 0, -10, 0
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                buf.write(chunk)
                read += len(chunk)
                if total:
                    pct = int(read * 100 / total)
                    _set(tool, pct=pct)
                    if pct >= last_pct + 10:
                        last_pct = pct
                        log(f"   … {pct}%  ({read / 1e6:.0f} / {total / 1e6:.0f} MB)")
                elif read - last_mb >= 10 * 1024 * 1024:
                    last_mb = read
                    log(f"   … {read / 1e6:.0f} MB so far")
            log(f"   Download complete — {read / 1e6:.1f} MB.")
            return buf.getvalue()

    try:
        return _run(verify=True)
    except Exception as e:                            # noqa: BLE001
        if _is_cert_error(e):
            log("⚠ TLS certificate check failed (broken Windows cert store?) — "
                "retrying without verification. The connection is still "
                "encrypted; only the certificate check is skipped.")
            return _run(verify=False)
        raise


def _download_any(tool: str, urls: list, log) -> bytes:
    """Try each mirror in order, two attempts each. Raises the last error
    only after every attempt on every mirror has failed."""
    last = None
    for url in urls:
        for attempt in (1, 2):
            try:
                if attempt == 2:
                    log("   Retrying the same mirror once …")
                return _download(tool, url, log)
            except Exception as e:                    # noqa: BLE001
                last = e
                log(f"⚠ Attempt failed: {e}")
        log("   Trying the next mirror …") if url != urls[-1] else None
    raise last


def _install_exiftool(dest: Path, log) -> bool:
    _set("exiftool", state="downloading", detail="Fetching version…", pct=None)
    log("⬇ ExifTool: looking up the current version (exiftool.org/ver.txt) …")
    try:
        ver = _fetch_text(_EXIFTOOL_VER_URL, log)
        log(f"   Latest version: {ver}")
        _set("exiftool", detail=f"Downloading v{ver}…")
        data = _download_any("exiftool", _exiftool_urls(ver), log)
        _set("exiftool", detail="Unpacking…", pct=None)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            # Zip layout: exiftool-<ver>_64/exiftool(-k).exe + exiftool_files/
            for name in z.namelist():
                parts = Path(name).parts
                if len(parts) < 2:
                    continue
                rel = Path(*parts[1:])          # strip the versioned top folder
                target = dest / rel
                if name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
        # The exe ships as "exiftool(-k).exe" (pause-on-exit mode); the rename
        # to exiftool.exe is the documented way to get normal CLI behavior.
        k_exe = dest / "exiftool(-k).exe"
        if k_exe.exists():
            k_exe.replace(dest / "exiftool.exe")
        ok = (dest / "exiftool.exe").exists()
        if ok:
            log("✓ ExifTool installed → tools\\exiftool.exe")
            _set("exiftool", state="installed", detail="Installed",
                 path=str(dest / "exiftool.exe"), pct=None)
        else:
            log("⚠ ExifTool download finished but exiftool.exe wasn't in the archive.")
            _set("exiftool", state="failed",
                 detail="Archive didn't contain exiftool.exe", pct=None)
        return ok
    except Exception as e:                       # noqa: BLE001 - report, never crash
        log(f"✖ ExifTool auto-download failed: {e}")
        log("  Dates will fall back to filename/filesystem for now — "
            "Help → Installing ExifTool & FFmpeg covers the manual route, "
            "or click the ExifTool pill to retry.")
        _set("exiftool", state="failed", detail=str(e), pct=None)
        return False


def _install_ffmpeg(dest: Path, log) -> bool:
    _set("ffmpeg", state="downloading", detail="Downloading…", pct=None)
    log("⬇ FFmpeg: downloading the official release build (~100 MB). "
        "Only used for video thumbnails — everything else works while this runs.")
    try:
        data = _download_any("ffmpeg", _FFMPEG_URLS, log)
        _set("ffmpeg", detail="Unpacking…", pct=None)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            exe_name = next((n for n in z.namelist()
                             if n.endswith("/bin/ffmpeg.exe")), None)
            if not exe_name:
                log("⚠ ffmpeg.exe not found inside the archive — skipped.")
                _set("ffmpeg", state="failed",
                     detail="Archive didn't contain ffmpeg.exe", pct=None)
                return False
            with z.open(exe_name) as src, open(dest / "ffmpeg.exe", "wb") as out:
                shutil.copyfileobj(src, out)
        log("✓ FFmpeg installed → tools\\ffmpeg.exe")
        _set("ffmpeg", state="installed", detail="Installed",
             path=str(dest / "ffmpeg.exe"), pct=None)
        return True
    except Exception as e:                       # noqa: BLE001
        log(f"✖ FFmpeg auto-download failed: {e}")
        log("  Video thumbnails will be skipped — Help → Installing ExifTool "
            "& FFmpeg covers the manual route, or click the FFmpeg pill to retry.")
        _set("ffmpeg", state="failed", detail=str(e), pct=None)
        return False


def ensure_tools(app_dir: Path, log=print):
    """Check for exiftool/ffmpeg; on Windows, auto-install missing ones into
    tools/. Designed to run in a background thread at startup - the UI is
    fully usable while any download is in flight."""
    with _lock:
        if _status["active"]:
            log("ℹ A tool download is already in progress.")
            return
        _status["active"] = True
    try:
        app_dir = Path(app_dir)
        add_tools_to_path(app_dir)

        for tool in ("exiftool", "ffmpeg"):
            path = shutil.which(tool)
            if path:
                _set(tool, state="found", detail="On PATH", path=path, pct=None)
                log(f"✓ {tool} found: {path}")
            else:
                _set(tool, state="missing", detail="Not on PATH", path="", pct=None)

        need_exif = not _have("exiftool")
        need_ffmpeg = not _have("ffmpeg")
        if not need_exif and not need_ffmpeg:
            log("✓ ExifTool and FFmpeg are both available — nothing to download.")
            return

        if sys.platform != "win32":
            if need_exif:
                log("⚠ exiftool not found — install it with your package manager "
                    "(macOS: brew install exiftool · Debian/Ubuntu: "
                    "sudo apt install libimage-exiftool-perl).")
            if need_ffmpeg:
                log("ℹ ffmpeg not found (optional, video thumbnails) — "
                    "macOS: brew install ffmpeg · Debian/Ubuntu: sudo apt install ffmpeg.")
            return

        dest = tools_dir(app_dir)
        dest.mkdir(parents=True, exist_ok=True)
        missing = [t for t, need in (("ExifTool", need_exif),
                                     ("FFmpeg", need_ffmpeg)) if need]
        log(f"First-run setup: downloading {' and '.join(missing)} into the "
            "local tools\\ folder — one time, nothing installed system-wide.")
        if need_exif:
            _install_exiftool(dest, log)
        if need_ffmpeg:
            _install_ffmpeg(dest, log)
        add_tools_to_path(app_dir)   # pick up anything that just landed
        if _have("exiftool"):
            log("✓ ExifTool ready — the Resolve dates step will read embedded metadata.")
        if _have("ffmpeg"):
            log("✓ FFmpeg ready — video thumbnails are enabled.")
    except Exception as e:                           # noqa: BLE001
        # Absolute safety net — ensure_tools runs in a daemon thread and an
        # unhandled exception there would otherwise vanish silently.
        log(f"⚠ Tool bootstrap encountered an unexpected error: {e}")
        log("  The app still works, but ExifTool/FFmpeg may be missing — "
            "see Help → Installing ExifTool & FFmpeg for manual setup.")
    finally:
        with _lock:
            _status["active"] = False


def start_install(app_dir: Path, log=print) -> bool:
    """Kick off ensure_tools in a background thread. Returns False (without
    starting a second thread) if a pass is already running."""
    with _lock:
        if _status["active"]:
            return False
    threading.Thread(target=ensure_tools, args=(Path(app_dir), log),
                     daemon=True).start()
    return True
