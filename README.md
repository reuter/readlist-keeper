# Readlist Keeper

Self-hosted comic reading lists for **Komga** + **Mylar3**. Add a reading list once and it:

1. **Matches** every issue in the list to a book in Komga, using the ComicVine issue ID first (from Komga's metadata links or the file's ComicInfo.xml), then series name + start year + number as a fallback.
2. **Asks Mylar3** for whatever is missing: it adds the series if Mylar doesn't have it, then queues just the issues the list needs. Issues Mylar already wants, is downloading or has are left alone.
3. **Keeps an ordered read list in Komga** that grows as new issues land.
4. **Shows what to read next**: the next issue you own and haven't read, how many in a row are ready, and what the next gap is waiting on.

Reading lists come from `.cbl` files, such as the ones in [CBL-ReadingLists](https://github.com/DieselTech/CBL-ReadingLists).

## Install (Docker)

The image is built automatically from this repo: `ghcr.io/reuter/readlist-keeper:latest`.

1. **Komga API key:** **My Account > API Keys**, from your own admin user (the app reports that user's read progress).
2. **Mylar3 API key:** **Settings > Web Interface > API**, enable, then **Generate**. In Mylar, also turn off auto-wanting every issue of newly added series (`AUTOWANT_ALL`), and keep ComicTagger metadata tagging on.
3. Create an empty folder for the app's data.
4. Portainer: **Stacks > Add stack > Web editor**, paste [`docker-compose.example.yml`](docker-compose.example.yml), and fill in the values from [`.env.example`](.env.example) under **Environment variables**. With plain Docker Compose, copy the two files to `docker-compose.yml` and `.env` (both are git-ignored).
5. Open `http://<your-server>:8099`. The app has no login of its own, so keep it on your LAN or behind an authenticating proxy.

### Updating
- **Portainer:** open the stack, choose **Update the stack**, and tick **Re-pull image and redeploy**.
- **Automatic:** run [Watchtower](https://containrrr.dev/watchtower/), or use a Portainer stack webhook.

To pin a version instead of `latest`, use a release tag such as `:1.0.0`.

## Using it
New lists start with **auto-download off**: check the first sync, fix anything under **Needs a look**, then switch it on.

| Status | Meaning |
|---|---|
| Read / Reading / Ready to read | In Komga, with your progress |
| Searching / Downloading / Adding series / Queued | Mylar is working on it |
| Downloaded – not matched | Mylar has the file but it couldn't be placed in Komga. Use **I have this** once; it's remembered for every list. |
| Missing | Not in Komga, and auto-download is off |
| Skipped | Ignored for progress and downloads |

### Copies outside Komga
Use **Edit** on any reading-list issue, or **Update issues** on a series page for a range, to record:
- **Bought digitally** (Kindle, other stores) or **physical** (single, trade, omnibus, one-shot): counts as owned, so it isn't downloaded.
- **Borrowed** (Libby, Hoopla): you can read it, but it isn't owned, so it still downloads if auto-download is on.
- **Read / not read**: for issues in Komga this changes Komga's read status (so readers like Apex see it); otherwise it's recorded here as read elsewhere.

### Trades and stand-ins
- **Group as a trade or collection** (series page): name a run of issues, e.g. *Epic Collection: Master of the Mystic Arts* covering #110–146, and say how you have it. Owning it makes every issue owned; it shows as one row in reading lists, and **Mark all read** covers the lot.
- **Link a Komga file** to a collection if you have it as one digital file. Your Komga read lists then show the file in place of its issues, and read status flows both ways: finishing the file marks the issues read, and reading every issue marks the file read. Un-reads aren't passed on.
- **Read another issue instead…** (Edit menu): e.g. *Doctor Strange: Season One* in place of *Strange Tales #115*. The replaced issue shows as **Covered**: not downloaded and left out of progress, unless you get or read it anyway.

### Events and combined lists
- **Find events in this list**: reading-list files don't link to each other, so this compares your list with the event lists in the CBL-ReadingLists collection, issue by issue. Events already fully in your list can be **labelled** (order unchanged); partly included ones can have **the rest added**. The first check downloads the event lists (about a minute); after that it's cached.
- **Add an event or another list** (link on a reading list's page): pick one of your lists, or import one by link, and choose where it goes. The app suggests the spot where the event's first tie-in already is. Issues the two lists share are read once, inside the event.
- **Combine lists** (Reading lists page): read several lists one after another, each issue once.
- Each list keeps its own original order, so when a list changes upstream, every list built from it updates too. Removing an event puts the list back as it was; skipped issues stay skipped.

### Notes from Comic Book Reading Orders
Lists made from comicbookreadingorders.com ("WEB-CBRO") keep the order but drop the site's notes. On a list, **Get notes from Comic Book Reading Orders** reads that one page, when you press the button, and adds:
- notes and tags (one-shot, alternate universe…) under matching issues,
- reading tips at the top of the list,
- substitute suggestions ("Season One can be read instead of Strange Tales #115") to accept with one click.

Nothing is fetched on a schedule, and the site's `/api/` is never used.

### Adding books (+ Add)
- **Scan a barcode**: on your phone, tap **Take a photo of the barcode**. Single issues use the cover barcode *and* the small 5-digit one beside it (that's where the issue number is). Trades and omnibuses use the ISBN on the back. If a photo won't read, type the digits instead.
- The first time you scan a series, pick which series it is; after that, scans of that series go straight to the issue.
- An ISBN looks the book up (Open Library, then Google Books) and creates a collection; then pick the issues it collects.
- **Search** finds issues in your lists, Komga and things you added before. With a free [ComicVine API key](https://comicvine.gamespot.com/api/) (`COMICVINE_API_KEY`) it finds any comic, and you can tick issues off a whole series at once.
- Photos are read on the server and not kept. Taking a photo works over plain http; live camera scanning would need https.

### League of Comic Geeks
Collection → **League of Comic Geeks** swaps files with League of Comic Geeks' **Comics → Bulk Import / Export** page (there's no API, so it's an upload or download now and then):
- **From League of Comic Geeks**: upload their export. Issues you own there count as owned here, so Mylar won't download them; issues marked read there are marked read here, and in Komga. You see what will change before anything does.
- **To League of Comic Geeks**: download what you've read or own here (Komga, Kindle, shelf…) and import it there with the *League of Comic Geeks (Default)* format. **New since** sends only what changed since your last download.
- Issues are matched on series name, start year and issue number. Wish-list rows, trades and comics that aren't in Komga or your lists are left alone, and anything that came from League of Comic Geeks isn't sent back.

## Settings
All settings are environment variables. See [`app/config.py`](app/config.py) for the full list with defaults.

## Development
```
pip install -r requirements.txt
DATA_DIR=./data KOMGA_URL=... KOMGA_API_KEY=... python -m uvicorn app.main:app --reload --port 8099
```
Every push to `main` builds and publishes `:latest` (see `.github/workflows/docker-publish.yml`). Pushing a tag like `v1.0.0` also publishes `:1.0.0`.
