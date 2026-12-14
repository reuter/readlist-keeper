"""Reading ComicRack .cbl reading lists (v1 XML; also accepts the v2 JSON format)."""
import hashlib
import json
import re
import xml.etree.ElementTree as ET

import httpx


def raw_url(url: str) -> str:
    """Turn a github.com/.../blob/... page link into the raw file link."""
    url = url.strip()
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/blob/(.+)", url)
    if m:
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return url


def fetch(url: str) -> bytes:
    r = httpx.get(raw_url(url), follow_redirects=True, timeout=60)
    r.raise_for_status()
    return r.content


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse(data: bytes) -> dict:
    """Returns {'name': str, 'books': [ {series, volume, number, year, cv_series_id, cv_issue_id} ]}"""
    text = data.decode("utf-8-sig", errors="replace").lstrip()
    if text.startswith("{"):
        return _parse_json(json.loads(text))
    root = ET.fromstring(text.encode("utf-8"))
    name = (root.findtext("Name") or "Reading list").strip()
    books = []
    for b in root.iter("Book"):
        cv_series = cv_issue = None
        for d in b.findall("Database"):
            if (d.get("Name") or "").lower() in ("cv", "comicvine"):
                cv_series, cv_issue = d.get("Series"), d.get("Issue")
        books.append({
            "series": b.get("Series") or "",
            "volume": b.get("Volume") or "",
            "number": b.get("Number") or "",
            "year": b.get("Year") or "",
            "cv_series_id": cv_series,
            "cv_issue_id": cv_issue,
        })
    return {"name": name, "books": books}


def _parse_json(j: dict) -> dict:
    # CBL v2 JSON is still settling; read the common shapes defensively.
    name = j.get("Name") or j.get("name") or "Reading list"
    items = j.get("Issues") or j.get("issues") or j.get("Books") or j.get("books") or []
    books = []
    for it in items:
        g = lambda *ks: next((it.get(k) for k in ks if it.get(k) not in (None, "")), "")
        dbs = it.get("Database") or it.get("database") or it.get("Databases") or {}
        if isinstance(dbs, list):
            dbs = next((d for d in dbs if str(d.get("Name", d.get("name", ""))).lower() in ("cv", "comicvine")), {})
        books.append({
            "series": str(g("SeriesName", "Series", "series")),
            "volume": str(g("Volume", "volume", "StartYear")),
            "number": str(g("IssueNum", "Number", "number")),
            "year": str(g("Year", "year")),
            "cv_series_id": str(dbs.get("Series") or dbs.get("series") or "") or None,
            "cv_issue_id": str(dbs.get("Issue") or dbs.get("issue") or "") or None,
        })
    return {"name": name, "books": books}
