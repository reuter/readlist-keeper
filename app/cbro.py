"""Notes from comicbookreadingorders.com, fetched only when you ask.

CBL files made from that site ("WEB-CBRO") keep the order but drop its notes: "first appearance",
"can be read in place of Strange Tales #115", "Alternate Universe", reading tips, and so on.
This reads the one reading-order page you point it at, once per click, and matches its issue lines
to the list's issues. It never runs on a schedule and never touches the site's /api/.
"""
import html
import re
from html.parser import HTMLParser

import httpx

from . import db
from .komga import norm_number, norm_series

SITE = "https://comicbookreadingorders.com"
UA = "ReadlistKeeper/1.0 (personal reading tracker; fetches one page when the user asks)"
# block-level elements start a new line; inline ones (a, span, em, strong, small) don't,
# so a title split across spans, or a note with a link in it, stays on one line
BLOCK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "section", "article",
         "header", "footer", "ul", "ol", "label", "button", "nav", "main", "aside", "dd", "dt"}
# "Strange Tales #115 (1963)" / "Doctor Strange: Season One #1 (one-shot) (2012) - note"
TITLE = re.compile(r"^(?P<series>.+?) #(?P<num>[0-9][0-9A-Za-z.½/-]*|½)"
                   r"(?P<extra>(?:\s*\((?!\d{4}\))[^)]*\))*)\s*\((?P<year>\d{4})\)\s*(?:[-–—]\s*(?P<note>.+))?$")
TAGS = ("Alternate Universe", "Optional", "Event", "Out of continuity", "Flashback", "Recap", "What If")
SUBSTITUTE = re.compile(r"(in (its|their) place|in place of|instead of|retelling of|replaces|alternative to)", re.I)


def guess_url(lst) -> str:
    name = lst["name"] or ""
    pub = (re.match(r"\[([^\]]+)\]", name) or [None, "marvel"])[1].lower()
    title = re.sub(r"^\[[^\]]+\]\s*", "", name)
    title = re.sub(r"\((?:WEB-)?CBRO\)|\bwith events\b|\bno events\b", "", title, flags=re.I).strip()
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    kind = "events" if "/Events/" in (lst["source_url"] or "") else "characters"
    return f"{SITE}/{pub}/{kind}/{slug}-reading-order/"


class _Lines(HTMLParser):
    """Flatten a page to text lines, one per block-ish element, skipping scripts and styles."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.buf, self.skip = [], [], 0

    def flush(self):
        t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        if t:
            self.lines.append(t)
        self.buf = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip += 1
        elif tag in BLOCK:
            self.flush()

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip = max(0, self.skip - 1)
        elif tag in BLOCK:
            self.flush()

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)


def parse(page: str) -> dict:
    """-> {"items": [{series, number, year, note, tags}], "tips": [str]}"""
    p = _Lines()
    p.feed(page)
    p.flush()
    lines = [html.unescape(l) for l in p.lines]
    # only the reading list itself: from the "Single Issues" heading on, when there is one
    start = next((i for i, l in enumerate(lines) if l.lower().startswith("single issues")), 0)
    items, tips, cur = [], [], None
    for l in lines[start:]:
        l = re.sub(r"Mark .+? as read\b", " ", l)              # checkbox labels
        l = re.sub(r"\s*\bRead\s*$", "", l).strip()            # trailing "Read" link
        if not l:
            continue
        lead = next((t for t in TAGS if l.lower().startswith(t.lower() + " ")), None)
        if lead and TITLE.match(l[len(lead):].strip()):         # "Alternate Universe Doctor Strange: The End #1 (2020)"
            l = l[len(lead):].strip()
        else:
            lead = None
        m = TITLE.match(l)
        if m:
            note = (m.group("note") or "").strip()
            cur = {"series": m.group("series").strip(), "number": m.group("num"), "year": m.group("year"),
                   "note": note, "tags": []}
            if "one-shot" in (m.group("extra") or "").lower():
                cur["tags"].append("One-shot")
            if lead:
                cur["tags"].append(lead)
            items.append(cur)
            continue
        tag = next((t for t in TAGS if l.lower() == t.lower()), None)
        if tag == "Event":     # an event is its own item in the reading order, not a tag on the issue above
            cur = None
            continue
        if tag and cur is not None:
            if tag not in cur["tags"]:
                cur["tags"].append(tag)
            continue
        low = l.lower()
        if (low.startswith(("only read", "read only", "skip", "start with", "note:", "tip:"))
                or ("portion of" in low and "#" in l)) and len(l) < 240 and not low.startswith("tip: shift"):
            if l not in tips:
                tips.append(l)
    return {"items": items, "tips": tips}


def fetch(url: str) -> str:
    if not url.startswith(SITE + "/") or "/api/" in url:
        raise ValueError("That isn't a comicbookreadingorders.com reading-order page.")
    r = httpx.get(url, headers={"User-Agent": UA, "Accept": "text/html"}, timeout=40, follow_redirects=True)
    r.raise_for_status()
    return r.text


def _num_key(series: str, number: str) -> tuple:
    return norm_series(series), norm_number(number)


def _referenced_issue(note: str, by_key: dict):
    """Find "<series> #<n>" in a note, trying the longest run of words before '#' that is a series
    in the list ("...retelling of Strange Tales #115" -> Strange Tales #115)."""
    for m in re.finditer(r"#(\d+[\w.]*)", note):
        words = re.findall(r"[\w'’:&./-]+", note[:m.start()])[-8:]
        for i in range(len(words)):
            hit = by_key.get(_num_key(" ".join(words[i:]), m.group(1)))
            if hit:
                return hit[0]
    return None


def match(list_id: int, parsed: dict) -> dict:
    """Attach notes to the list's issues. Returns counts, notes and substitute suggestions."""
    with db.conn() as c:
        ents = c.execute("SELECT * FROM entries WHERE list_id=? ORDER BY position", (list_id,)).fetchall()
    by_key = {}
    for e in ents:
        by_key.setdefault(_num_key(e["series"], e["number"]), []).append(e)
    notes, unmatched = [], 0
    for it in parsed["items"]:
        cands = by_key.get(_num_key(it["series"], it["number"]), [])
        if len(cands) > 1:   # same name and number in different volumes: use the year
            cands = [e for e in cands if it["year"] in ((e["year"] or ""), (e["volume"] or ""))] or cands[:1]
        if not cands:
            if it["note"] or it["tags"]:
                unmatched += 1
            continue
        e = cands[0]
        if it["note"] or it["tags"]:
            notes.append({"entry": e, "note": it["note"], "tags": it["tags"]})
    # "Season One can be read in place of Strange Tales #115"
    suggestions = []
    for n in notes:
        if not n["note"] or not SUBSTITUTE.search(n["note"]):
            continue
        target = _referenced_issue(n["note"], by_key)
        if target and target["id"] != n["entry"]["id"]:
            suggestions.append({"by": n["entry"], "replaces": target, "note": n["note"]})
    return {"notes": notes, "suggestions": suggestions, "found": len(parsed["items"]),
            "matched": len({n["entry"]["id"] for n in notes}), "unmatched": unmatched}
