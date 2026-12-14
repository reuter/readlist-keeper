"""Thin Mylar3 API client (?cmd=... style API). Enable it in Mylar: Settings > Web Interface > API."""
import httpx

from .config import settings

HAVE = {"downloaded", "archived"}


class Mylar:
    def __init__(self):
        self.c = httpx.Client(base_url=settings.MYLAR_URL, timeout=60)

    @property
    def enabled(self) -> bool:
        return bool(settings.MYLAR_API_KEY)

    def _call(self, cmd: str, timeout: float | None = None, **params):
        params = {"apikey": settings.MYLAR_API_KEY, "cmd": cmd, **params}
        r = self.c.get("/api", params=params, timeout=timeout or 60)
        r.raise_for_status()
        if not r.content.strip():
            return None
        try:
            j = r.json()
        except ValueError:
            return r.text
        if isinstance(j, dict) and j.get("success") is False:
            raise RuntimeError((j.get("error") or {}).get("message") or "Mylar API error")
        return j.get("data", j) if isinstance(j, dict) else j

    def series_ids(self) -> set[str]:
        data = self._call("getIndex") or []
        return {str(c.get("id") or c.get("ComicID")) for c in data}

    def issue_statuses(self, comic_id: str) -> dict[str, str]:
        """{cv_issue_id: status} for a series, including annuals."""
        data = self._call("getComic", id=comic_id) or {}
        out = {}
        for key in ("issues", "annuals"):
            for i in data.get(key) or []:
                iid = str(i.get("id") or i.get("IssueID") or "")
                if iid:
                    out[iid] = (i.get("status") or i.get("Status") or "Skipped")
        return out

    def add_series(self, comic_id: str):
        self._call("addComic", id=comic_id)

    def queue_issue(self, issue_id: str):
        # Mylar marks it Wanted and runs a search for it right away, which can take a while.
        self._call("queueIssue", timeout=300, id=issue_id)
