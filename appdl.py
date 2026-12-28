"""Download tracks through the app's API.
  python3 appdl.py derail            one or more artist slugs
  python3 appdl.py                   everything in slugs.txt
  python3 appdl.py --dash-only ...   only tracks the website serves as DASH
Needs eel_token.json (see grab_token.py). Safe to rerun: finished files are skipped."""
import argparse
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

PUBLIC = "https://public.evilenlucifervk.com"
TICKET = "https://ticket.evilenlucifervk.com/v1/stream/ticket/audio?id="
ORIGIN = "https://evilenlucifervk.com"
API_UA = "Dart/3.13 (dart:io)"
STREAM_UA = "EvilEnLucifer/1.0 Android"
TOKEN_FILE = Path("eel_token.json")
OUT = Path("_APP_API_RIPS")
ERROR_LOG = "errors.log"
DONE_FILE = Path("app_done.txt")  # finished artists, so their folders can be moved away
DASH_DONE_FILE = Path("app_done_dash.txt")  # the same, for --dash-only runs
MIN_FREE_GB = 3
PAUSE = 15.0  # seconds between tracks, to go easy on the server
EXTS = {"audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/flac": ".flac",
        "audio/ogg": ".ogg", "audio/wav": ".wav"}


def open_url(url, headers):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90)


def patient(call):
    """Run call(); on "429 Too Many Requests", wait as long as the server asks and try again."""
    wait = 60
    while True:
        try:
            return call()
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            asked = (e.headers or {}).get("Retry-After", "")
            seconds = max(int(asked), 5) if asked.isdigit() else wait
            print(f"  Rate limited. Waiting {seconds}s (until {datetime.fromtimestamp(time.time() + seconds):%H:%M:%S})")
            time.sleep(seconds)
            wait = min(wait * 2, 900)


def get_json(url, headers=None):
    for attempt in range(1, 6):
        try:
            with open_url(url, {"User-Agent": API_UA, "Accept": "application/json", **(headers or {})}) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 429) or attempt == 5:
                raise
        except (OSError, ValueError):
            if attempt == 5:
                raise
        time.sleep(5 * attempt)


def access_token(force=False):
    token = json.loads(TOKEN_FILE.read_text())
    if not force and token["expires_at"] - time.time() > 120:
        return token["access_token"]
    request = urllib.request.Request(
        token["token_url"], data=json.dumps({"refresh_token": token["refresh_token"]}).encode(),
        headers={"Content-Type": "application/json", "apikey": token["apikey"], "User-Agent": API_UA})
    with urllib.request.urlopen(request, timeout=60) as r:
        data = json.load(r)
    token.update({k: data[k] for k in ("access_token", "refresh_token", "expires_at")})
    TOKEN_FILE.write_text(json.dumps(token))  # refresh tokens are single-use, so save the new one
    return token["access_token"]


def ticket(song_id):
    for force in (False, True):
        try:
            auth = {"Authorization": f"Bearer {access_token(force)}", "Origin": ORIGIN}
            return get_json(TICKET + song_id, auth)["stream_url"]
        except urllib.error.HTTPError as e:
            if e.code != 401 or force:
                raise


def download(url, stem):
    """Fetch the whole file, asking again from where it stopped if it comes up short."""
    part = stem.parent / (stem.name + ".part")
    part.unlink(missing_ok=True)
    have, total, ext = 0, None, None
    while total is None or have < total:
        with open_url(url, {"User-Agent": STREAM_UA, "Range": f"bytes={have}-"}) as r:
            kind = r.headers.get_content_type()
            if not kind.startswith("audio/"):
                raise RuntimeError(f"server sent {kind}, not audio")
            ext = EXTS.get(kind, ".audio")
            if r.status == 206:
                match = re.match(r"bytes (\d+)-\d+/(\d+)", r.headers.get("Content-Range", ""))
                if not match or int(match[1]) != have:
                    raise RuntimeError("server returned the wrong byte range")
                total = int(match[2])
            elif have == 0:
                total = int(r.headers.get("Content-Length") or 0) or None
            else:
                raise RuntimeError("server ignored the resume request")
            with open(part, "ab") as f:
                shutil.copyfileobj(r, f)
        size = part.stat().st_size
        if total is None:
            break
        if size == have:
            raise RuntimeError(f"stuck at {have} of {total} bytes")
        have = size
    part.replace(stem.parent / (stem.name + ext))


def clean(name, limit=120):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", str(name)).strip(" .")
    return name.encode()[:limit].decode(errors="ignore") or "_"


def song_ids(node):
    """Every song id listed in an album, wherever the list is nested."""
    found = []
    if isinstance(node, dict):
        if "id" in node and ("track_number" in node or "duration_ms" in node):
            found.append(node["id"])
        for value in node.values():
            found += song_ids(value)
    elif isinstance(node, list):
        for value in node:
            found += song_ids(value)
    return list(dict.fromkeys(found))


