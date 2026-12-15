"""Optional ComicVine lookups (set COMICVINE_API_KEY; get a free key at comicvine.gamespot.com/api)."""
import json
import time

import httpx

from . import db
from .config import settings

BASE = "https://comicvine.gamespot.com/api"
UA = "ReadlistKeeper/1.0 (personal comic tracker)"


def enabled() -> bool:
    return bool(settings.COMICVINE_API_KEY)


def _get(path: str, params: dict, ttl: int = 86400):
    key = "cv:" + path + json.dumps(params, sort_keys=True)
    cached = db.kv_get(key)
    if cached:
        data = json.loads(cached)
        if time.time() - data["at"] < ttl:
            return data["v"]
    r = httpx.get(f"{BASE}/{path}/", params={"api_key": settings.COMICVINE_API_KEY, "format": "json", **params},
                  headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    j = r.json()
    if j.get("status_code") not in (1, None):
        raise RuntimeError(j.get("error") or "ComicVine error")
    db.kv_set(key, json.dumps({"at": time.time(), "v": j.get("results")}))
    return j.get("results")


def _issue(i) -> dict:
    vol = i.get("volume") or {}
    return {"cv_issue_id": str(i["id"]), "number": i.get("issue_number") or "", "series": vol.get("name") or "",
            "cv_series_id": str(vol.get("id") or ""), "year": (i.get("cover_date") or "")[:4],
            "name": i.get("name") or "", "cover": ((i.get("image") or {}).get("thumb_url"))}


def search(q: str) -> dict:
    res = _get("search", {"query": q, "resources": "volume,issue", "limit": 20,
                          "field_list": "id,name,issue_number,volume,cover_date,image,start_year,count_of_issues,publisher,resource_type"})
    vols, issues = [], []
    for r in res or []:
        if r.get("resource_type") == "volume":
            vols.append({"cv_series_id": str(r["id"]), "series": r.get("name") or "", "year": r.get("start_year") or "",
                         "count": r.get("count_of_issues"), "publisher": (r.get("publisher") or {}).get("name", ""),
                         "cover": (r.get("image") or {}).get("thumb_url")})
        elif r.get("resource_type") == "issue":
            issues.append(_issue(r))
    return {"volumes": vols, "issues": issues}


def volume(vid: str) -> dict:
    v = _get(f"volume/4050-{vid}", {"field_list": "id,name,start_year,publisher,count_of_issues,image"})
    return {"cv_series_id": str(v["id"]), "series": v.get("name"), "year": v.get("start_year") or "",
            "publisher": (v.get("publisher") or {}).get("name", ""), "count": v.get("count_of_issues"),
            "cover": (v.get("image") or {}).get("thumb_url")}


def volume_issues(vid: str) -> list[dict]:
    out, offset = [], 0
    while True:
        page = _get("issues", {"filter": f"volume:{vid}", "sort": "cover_date:asc", "offset": offset, "limit": 100,
                               "field_list": "id,name,issue_number,volume,cover_date,image"}) or []
        out += [_issue(i) for i in page]
        if len(page) < 100:
            break
        offset += 100
    return out


def issue(iid: str) -> dict:
    return _issue(_get(f"issue/4000-{iid}", {"field_list": "id,name,issue_number,volume,cover_date,image"}))
