import asyncio
import nodriver as uc

from pathlib import Path

import re, subprocess, argparse, os, csv
from datetime import datetime
from random import randint

def sanitize_filename(name: str) -> str:
    # Replace Windows/Unix illegal characters and control chars with underscore
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', '_', name)

    return name + '_' + str(randint(0, 999999)) # Random trailing number to avoid filename collisions

NO_DASH = False  # set by --no-dash

intercept_js = """
window.captured_session = null;

// 1. Hijack Fetch API
const originalFetch = window.fetch;
window.fetch = async function(...args) {
    const response = await originalFetch.apply(this, args);
    const url = args[0]?.url || args[0];
    if (url && url.includes('/api/playback/v2/session')) {
        const data = await response.clone().json();
        window.captured_session = data;
    }
    return response;
};

// 2. Hijack XMLHttpRequest (in case they use old-school AJAX)
const originalOpen = XMLHttpRequest.prototype.open;
const originalSend = XMLHttpRequest.prototype.send;
XMLHttpRequest.prototype.open = function(method, url) {
    this._url = url;
    return originalOpen.apply(this, arguments);
};
XMLHttpRequest.prototype.send = function() {
    this.addEventListener('load', function() {
        if (this._url && this._url.includes('/api/playback/v2/session')) {
            try {
                window.captured_session = JSON.parse(this.responseText);
            } catch(e) {}
        }
    });
    return originalSend.apply(this, arguments);
};

// 3. Hijack JS popups so they don't block the thread
window.captured_alert = null;
const originalAlert = window.alert;
window.alert = function(msg) { window.captured_alert = msg; };
const originalConfirm = window.confirm;
window.confirm = function(msg) { window.captured_alert = msg; return false; };
const originalPrompt = window.prompt;
window.prompt = function(msg) { window.captured_alert = msg; return null; };
"""

mute_js = """
// 1. Mute any audio/video elements that might already exist
document.querySelectorAll('audio, video').forEach(m => { m.muted = true; m.volume = 0; });

// 2. Hijack the native play() function to force mute on all future plays
const originalPlay = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function() {
    this.muted = true;
    this.volume = 0.0;
    return originalPlay.apply(this, arguments);
};
"""

MAX_CLICKS = 5  # 60s each before a track is given up on
ERROR_LOG = "errors.log"

def log_error(message):
    print(f"  ERROR: {message}")
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")

async def retry(what, attempt, interval=0.5, warn_every=20):
    """Call attempt() until it returns something truthy. Never gives up (Ctrl+C to quit)."""
    loop = asyncio.get_running_loop()
    next_warn = loop.time() + warn_every
    error = None
    while True:
        try:
            result = await attempt()
            if result:
                return result
            error = None
        except Exception as e:  # stale node, page mid-render or reloading, etc.
            error = e
        if loop.time() >= next_warn:
            print(f"  ... still waiting for {what}" + (f" ({error!r})" if error else ""))
            print("      Check the browser window; reload or click around if it's stuck.")
            next_warn = loop.time() + warn_every
        await asyncio.sleep(interval)

async def get_text(el):
    if not el:
        return None
    return await el.apply("(el) => el.innerText")

async def parse_cdp_dict(res):
    if isinstance(res, (list, tuple)) and len(res) > 0 and isinstance(res[0], (list, tuple)):
        return {item[0]: item[1].get('value') for item in res}
    return res

