"""Settings, all read from environment variables (set them in the Portainer stack)."""
import os


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Settings:
    # --- Komga (required) ---
    KOMGA_URL = os.environ.get("KOMGA_URL", "http://komga:25600").rstrip("/")
    # Link used for "open in Komga" buttons in your browser (defaults to KOMGA_URL)
    KOMGA_PUBLIC_URL = os.environ.get("KOMGA_PUBLIC_URL", "").rstrip("/")
    # API key from Komga > My Account > API Keys. Must belong to YOUR user (that's whose
    # read progress we see) and that user must be an admin (needed to create read lists).
    KOMGA_API_KEY = os.environ.get("KOMGA_API_KEY", "")
    KOMGA_USER = os.environ.get("KOMGA_USER", "")          # alternative to API key
    KOMGA_PASSWORD = os.environ.get("KOMGA_PASSWORD", "")
    # Optional: only look at one Komga library
    KOMGA_LIBRARY_ID = os.environ.get("KOMGA_LIBRARY_ID", "")
    # Prefix for the read lists this app creates in Komga
    READLIST_PREFIX = os.environ.get("READLIST_PREFIX", "")

    # --- Mylar3 (required for auto-download) ---
    MYLAR_URL = os.environ.get("MYLAR_URL", "http://mylar3:8090").rstrip("/")
    MYLAR_PUBLIC_URL = os.environ.get("MYLAR_PUBLIC_URL", "").rstrip("/")
    MYLAR_API_KEY = os.environ.get("MYLAR_API_KEY", "")

    # --- Optional: ComicVine API key for searching all comics when adding books ---
    COMICVINE_API_KEY = os.environ.get("COMICVINE_API_KEY", "")

    # --- Optional fallback: read ComicInfo.xml straight from the files ---
    # Mount your comics folder read-only into this container and tell us how Komga's
    # paths map to ours, e.g. KOMGA_PATH_PREFIX=/data  LOCAL_PATH_PREFIX=/comics
    KOMGA_PATH_PREFIX = os.environ.get("KOMGA_PATH_PREFIX", "")
    LOCAL_PATH_PREFIX = os.environ.get("LOCAL_PATH_PREFIX", "")

    # --- Behaviour ---
    SYNC_MINUTES = _int("SYNC_MINUTES", 30)
    LIST_REFRESH_HOURS = _int("LIST_REFRESH_HOURS", 24)
    MAX_SERIES_ADDS_PER_SYNC = _int("MAX_SERIES_ADDS_PER_SYNC", 5)   # be gentle with ComicVine
    MAX_ISSUE_QUEUES_PER_SYNC = _int("MAX_ISSUE_QUEUES_PER_SYNC", 15)
    RETRY_HOURS = _int("RETRY_HOURS", 72)   # re-ask Mylar for something still missing after this
    # 0 = chase every missing issue in a list; N = only the next N missing issues in reading order
    WANT_WINDOW = _int("WANT_WINDOW", 0)
    DATA_DIR = os.environ.get("DATA_DIR", "/data")
    TZ_LABEL = os.environ.get("TZ", "")

    @property
    def komga_link_base(self) -> str:
        return self.KOMGA_PUBLIC_URL or self.KOMGA_URL

    @property
    def mylar_link_base(self) -> str:
        return self.MYLAR_PUBLIC_URL or self.MYLAR_URL

    @property
    def file_fallback(self) -> bool:
        return bool(self.LOCAL_PATH_PREFIX)


settings = Settings()
