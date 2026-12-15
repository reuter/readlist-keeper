"""Look up a trade/omnibus title from its ISBN (Open Library, then Google Books; no keys needed)."""
import httpx

UA = {"User-Agent": "ReadlistKeeper/1.0 (personal comic tracker)"}


def lookup(isbn: str) -> dict | None:
    try:
        r = httpx.get(f"https://openlibrary.org/isbn/{isbn}.json", headers=UA, timeout=20, follow_redirects=True)
        if r.status_code == 200:
            j = r.json()
            title = j.get("title") or ""
            if j.get("subtitle"):
                title += f": {j['subtitle']}"
            cover = f"https://covers.openlibrary.org/b/isbn/{isbn}-M.jpg"
            return {"title": title, "publisher": ", ".join(j.get("publishers") or []), "cover": cover,
                    "date": j.get("publish_date") or "", "source": "Open Library"}
    except Exception:
        pass
    try:
        r = httpx.get("https://www.googleapis.com/books/v1/volumes", params={"q": f"isbn:{isbn}"}, headers=UA, timeout=20)
        items = r.json().get("items") or []
        if items:
            v = items[0].get("volumeInfo") or {}
            title = v.get("title") or ""
            if v.get("subtitle"):
                title += f": {v['subtitle']}"
            return {"title": title, "publisher": v.get("publisher") or "", "date": v.get("publishedDate") or "",
                    "cover": (v.get("imageLinks") or {}).get("thumbnail"), "source": "Google Books"}
    except Exception:
        pass
    return None
