import asyncio
import json
import os
import sys
from urllib.parse import quote

import nodriver as uc

BASE = "https://evilenlucifervk.com/search?letter="
LETTERS = ["%23"] + [chr(c) for c in range(ord("A"), ord("Z") + 1)]
OUT = "slugs.txt"
QUIET_SECONDS = 30  # move to the next letter after this long with nothing new
EMPTY_SECONDS = 90  # give up on a letter that never shows any artists

# Grab what's on screen, then scroll further (works for the window or an inner scroll box)
SCRAPE_JS = """
(() => {
    const cards = [...document.querySelectorAll('.band-flip-card[data-artist-slug]')];
    const slugs = cards.map(c => c.dataset.artistSlug);
    if (cards.length) cards[cards.length - 1].scrollIntoView({block: 'end'});
    window.scrollBy(0, window.innerHeight);
    return JSON.stringify(slugs);
})()
"""


async def scrape_letter(tab, letter, seen, out):
    loop = asyncio.get_running_loop()
    found = set()
    start = last_new = loop.time()
    next_warn = start + QUIET_SECONDS
    error = None

    while True:
        try:
            res = await tab.evaluate(SCRAPE_JS)
            # Encoded so odd characters are safe in both the URL and the shell
            slugs = {quote(s, safe="") for s in json.loads(res) if s}
            error = None
        except Exception as e:  # page mid-load, Cloudflare check, reload, etc.
            slugs, error = set(), e

        new = slugs - found
        if new:
            found |= new
            last_new = loop.time()
            for slug in sorted(new - seen):
                out.write(slug + "\n")
            out.flush()
            seen |= new
            print(f"  {letter}: {len(found)} artists")
        elif found and loop.time() - last_new >= QUIET_SECONDS:
            return len(found)
        elif not found and loop.time() - start >= EMPTY_SECONDS:
            print(f"  {letter}: no artists, moving on")
            return 0
        elif not found and loop.time() >= next_warn:
            print(f"  {letter}: nothing yet, check the browser window" + (f" ({error!r})" if error else ""))
            next_warn = loop.time() + QUIET_SECONDS

        await asyncio.sleep(1)


async def main():
    seen = set()
    if os.path.exists(OUT):
        with open(OUT) as f:
            seen = set(f.read().split())

    # Same profile as moray.py, so you stay logged in
    browser = await uc.start(user_data_dir=os.path.join(os.getcwd(), "chrome_profile"))
    totals = {}
    try:
        with open(OUT, "a") as out:
            # Optionally pass letters to do only those: python3 slugs.py Y Z
            letters = [quote(a.upper()) for a in sys.argv[1:]] or LETTERS
            for letter in letters:
                print(f"\nLetter {letter}")
                tab = await browser.get(BASE + letter)
                await asyncio.sleep(2)
                totals[letter] = await scrape_letter(tab, letter, seen, out)
    finally:
        browser.stop()

    print("\nPer letter:", totals)
    print(f"{len(seen)} unique slugs in {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