def all_artists():
    cache = Path("artist_ids.json")
    if cache.exists():
        return json.loads(cache.read_text())
    print("Building the artist list (once)...")
    ids, offset = {}, 0
    while True:
        listing = f"{PUBLIC}/v1/app/artists?surface=app&mode=museum&limit=24&offset={offset}"
        page = patient(lambda: get_json(listing))["artists"]
        new = {a["slug"]: a["id"] for a in page if a["slug"] not in ids}
        if not new:
            break
        ids.update(new)
        offset += len(page)
    cache.write_text(json.dumps(ids))
    return ids


def log_error(message):
    print(f"  ERROR: {message}")
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")


def wait_for_space():
    while shutil.disk_usage(".").free < MIN_FREE_GB * 1024**3:
        input(f"Less than {MIN_FREE_GB} GB free. Move finished artist folders off this computer, then press Enter.")


def rip_artist(slug, artist_id, dash_only):
    """Returns True if nothing failed."""
    # This response carries the artist's songs; the /albums one does not
    data = patient(lambda: get_json(f"{PUBLIC}/v1/artists/{artist_id}?surface=app"))
    ids = song_ids(data)
    songs = []
    for i in range(0, len(ids), 50):
        batch = f"{PUBLIC}/v1/app/songs?surface=app&mode=museum&limit=50&ids={','.join(ids[i:i + 50])}"
        songs += patient(lambda: get_json(batch))["songs"]
    dash = sum(s.get("protection_mode") == "dash" for s in songs)
    print(f"  {len(ids)} tracks listed, {len(songs)} with details, {dash} DASH")
    if not ids or not songs:  # some listed tracks having no details is normal (unplayable)
        Path(f"debug_{slug}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        log_error(f"{slug}: no tracks found, saved debug_{slug}.json")
        return False

    errors_in_a_row = failed = 0
    songs.sort(key=lambda s: (s.get("album_id") or "", s.get("disc_number") or 1, s.get("track_number") or 0))
    for song in songs:
        album = song.get("albums") or {}
        date = album.get("release_date") or album.get("release_year")
        folder = OUT / clean(slug) / clean(f"[{date}] {album.get('title')}")
        name = clean(f"{song.get('disc_number') or 1}-{song.get('track_number') or 0:02}. {song.get('title')}")
        stem = folder / f"{name} [{song['id'][:8]}]"
        marker = folder / (stem.name + ".missing")
        if folder.exists() and any(p.name.startswith(stem.name + ".") and p.suffix not in (".part", ".missing")
                                   for p in folder.iterdir()):
            marker.unlink(missing_ok=True)
            continue
        if dash_only and song.get("protection_mode") != "dash":
            folder.mkdir(parents=True, exist_ok=True)
            marker.touch()  # 0 bytes: a track still to be got some other way
            continue
        wait_for_space()
        folder.mkdir(parents=True, exist_ok=True)
        print(f"  {folder.name} / {name}")
        try:
            patient(lambda: download(ticket(song["id"]), stem))
            marker.unlink(missing_ok=True)
            errors_in_a_row = 0
        except Exception as e:
            log_error(f"{slug} | {folder.name} | {name}: {e}")
            errors_in_a_row += 1
            failed += 1
            if errors_in_a_row >= 5:
                raise SystemExit("5 failures in a row, stopping. Check errors.log.")
        time.sleep(PAUSE)
    return failed == 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("slugs", nargs="*")
    parser.add_argument("--dash-only", action="store_true")
    args = parser.parse_args()
    if not TOKEN_FILE.exists():
        raise SystemExit("No eel_token.json: run grab_token.py first.")

    slugs = [urllib.parse.unquote(x) for x in args.slugs or Path("slugs.txt").read_text().split()]
    ids = all_artists()
    print(f"{len(ids)} artists in the app, {len(slugs)} to check")
    # A full run covers DASH too, so --dash-only also skips what a full run finished
    done = set()
    for f in [DONE_FILE] + ([DASH_DONE_FILE] if args.dash_only else []):
        if f.exists():
            done |= set(f.read_text(encoding="utf-8").split())
    for n, slug in enumerate(slugs, 1):
        if slug in done and not args.slugs:
            continue
        print(f"[{n}/{len(slugs)}] {slug}")
        if slug not in ids:
            log_error(f"{slug}: not in the app's artist list")
            continue
        try:
            if rip_artist(slug, ids[slug], args.dash_only):
                with open(DASH_DONE_FILE if args.dash_only else DONE_FILE, "a", encoding="utf-8") as f:
                    f.write(slug + "\n")
        except Exception as e:
            log_error(f"{slug}: {e!r}")
        time.sleep(2)  # looking up an artist is a request too


if __name__ == "__main__":
    main()