async def rip_artist(browser, url):
    """Returns True only if at least one track downloaded and none failed."""
    tab = await browser.get(url)
    await asyncio.sleep(0.5)

    # Wait for metric card and extract text
    async def read_count():
        el = await tab.query_selector(".artist-metric-card--releases .artist-metric-value")
        text = (await get_text(el) or "").strip().replace(",", "")
        return text if text.isdigit() else None
    expected_count = int(await retry("release count", read_count))

    album_cards = []
    async def read_cards():
        nonlocal album_cards
        album_cards = await tab.query_selector_all("div.album-card")
        return len(album_cards) >= expected_count
    await retry(f"{expected_count} album cards", read_cards)

    async def read_artist_name():
        return await get_text(await tab.query_selector("#artist-name"))
    artist_name = await retry("artist name", read_artist_name)

    print(f"Artist: {artist_name}")
    print(f"Expecting {expected_count} releases")
    print(f"Total releases found: {len(album_cards)}")

    artist_dir = Path(sanitize_filename(artist_name))
    try:
        artist_dir.mkdir()
    except FileExistsError:
        print(f"Directory '{artist_dir}' already exists.")
        return False
    except PermissionError:
        print(f"Permission denied: Unable to create '{artist_dir}'.")
        return False
    except Exception as e:
        print(f"An error occurred: {e}")
        return False

    await tab.evaluate(intercept_js)
    await tab.evaluate(mute_js)
    print("Network interceptors injected.")

    downloaded = failed = skipped = 0
    for index in range(len(album_cards)):
        # Element handles go stale when the page re-renders, so always re-find from the tab
        async def get_card():
            return (await tab.query_selector_all("div.album-card"))[index]

        async def in_card(selector):
            return await (await get_card()).query_selector_all(selector)

        async def read_header():
            title_els = await in_card(".public-album-title")
            title = await get_text(title_els[0]) if title_els else None
            if not title:
                return None

            # Subtitle and badges are optional: not every album has them
            subtitle_els = await in_card(".public-album-subtitle")
            subtitle = await get_text(subtitle_els[0]) if subtitle_els else None

            badge_els = await in_card(".public-album-badges span")
            date = await get_text(badge_els[0]) if badge_els else "UNKNOWN"
            return title, subtitle, date

        title, subtitle, date = await retry(f"title of album #{index + 1}", read_header)

        folder_name = f"[{date}] {title} ({subtitle})" if subtitle else f"[{date}] {title}"
        folder_name = sanitize_filename(folder_name)
        print("\n" + folder_name)
        alb_dir = artist_dir / folder_name
        try:
            alb_dir.mkdir()
        except FileExistsError:
            print(f"Directory '{alb_dir}' already exists.")
            return False
        except PermissionError:
            print(f"Permission denied: Unable to create '{alb_dir}'.")
            return False
        except Exception as e:
            print(f"An error occurred: {e}")
            return False

        async def read_track_buttons():
            summary_elements = await in_card("details.public-track-details:not([open])")
            if summary_elements:
                await summary_elements[0].click()
                # Make sure it really opened: text inside a closed <details> reads as empty
                await summary_elements[0].apply("(el) => { el.open = true; }")
                await asyncio.sleep(0.2)
            # CSS :has() is fully supported in modern Chrome
            return await in_card("button:has(span.track-item__num)")

        track_buttons = await retry(f"tracks of '{title}'", read_track_buttons)

        i = 1
        for j in range(len(track_buttons)):
            async def get_button():
                return (await in_card("button:has(span.track-item__num)"))[j]

            async def read_track():
                btn = await get_button()
                # Use apply to check disabled state
                if await btn.apply("(el) => el.disabled"):
                    return "disabled"

                track_num = await get_text(await btn.query_selector(".track-item__num"))
                track_name = await get_text(await btn.query_selector(".track-item__title .font-medium"))

                name2_els = await btn.query_selector_all("div[class*='mt-0.5']")
                track_name2 = await get_text(name2_els[0]) if name2_els else None

                final_name = track_name2 if track_name2 else track_name
                if not track_num or not final_name:
                    return None
                return track_num, final_name

            track = await retry(f"track #{j + 1} of '{title}'", read_track)
            if track == "disabled":
                continue
            track_num, final_name = track
            filename = sanitize_filename(f"[{i}]{track_num}. {final_name}") + ".mp3"

            print(f"  {filename}")
            async def click_track():
                # A manual reload wipes the hooks, so put them back if they're gone
                if await tab.evaluate("typeof window.captured_session === 'undefined'"):
                    await tab.evaluate(intercept_js)
                    await tab.evaluate(mute_js)
                await tab.evaluate("window.captured_session = null;")
                btn = await get_button()
                try:
                    await btn.click()
                except Exception:
                    await btn.scroll_into_view()
                    await tab.evaluate("window.scrollBy(0, -300);")
                    await btn.click()
                return True

            session_data = None
            for attempt in range(1, MAX_CLICKS + 1):
                await retry(f"play button for '{final_name}'", click_track)
                for _ in range(120):  # give the slow site 60s before clicking again
                    res = await tab.evaluate("window.captured_session")
                    if isinstance(res, (list, tuple)):
                        res = await parse_cdp_dict(res)
                    if isinstance(res, dict) and (res.get('stream_url') or res.get('manifest_url')):
                        session_data = res
                        break
                    await asyncio.sleep(0.5)
                if session_data:
                    break
                print(f"  No session yet for '{final_name}' (try {attempt}/{MAX_CLICKS}).")

            if not session_data:
                log_error(f"no session: {url} | {folder_name} | {filename}")
                failed += 1
                i += 1
                continue

            await tab.evaluate("window.captured_session = null;")

            if NO_DASH and not session_data.get('stream_url'):
                print("  DASH stream, skipping")
                skipped += 1
                i += 1
                continue

            # 'v2' sessions give stream_url, 'v2-dash' ones give manifest_url (.mpd)
            stream_path = session_data.get('stream_url') or session_data['manifest_url']
            stream_url = "https://evilenlucifervk.com" + stream_path
            request_id = session_data['x-request-id']

            print(f"  Captured Session! URL: {stream_url}")

            cookies = await browser.cookies.get_all()
            cookie_str = "; ".join([f"{c.name}={c.value}" for c in cookies])
            res_ua = await tab.evaluate("navigator.userAgent")
            user_agent = await parse_cdp_dict(res) if isinstance(res_ua, (list, tuple)) else res_ua

            # Absolute path, so a folder starting with '-' can't be read as an option.
            # '%' is doubled because yt-dlp treats -o as a template.
            target = str((alb_dir / filename.removesuffix(".mp3")).resolve()).replace("%", "%%")

            ytdlp_cmd = [
                "yt-dlp",
                "--add-headers", f"Cookie:{cookie_str}",
                "--add-headers", f"User-Agent:{user_agent}",
                "--add-headers", f"x-request-id:{request_id}",
                "-o", target + ".%(ext)s",
                stream_url,
            ]

            print(f"  Starting yt-dlp download...")
            result = subprocess.run(ytdlp_cmd, capture_output=True, text=True)

            if result.returncode == 0:
                print("  Download complete!")
                downloaded += 1
            else:
                print(f"  yt-dlp failed! Error:\n{result.stderr[-1000:]}")
                failed += 1
                log_error(f"yt-dlp failed: {url} | {folder_name} | {filename}")
            i += 1

    print(f"------------------------\n{downloaded} downloaded, {failed} failed, {skipped} DASH skipped")
    return downloaded + skipped > 0 and failed == 0

