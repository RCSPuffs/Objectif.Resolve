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

On macOS/Linux the module only checks PATH and prints the one-line
brew/apt command if something is missing.
"""
import io
import os
import shutil
import ssl
import sys
import urllib.request
import zipfile
from pathlib import Path

# Official sources.
# exiftool publishes its current version number as plain text at this URL.
# Downloads moved to SourceForge in 2025/2026 — the old exiftool.org direct
# links no longer serve the zip.
_EXIFTOOL_VER_URL = "https://exiftool.org/ver.txt"
_EXIFTOOL_ZIP_URL = (
    "https://sourceforge.net/projects/exiftool/files/"
    "exiftool-{ver}_64.zip/download"
)
# gyan.dev hosts the de-facto standard Windows ffmpeg builds behind a
# stable "latest release" URL.
_FFMPEG_ZIP_URL = (
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
)

_UA = {"User-Agent": "Objectif.Resolve tool bootstrap"}


def tools_dir(app_dir: Path) -> Path:
    return Path(app_dir) / "tools"


def _have(exe: str) -> bool:
    return shutil.which(exe) is not None


def add_tools_to_path(app_dir: Path):
    """Prepend tools/ to PATH for this process (safe to call every launch)."""
    d = tools_dir(app_dir)
    if d.is_dir():
        os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")


def _ssl_ctx():
    """Build a TLS context that works on stock Windows Python installs.

    Some Windows machines ship with incomplete/outdated certificate bundles.
    We try the default verified context first; if *that* construction itself
    fails (rare but possible), we fall back to an unverified context so the
    download still works — the files are verified by the user seeing the
    expected exe afterwards, and both SourceForge and gyan.dev serve over
    HTTPS regardless.
    """
    try:
        ctx = ssl.create_default_context()
        return ctx
    except Exception:                                # noqa: BLE001
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx


def _download(url: str, log, label: str = "", timeout: int = 300) -> bytes:
    """Download *url* with progress reporting, redirect following, and
    generous timeouts.  SourceForge in particular routes through several
    302 hops before landing on a mirror — Python's urllib follows those
    automatically, but the final mirror may be slow to start sending bytes,
    so we use a per-read timeout rather than an overall ceiling.
    """
    ctx = _ssl_ctx()
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        buf = io.BytesIO()
        read = 0
        last_pct = -10
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            buf.write(chunk)
            read += len(chunk)
            if total:
                pct = int(read * 100 / total)
                if pct >= last_pct + 10:
                    last_pct = pct
                    size_label = label or f"{total / 1e6:.0f} MB"
                    log(f"   … {pct}% of {size_label}")
            elif read % (5 * 1024 * 1024) < (1024 * 256):
                # No Content-Length — report every ~5 MB
                log(f"   … {read / 1e6:.1f} MB downloaded")
        if not total:
            log(f"   … {read / 1e6:.1f} MB total")
        return buf.getvalue()


def _install_exiftool(dest: Path, log) -> bool:
    log("⬇ Downloading ExifTool (official build via SourceForge)…")
    try:
        ctx = _ssl_ctx()
        ver = urllib.request.urlopen(
            urllib.request.Request(_EXIFTOOL_VER_URL, headers=_UA),
            timeout=30, context=ctx,
        ).read().decode().strip()
        log(f"   Latest version: {ver}")
        url = _EXIFTOOL_ZIP_URL.format(ver=ver)
        data = _download(url, log, label=f"ExifTool {ver}")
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
        log("✓ ExifTool installed to tools\\exiftool.exe" if ok
            else "⚠ ExifTool download finished but exiftool.exe wasn't found in the archive.")
        return ok
    except Exception as e:                       # noqa: BLE001 - report, never crash the app
        log(f"⚠ ExifTool auto-download failed ({e}). "
            "Dates will fall back to filename/filesystem — see Help → Installing ExifTool & FFmpeg.")
        return False


def _install_ffmpeg(dest: Path, log) -> bool:
    log("⬇ Downloading FFmpeg (~100 MB, official gyan.dev release build) — "
        "only used for video thumbnails; everything else works while this runs…")
    try:
        data = _download(_FFMPEG_ZIP_URL, log, label="FFmpeg essentials")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            exe_name = next((n for n in z.namelist()
                             if n.endswith("/bin/ffmpeg.exe")), None)
            if not exe_name:
                log("⚠ ffmpeg.exe not found inside the archive — skipped.")
                return False
            with z.open(exe_name) as src, open(dest / "ffmpeg.exe", "wb") as out:
                shutil.copyfileobj(src, out)
        log("✓ FFmpeg installed to tools\\ffmpeg.exe")
        return True
    except Exception as e:                       # noqa: BLE001
        log(f"⚠ FFmpeg auto-download failed ({e}). "
            "Video thumbnails will be skipped — see Help → Installing ExifTool & FFmpeg.")
        return False


def ensure_tools(app_dir: Path, log=print):
    """Check for exiftool/ffmpeg; on Windows, auto-install missing ones into
    tools/. Designed to run in a background thread at startup - the UI is
    fully usable while any download is in flight."""
    try:
        app_dir = Path(app_dir)
        add_tools_to_path(app_dir)

        need_exif = not _have("exiftool")
        need_ffmpeg = not _have("ffmpeg")
        if not need_exif and not need_ffmpeg:
            log("✓ ExifTool and FFmpeg are both available.")
            return

        if not need_exif:
            log(f"✓ ExifTool found at {shutil.which('exiftool')}")
        if not need_ffmpeg:
            log(f"✓ FFmpeg found at {shutil.which('ffmpeg')}")

        if sys.platform != "win32":
            if need_exif:
                log("⚠ exiftool not found — install it with your package manager "
                    "(macOS: brew install exiftool · Debian/Ubuntu: sudo apt install libimage-exiftool-perl).")
            if need_ffmpeg:
                log("ℹ ffmpeg not found (optional, video thumbnails) — "
                    "macOS: brew install ffmpeg · Debian/Ubuntu: sudo apt install ffmpeg.")
            return

        dest = tools_dir(app_dir)
        dest.mkdir(parents=True, exist_ok=True)
        log("First-run setup: fetching the helper tools this app relies on. "
            "One-time download into the local tools\\ folder — nothing is installed system-wide.")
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
        # unhandled exception there vanishes silently.  Log it so the user at
        # least sees *something* in the console.
        log(f"⚠ Tool bootstrap encountered an unexpected error: {e}")
        log("  The app will still work, but ExifTool/FFmpeg may be missing — "
            "see Help → Installing ExifTool & FFmpeg for manual setup.")
