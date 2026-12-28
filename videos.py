"""Open videos by hand in the browser window; each one gets downloaded in the background."""
import asyncio
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import nodriver as uc
from nodriver import cdp

SITE = "https://evilenlucifervk.com"
OUT_DIR = Path("videos")
DONE_FILE = Path("videos_done.txt")
ERROR_LOG = "errors.log"

done = set(DONE_FILE.read_text().split()) if DONE_FILE.exists() else set()
active = set()      # video ids downloading right now
tried = set()       # exact URLs already used, so an expired ticket isn't retried forever
metadata = {}       # video id -> "video" object from /me/videos/<id>
meta_requests = {}  # CDP request id -> video id
tasks = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name).strip(" .")
    # Filenames are limited in bytes, and Japanese characters take 3 each
    return name.encode()[:150].decode(errors="ignore")


async def save_metadata(tab, request_id, video_id):
    try:
        body, is_base64 = await tab.send(cdp.network.get_response_body(request_id))
        if not is_base64:
            video = json.loads(body).get("video")
            if video:
                metadata[video_id] = video
    except Exception as e:
        print(f"  (couldn't read info for {video_id}: {e!r})")


async def download(browser, tab, url, video_id):
    try:
        await asyncio.sleep(1)  # let the info request land; the ticket is short-lived
        info = metadata.get(video_id, {})
        title = info.get("title") or info.get("name")
        stem = f"{safe_name(str(title))} [{video_id}]" if title else video_id
        if info:
            (OUT_DIR / f"{stem}.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

        cookies = await browser.cookies.get_all()
        cookie_str = "; ".join(f"{c.name}={c.value}" for c in cookies)
        user_agent = await tab.evaluate("navigator.userAgent")
        target = str((OUT_DIR / stem).resolve()).replace("%", "%%")

        print(f"Downloading {stem}")
        log_path = OUT_DIR / f"{stem}.log"
        with open(log_path, "w") as log:
            proc = await asyncio.create_subprocess_exec(
                "yt-dlp",
                "--add-headers", f"Cookie:{cookie_str}",
                "--add-headers", f"User-Agent:{user_agent}",
                "--add-headers", f"Referer:{SITE}/",
                "-o", target + ".%(ext)s",
                url,
                stdout=log, stderr=asyncio.subprocess.STDOUT,
            )
            code = await proc.wait()

        if code == 0:
            done.add(video_id)
            with open(DONE_FILE, "a") as f:
                f.write(video_id + "\n")
            print(f"DONE {stem}")
        else:
            raise RuntimeError(f"yt-dlp exit {code}, see {log_path}")
    except Exception as e:
        print(f"FAILED {video_id}: {e}. Reload the video page to try again.")
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} video {video_id}: {e}\n")
    finally:
        active.discard(video_id)


async def watch(browser, tab):
    def on_request(event, *_):
        url = event.request.url
        parsed = urlparse(url)
        if parsed.path != "/api/videos/public":
            return
        video_id = parse_qs(parsed.query).get("id", [""])[0]
        # The id goes into filenames, so only accept the UUID-like shape
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", video_id):
            return
        if video_id in active or url in tried:
            return
        tried.add(url)
        if video_id in done:
            print(f"Already have {video_id}")
            return
        active.add(video_id)
        spawn(download(browser, tab, url, video_id))

    def on_response(event, *_):
        match = re.search(r"/me/videos/([0-9a-fA-F-]{36})(?:\?|$)", event.response.url)
        if match and event.response.status == 200:
            meta_requests[event.request_id] = match.group(1)

    def on_finished(event, *_):
        video_id = meta_requests.pop(event.request_id, None)
        if video_id:
            spawn(save_metadata(tab, event.request_id, video_id))

    tab.add_handler(cdp.network.RequestWillBeSent, on_request)
    tab.add_handler(cdp.network.ResponseReceived, on_response)
    tab.add_handler(cdp.network.LoadingFinished, on_finished)
    await tab.send(cdp.network.enable())


async def main():
    OUT_DIR.mkdir(exist_ok=True)
    # Same profile as moray.py, so you stay logged in
    browser = await uc.start(user_data_dir=os.path.join(os.getcwd(), "chrome_profile"))
    watched = set()
    try:
        tab = browser.main_tab
        await watch(browser, tab)
        watched.add(tab.target.target_id)
        await tab.get(SITE)
        print("Open videos in the browser window. Ctrl+C here when you're finished.")

        while not browser.stopped:
            for t in list(browser.tabs):  # pick up tabs you open yourself
                if t.target.target_id not in watched:
                    try:
                        await watch(browser, t)
                        watched.add(t.target.target_id)
                    except Exception as e:
                        print(f"  (couldn't watch a tab yet: {e!r})")
            await asyncio.sleep(0.5)
    finally:
        browser.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped. Anything unfinished resumes when you open that video again.")