NOT_ATTEMPTED, SUCCESS, ERROR = "0", "1", "2"
ARTIST_URL = "https://evilenlucifervk.com/artist?slug="

def load_status(slug_file, status_file):
    """Every slug in the master list, with whatever status was recorded before."""
    status = {slug: NOT_ATTEMPTED for slug in Path(slug_file).read_text().split()}
    if os.path.exists(status_file):
        with open(status_file, newline="") as f:
            for row in csv.DictReader(f):
                if row["slug"] in status:
                    status[row["slug"]] = row["status"]
    return status

def save_status(status, status_file):
    # Write a temp file then swap it in, so Ctrl+C can't leave a half-written CSV
    tmp = status_file + ".tmp"
    with open(tmp, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["slug", "status"])
        writer.writerows(status.items())
    os.replace(tmp, status_file)

async def rip_list(browser, args):
    status = load_status(args.list, args.status)
    save_status(status, args.status)
    wanted = ERROR if args.retry else NOT_ATTEMPTED
    todo = [slug for slug, state in status.items() if state == wanted]
    print(f"{len(todo)} of {len(status)} artists to do")

    errors_in_a_row = 0
    for n, slug in enumerate(todo, 1):
        print(f"\n=== [{n}/{len(todo)}] {slug} ===")
        try:
            await browser.get("about:blank")  # so nothing is read off the previous artist
            ok = await rip_artist(browser, ARTIST_URL + slug)
        except Exception as e:
            print(f"An error occurred: {e!r}")
            ok = False
        status[slug] = SUCCESS if ok else ERROR
        save_status(status, args.status)

        errors_in_a_row = 0 if ok else errors_in_a_row + 1
        if errors_in_a_row >= 5:
            print("5 errors in a row, something is probably wrong. Stopping.")
            break

    counts = list(status.values())
    print(f"\nSuccess: {counts.count(SUCCESS)}  Error: {counts.count(ERROR)}  Not attempted: {counts.count(NOT_ATTEMPTED)}")

async def main():
    parser = argparse.ArgumentParser(description="Rip m3u8 streams from evilenlucifervk.")
    parser.add_argument("-a", "--auth", action="store_true")
    parser.add_argument("urls", nargs="*", help="One or more URLs to process")
    parser.add_argument("-l", "--list", help="File of artist slugs to work through")
    parser.add_argument("--status", default="status.csv", help="Progress file used with --list")
    parser.add_argument("--retry", action="store_true", help="With --list, redo the artists marked 2")
    parser.add_argument("--no-dash", action="store_true", help="Skip tracks that come as DASH")
    args = parser.parse_args()
    global NO_DASH
    NO_DASH = args.no_dash
    if bool(args.urls) == bool(args.list):
        parser.error("give either URLs or --list")

    profile_dir = os.path.join(os.getcwd(), "chrome_profile")
    print(f"Using Chrome profile: {profile_dir}")

    browser = await uc.start(user_data_dir=profile_dir)

    if args.auth:
        await browser.get("https://evilenlucifervk.com")
        print("\n" + "="*50)
        print("BROWSER PAUSED FOR AUTHENTICATION")
        print("Please log in via the browser window.")
        print("Press Enter in this terminal when you are done.")
        print("="*50 + "\n")
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, input)

    try:
        if args.list:
            await rip_list(browser, args)
        else:
            for url in args.urls:
                await rip_artist(browser, url)
    finally:
        browser.stop()

if __name__ == "__main__":
    asyncio.run(main())
