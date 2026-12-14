"""Thin Komga REST client plus the logic that works out which ComicVine issue each book is."""
import os
import re
import xml.etree.ElementTree as ET
import zipfile

import httpx

from .config import settings

CV_ISSUE_IN_URL = re.compile(r"4000-(\d+)")
CV_ISSUE_IN_NOTES = re.compile(r"\[(?:Issue ID|CVDB|cvdb)\s*:?\s*(\d+)\]", re.I)
YEAR_IN_NAME = re.compile(r"\((\d{4})\)")


def _check(r: httpx.Response):
    """raise_for_status, but include Komga's own error message."""
    if r.is_error:
        try:
            j = r.json()
            msg = j.get("message") or j.get("error") or r.text
        except ValueError:
            msg = r.text
        raise RuntimeError(f"Komga {r.request.method} {r.url.path} -> {r.status_code}: {str(msg)[:300]}")


# The client defaults to asking for JSON; Komga answers 406 if a cover is requested that way.
IMAGE_ACCEPT = {"Accept": "image/jpeg, image/webp, image/png, image/*"}
_thumb_warned = False


def _thumb_failed(r: httpx.Response):
    """Log the first cover failure once, so a systematic problem shows up in Activity."""
    global _thumb_warned
    if not _thumb_warned and r.status_code != 404:
        _thumb_warned = True
        from . import db
        db.log(f"Komga refused a cover ({r.status_code} for {r.request.url.path}); covers may be missing", "warn")


class Komga:
    def __init__(self):
        headers = {"Accept": "application/json"}
        auth = None
        if settings.KOMGA_API_KEY:
            headers["X-API-Key"] = settings.KOMGA_API_KEY
        elif settings.KOMGA_USER:
            auth = (settings.KOMGA_USER, settings.KOMGA_PASSWORD)
        self.c = httpx.Client(base_url=settings.KOMGA_URL, headers=headers, auth=auth, timeout=120)

    # ---- books ----
    def all_books(self) -> list[dict]:
        body = {}
        if settings.KOMGA_LIBRARY_ID:
            body = {"condition": {"libraryId": {"operator": "is", "value": settings.KOMGA_LIBRARY_ID}}}
        r = self.c.post("/api/v1/books/list", params={"unpaged": "true"}, json=body)
        if r.status_code in (404, 405):  # older Komga
            params = {"unpaged": "true"}
            if settings.KOMGA_LIBRARY_ID:
                params["library_id"] = settings.KOMGA_LIBRARY_ID
            r = self.c.get("/api/v1/books", params=params)
        _check(r)
        return r.json().get("content", [])

    def search_books(self, q: str, size: int = 40) -> list[dict]:
        r = self.c.post("/api/v1/books/list", params={"size": size}, json={"fullTextSearch": q})
        if r.status_code in (404, 405):
            r = self.c.get("/api/v1/books", params={"search": q, "size": size})
        _check(r)
        return r.json().get("content", [])

    def book(self, book_id: str) -> dict | None:
        r = self.c.get(f"/api/v1/books/{book_id}")
        if r.status_code == 404:
            return None
        _check(r)
        return r.json()

    def all_series(self) -> list[dict]:
        body = {}
        if settings.KOMGA_LIBRARY_ID:
            body = {"condition": {"libraryId": {"operator": "is", "value": settings.KOMGA_LIBRARY_ID}}}
        r = self.c.post("/api/v1/series/list", params={"unpaged": "true"}, json=body)
        if r.status_code in (404, 405):  # older Komga
            params = {"unpaged": "true"}
            if settings.KOMGA_LIBRARY_ID:
                params["library_id"] = settings.KOMGA_LIBRARY_ID
            r = self.c.get("/api/v1/series", params=params)
        _check(r)
        return r.json().get("content", [])

    def series_thumbnail(self, series_id: str) -> tuple[bytes, str] | None:
        r = self.c.get(f"/api/v1/series/{series_id}/thumbnail", headers=IMAGE_ACCEPT)
        if r.status_code != 200:
            _thumb_failed(r)
            return None
        return r.content, r.headers.get("content-type", "image/jpeg")

    def thumbnail(self, book_id: str) -> tuple[bytes, str] | None:
        r = self.c.get(f"/api/v1/books/{book_id}/thumbnail", headers=IMAGE_ACCEPT)
        if r.status_code != 200:
            _thumb_failed(r)
            return None
        return r.content, r.headers.get("content-type", "image/jpeg")

    def set_read(self, book_id: str, read: bool):
        if read:
            _check(self.c.patch(f"/api/v1/books/{book_id}/read-progress", json={"completed": True}))
        else:
            r = self.c.delete(f"/api/v1/books/{book_id}/read-progress")
            if r.status_code != 404:
                _check(r)

    def scan_library(self, library_id: str):
        _check(self.c.post(f"/api/v1/libraries/{library_id}/scan"))

    # ---- read lists ----
    def readlist(self, rl_id: str) -> dict | None:
        r = self.c.get(f"/api/v1/readlists/{rl_id}")
        if r.status_code == 404:
            return None
        _check(r)
        return r.json()

    def find_readlist_by_name(self, name: str) -> dict | None:
        # Don't use Komga's search here: brackets/parentheses in list names confuse it.
        # Komga treats names as unique regardless of case, so compare the same way.
        r = self.c.get("/api/v1/readlists", params={"unpaged": "true"})
        _check(r)
        want = name.strip().casefold()
        for rl in r.json().get("content", []):
            if (rl.get("name") or "").strip().casefold() == want:
                return rl
        return None

    def create_readlist(self, name: str, summary: str, book_ids: list[str]) -> dict:
        r = self.c.post("/api/v1/readlists",
                        json={"name": name, "summary": summary, "ordered": True, "bookIds": book_ids})
        _check(r)
        return r.json()

    def update_readlist(self, rl_id: str, book_ids: list[str], summary: str | None = None):
        body = {"bookIds": book_ids, "ordered": True}
        if summary is not None:
            body["summary"] = summary
        _check(self.c.patch(f"/api/v1/readlists/{rl_id}", json=body))


