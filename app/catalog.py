"""The CBL-ReadingLists collection on GitHub: find event lists that overlap a reading list.

CBL files don't link to each other, so we compare ComicVine issue IDs instead. The file list is
fetched from GitHub at most once a day; each event file is downloaded once and cached.
"""
import json
import re
import time
import urllib.parse

import httpx

from . import cbl, db

REPO = "DieselTech/CBL-ReadingLists"
TREE_URL = f"https://api.github.com/repos/{REPO}/git/trees/main?recursive=1"
RAW = f"https://raw.githubusercontent.com/{REPO}/main/"
PAGE = f"https://github.com/{REPO}/blob/main/"


def _tree() -> list[str]:
    cached = db.kv_get("catalog_tree")
    if cached:
        data = json.loads(cached)
        if time.time() - data["at"] < 86400:
            return data["paths"]
    r = httpx.get(TREE_URL, timeout=60, headers={"Accept": "application/vnd.github+json"})
    r.raise_for_status()
    paths = [t["path"] for t in r.json().get("tree", []) if t["path"].lower().endswith(".cbl")]
    db.kv_set("catalog_tree", json.dumps({"at": time.time(), "paths": paths}))
    return paths


def publisher_of(lst) -> str | None:
    url = urllib.parse.unquote(lst["source_url"] or "")
    m = re.search(r"/main/([^/]+)/", url)
    if m:
        return m.group(1)
    m = re.match(r"\[([^\]]+)\]", lst["name"] or "")
    return m.group(1) if m else None


def _event_ids(path: str) -> dict:
    with db.conn() as c:
        row = c.execute("SELECT * FROM catalog_cache WHERE path=?", (path,)).fetchone()
    if row:
        return {"name": row["name"], "ids": json.loads(row["ids"])}
    data = cbl.fetch(RAW + urllib.parse.quote(path))
    parsed = cbl.parse(data)
    ids = [b["cv_issue_id"] for b in parsed["books"] if b["cv_issue_id"]]
    with db.conn() as c:
        c.execute("INSERT OR REPLACE INTO catalog_cache(path, name, ids, fetched) VALUES (?,?,?,?)",
                  (path, parsed["name"], json.dumps(ids), db.now()))
    return {"name": parsed["name"], "ids": ids}


def find_events(lst, base_books: list[dict]) -> dict:
    """Event lists in the collection that share issues with this list, in reading order."""
    pub = publisher_of(lst)
    if not pub:
        return {"error": "Couldn't tell which publisher this list is for.", "events": []}
    paths = [p for p in _tree() if p.startswith(f"{pub}/Events/")]
    # prefer the same source as the list (e.g. WEB-CBRO lists → CBRO events) when there is one
    tag = re.search(r"\(([^)]+)\)\s*$", lst["name"] or "")
    if tag:
        same = [p for p in paths if f"({tag.group(1)})" in p]
        paths = same or paths
    pos = {}
    for i, b in enumerate(base_books, 1):
        if b.get("cv_issue_id"):
            pos.setdefault(b["cv_issue_id"], i)
    found, failed = [], 0
    for p in paths:
        try:
            ev = _event_ids(p)
        except Exception:
            failed += 1
            continue
        shared = [i for i in ev["ids"] if i in pos]
        if len(shared) >= 2 or (shared and len(ev["ids"]) <= 3):
            found.append({"path": p, "url": PAGE + urllib.parse.quote(p), "name": ev["name"],
                          "total": len(ev["ids"]), "shared": len(shared), "first": min(pos[i] for i in shared),
                          "folder": p.split("/")[-2]})
    found.sort(key=lambda f: f["first"])
    return {"events": found, "checked": len(paths), "failed": failed, "publisher": pub}
