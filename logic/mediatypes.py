PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".bmp",
    ".tif", ".tiff", ".webp", ".dng", ".cr2", ".cr3", ".nef",
    ".arw", ".raf", ".orf", ".rw2",
}

VIDEO_EXTS = {
    ".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp", ".3gpp",
    ".wmv", ".mts", ".m2ts", ".mpg", ".mpeg", ".webm",
}

# Files we deliberately skip - not photos/videos, or junk that shows up
# in exported/synced folders.
SKIP_NAMES = {
    "thumbs.db", "desktop.ini", ".ds_store", ".picasa.ini",
}

ALL_MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS


def categorize(ext: str) -> str | None:
    ext = ext.lower()
    if ext in PHOTO_EXTS:
        return "photo"
    if ext in VIDEO_EXTS:
        return "video"
    return None