# ---------- identifying books ----------

def norm_series(s: str) -> str:
    s = (s or "").lower()
    s = YEAR_IN_NAME.sub(" ", s)
    s = s.replace("&", " and ")
    s = re.sub(r"^the\s+", "", s.strip())
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def norm_number(n: str) -> str:
    n = (n or "").strip().lower().lstrip("#")
    if n in ("½", "1/2"):
        return "0.5"
    m = re.fullmatch(r"0*(\d+)(?:\.0+)?", n)
    if m:
        return m.group(1)
    m = re.fullmatch(r"0*(\d+)(\..+)", n)
    if m:
        return m.group(1) + m.group(2)
    return n


def cv_from_links(book: dict) -> str | None:
    for link in (book.get("metadata") or {}).get("links") or []:
        m = CV_ISSUE_IN_URL.search(link.get("url") or "")
        if m and "comicvine" in (link.get("url") or ""):
            return m.group(1)
    return None


def local_path(komga_url: str) -> str | None:
    if not settings.file_fallback or not komga_url:
        return None
    p = komga_url
    if p.startswith("file:"):
        p = re.sub(r"^file:/*", "/", p)
    if settings.KOMGA_PATH_PREFIX and p.startswith(settings.KOMGA_PATH_PREFIX):
        p = settings.LOCAL_PATH_PREFIX + p[len(settings.KOMGA_PATH_PREFIX):]
    return p


def cv_from_file(path: str) -> str | None:
    """Read ComicInfo.xml out of a CBZ and look for the ComicVine issue id."""
    try:
        with zipfile.ZipFile(path) as z:
            name = next((n for n in z.namelist() if n.lower().endswith("comicinfo.xml")), None)
            if not name:
                return None
            root = ET.fromstring(z.read(name))
    except Exception:
        return None
    web = root.findtext("Web") or ""
    m = CV_ISSUE_IN_URL.search(web)
    if m:
        return m.group(1)
    m = CV_ISSUE_IN_NOTES.search(root.findtext("Notes") or "")
    return m.group(1) if m else None


CV_VOLUME_IN_URL = re.compile(r"4050-(\d+)")


def cv_volume_from_links(series: dict) -> str | None:
    for link in (series.get("metadata") or {}).get("links") or []:
        m = CV_VOLUME_IN_URL.search(link.get("url") or "")
        if m and "comicvine" in (link.get("url") or ""):
            return m.group(1)
    return None


def book_series_year(book: dict) -> str | None:
    m = YEAR_IN_NAME.search(book.get("seriesTitle") or "")
    if m:
        return m.group(1)
    url = (book.get("url") or "").replace("\\", "/")
    parent = os.path.basename(os.path.dirname(url))
    m = YEAR_IN_NAME.search(parent)
    return m.group(1) if m else None
