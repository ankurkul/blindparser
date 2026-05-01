"""Scraper for teamblind.com.

This script does NOT launch its own browser. It attaches to a Chrome window
that you launch yourself with remote debugging enabled, so the scraper drives
your real, logged-in session (no Cloudflare challenge, no fresh-fingerprint
heuristics).

Startup (macOS):

  1. Quit any running Chrome, then start it with remote debugging:

       "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \\
           --remote-debugging-port=9222 \\
           --user-data-dir="$HOME/chrome-cdp-profile"

  2. In that Chrome window, log into https://www.teamblind.com/.

  3. First time only — dump live HTML so we can fill in real selectors:
        python3 scrape.py openai --inspect
     Then refine the selector constants below from inspect/search.html and
     inspect/post.html.

  4. Run the real scrape:
        python3 scrape.py openai
        python3 scrape.py "machine learning" --max-threads 50
"""

import argparse
import asyncio
import json
import random
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin
from playwright.async_api import async_playwright

HOMEPAGE = "https://www.teamblind.com"
SEARCH_URL_TEMPLATE = "https://www.teamblind.com/search/{term}"
CDP_URL = "http://localhost:9222"
LOGIN_TIMEOUT_SEC = 300
OUTPUT_DIR = Path("scraped")
INSPECT_DIR = Path("inspect")

# --- Selectors ---------------------------------------------------------------
# Blind ships a React/Next.js app; class names are hashed and change on every
# rebuild. These are first-pass guesses — verify against inspect/*.html on the
# first run and tighten as needed.
#
# Selectors are written tolerantly (multi-fallback / attribute-contains) so a
# minor UI revision doesn't immediately break the scrape.
SEL_LOGGED_IN = (
    '[data-testid="profile-menu"], a[href*="logout" i], '
    'button[aria-label*="profile" i], img[alt*="profile" i]'
)
SEL_SEARCH_RESULT_LINK = 'a[href^="/post/"]'
SEL_POST_TITLE = 'h1, [class*="postTitle" i], [class*="title" i] h1'
SEL_POST_BODY = (
    'article, [class*="postContent" i], [class*="post-body" i], '
    '[class*="content" i] [class*="body" i]'
)
SEL_COMMENT_LIST = '[class*="comment" i][class*="list" i], ul[class*="comment" i]'
SEL_COMMENT_NODE = (
    '[data-testid*="comment" i], li[class*="comment" i], '
    'article[class*="comment" i]'
)
SEL_COMMENT_TEXT = '[class*="content" i], [class*="body" i], p'
# Toggles like "View 3 replies" / "Show more replies".
SEL_REPLY_TOGGLE = 'button, [role="button"]'
# -----------------------------------------------------------------------------

POST_URL_RE = re.compile(r"^/post/[^/?#]+")


async def human_pause(lo=2, hi=4):
    await asyncio.sleep(random.uniform(lo, hi))


async def idle_with_activity(page, duration):
    """Sleep for `duration` seconds, nudging the mouse every few seconds. Real
    input events keep macOS off battery saver and prevent Chrome from
    discarding the tab as inactive during long pauses."""
    loop = asyncio.get_event_loop()
    end = loop.time() + duration
    while True:
        remaining = end - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, random.uniform(2.0, 5.0)))
        if loop.time() >= end:
            return
        try:
            await page.mouse.move(random.randint(100, 1100), random.randint(100, 700))
        except Exception:
            return


async def is_logged_in(page, wait_sec=5):
    try:
        await page.wait_for_selector(
            SEL_LOGGED_IN, timeout=wait_sec * 1000, state="attached"
        )
        return True
    except Exception:
        return False


async def wait_for_login(page, timeout_sec=LOGIN_TIMEOUT_SEC):
    print("=" * 60)
    print("Not logged in. Please log into teamblind.com in the Chrome window.")
    print(f"Waiting up to {timeout_sec}s ({timeout_sec // 60} min).")
    print("=" * 60)
    end = asyncio.get_event_loop().time() + timeout_sec
    while asyncio.get_event_loop().time() < end:
        if await is_logged_in(page, wait_sec=2):
            return True
        await asyncio.sleep(2)
    return False


async def ensure_logged_in(page):
    await page.goto(HOMEPAGE, timeout=60000)
    await page.wait_for_load_state("domcontentloaded")
    await human_pause(2, 4)
    if await is_logged_in(page):
        print("Logged in — using existing Chrome session.")
        return True
    return await wait_for_login(page)


async def goto_search(page, term):
    url = SEARCH_URL_TEMPLATE.format(term=term)
    await page.goto(url, timeout=60000)
    await page.wait_for_load_state("domcontentloaded")
    await human_pause(2, 4)
    try:
        await page.wait_for_selector(SEL_SEARCH_RESULT_LINK, timeout=20000)
    except Exception:
        print("  (no results visible — check SEL_SEARCH_RESULT_LINK)")


async def gather_post_urls_via_scroll(page, max_threads):
    """Infinite-scroll the results until we have `max_threads` unique post URLs
    or scrolling produces no new ones for a few rounds.

    Returns ordered list of {title, url}.
    """
    seen = {}
    stagnant_rounds = 0
    rounds = 0
    while len(seen) < max_threads and stagnant_rounds < 4:
        rounds += 1
        anchors = await page.query_selector_all(SEL_SEARCH_RESULT_LINK)
        before = len(seen)
        for a in anchors:
            href = await a.get_attribute("href")
            if not href or not POST_URL_RE.match(href):
                continue
            full = urljoin(HOMEPAGE, href.split("?")[0].split("#")[0])
            if full in seen:
                continue
            try:
                raw = (await a.inner_text()).strip()
            except Exception:
                raw = ""
            title = raw.splitlines()[0] if raw else ""
            seen[full] = {"url": full, "title": title}
            if len(seen) >= max_threads:
                break
        added = len(seen) - before
        print(f"  scroll round {rounds}: +{added} (total {len(seen)})")
        if added == 0:
            stagnant_rounds += 1
        else:
            stagnant_rounds = 0
        # Human-like: scroll about a viewport, then dwell.
        await page.evaluate(
            "window.scrollBy(0, document.documentElement.clientHeight * 0.85)"
        )
        await idle_with_activity(page, random.uniform(2.5, 5.0))
    return list(seen.values())[:max_threads]


async def read_like_human(page):
    """Land on a thread, scroll in chunks with dwell pauses, occasionally
    scroll back. Dwell pauses include sporadic mouse movement so the OS/Chrome
    don't classify us as idle."""
    await idle_with_activity(page, random.uniform(3, 7))
    for _ in range(random.randint(2, 4)):
        scroll_px = random.randint(250, 600)
        await page.evaluate(f"window.scrollBy(0, {scroll_px})")
        await idle_with_activity(page, random.uniform(4, 9))
    if random.random() < 0.3:
        await page.evaluate(f"window.scrollBy(0, -{random.randint(150, 400)})")
        await idle_with_activity(page, random.uniform(2, 5))


async def scroll_to_bottom(page, max_rounds=20):
    """Scroll to the bottom of the page in chunks so lazy-loaded comments
    render. Stops when the document height stops growing or `max_rounds` hit."""
    last_height = -1
    for _ in range(max_rounds):
        height = await page.evaluate("document.body.scrollHeight")
        if height == last_height:
            return
        last_height = height
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await idle_with_activity(page, random.uniform(1.5, 3.0))


async def expand_replies(page, max_clicks=30):
    """Click any 'View replies' / 'Show more' toggles so nested comments enter
    the DOM. Bounded — stops when no matching toggles remain or after
    `max_clicks` total clicks."""
    clicks = 0
    while clicks < max_clicks:
        toggles = await page.query_selector_all(SEL_REPLY_TOGGLE)
        clicked_this_round = False
        for t in toggles:
            try:
                txt = (await t.inner_text()).strip().lower()
            except Exception:
                continue
            if "repl" not in txt:
                continue
            if not ("view" in txt or "show" in txt or "more" in txt):
                continue
            try:
                await t.scroll_into_view_if_needed()
                await human_pause(0.3, 0.9)
                await t.click()
                clicks += 1
                clicked_this_round = True
                await human_pause(0.5, 1.2)
            except Exception:
                pass
            if clicks >= max_clicks:
                break
        if not clicked_this_round:
            return


async def extract_comments(page):
    """Return comments as a flat list of {text} dicts. Replies, if expanded,
    appear inline in the DOM and get picked up here too. Once we lock in real
    selectors we can rebuild a parent->child tree from indentation/role attrs."""
    nodes = await page.query_selector_all(SEL_COMMENT_NODE)
    out = []
    seen_text = set()
    for n in nodes:
        try:
            txt_el = await n.query_selector(SEL_COMMENT_TEXT)
            txt = (await (txt_el or n).inner_text()).strip()
        except Exception:
            continue
        if not txt or txt in seen_text:
            continue
        seen_text.add(txt)
        out.append({"text": txt})
    return out


async def scrape_thread(page, url):
    """Visit a post URL; return {title, url, body, comments}."""
    try:
        await page.bring_to_front()
    except Exception:
        pass
    await page.goto(url, timeout=60000)
    await page.wait_for_load_state("domcontentloaded")
    await read_like_human(page)

    title_el = await page.query_selector(SEL_POST_TITLE)
    title = (await title_el.inner_text()).strip() if title_el else None

    body_el = await page.query_selector(SEL_POST_BODY)
    body = (await body_el.inner_text()).strip() if body_el else None

    await scroll_to_bottom(page)
    await expand_replies(page)
    await human_pause(1, 2)
    comments = await extract_comments(page)
    print(f"  body={'yes' if body else 'no'}  comments={len(comments)}")
    return {"title": title, "url": url, "body": body, "comments": comments}


def compute_save_path(term):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", term).strip("_") or "search"
    return OUTPUT_DIR / f"{safe}_{now:%y_%m}.json"


def load_existing(out_path):
    """Return {url: entry} for threads already saved at `out_path`. Used to
    skip already-scraped posts on re-runs in the same month."""
    if not out_path.exists():
        return {}
    try:
        payload = json.loads(out_path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return {
        t["url"]: t
        for t in payload.get("threads", []) or []
        if isinstance(t, dict) and t.get("url")
    }


def save_snapshot(results, path, term):
    """Atomic write — temp file + rename — so a crash mid-write can't leave
    half-serialized JSON on disk."""
    payload = {
        "search_term": term,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(results),
        "threads": results,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    tmp.replace(path)


async def scrape_all(page, posts, term):
    out_path = compute_save_path(term)
    existing = load_existing(out_path)
    if existing:
        print(f"Resume: {len(existing)} threads already cached in {out_path.name}")
    results = []
    total = len(posts)
    for i, p in enumerate(posts, 1):
        prior = existing.get(p["url"])
        if prior and prior.get("body"):
            print(f"[{i}/{total}] (cached) {p.get('title') or p['url']}")
            results.append(prior)
            save_snapshot(results, out_path, term)
            continue
        print(f"[{i}/{total}] {p.get('title') or p['url']}")
        try:
            entry = await scrape_thread(page, p["url"])
        except Exception as e:
            print(f"  failed: {type(e).__name__}: {e}")
            entry = {
                "title": p.get("title"),
                "url": p["url"],
                "body": None,
                "comments": [],
            }
        results.append(entry)
        save_snapshot(results, out_path, term)
        if i == total:
            break
        if random.random() < 0.15:
            pause = random.uniform(20, 45)
            print(f"  (longer break: {pause:.0f}s)")
            await idle_with_activity(page, pause)
        else:
            await idle_with_activity(page, random.uniform(5, 12))
    return results, out_path


async def connect_to_chrome(p):
    try:
        return await p.chromium.connect_over_cdp(CDP_URL)
    except Exception as e:
        print(f"Could not connect to Chrome at {CDP_URL}: {e}")
        print()
        print("Start Chrome with remote debugging first. On macOS:")
        print('  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \\')
        print("    --remote-debugging-port=9222 \\")
        print('    --user-data-dir="$HOME/chrome-cdp-profile"')
        raise


async def dump_inspect(page, term):
    """Save the live HTML of the search page and a sample post page so we can
    fill in the real selector constants. Run once per significant UI change."""
    INSPECT_DIR.mkdir(exist_ok=True)
    await goto_search(page, term)
    await idle_with_activity(page, 4)
    (INSPECT_DIR / "search.html").write_text(await page.content())
    print(f"  wrote {INSPECT_DIR / 'search.html'}")

    anchors = await page.query_selector_all('a[href^="/post/"]')
    if not anchors:
        print("  no post links visible — adjust SEL_SEARCH_RESULT_LINK first")
        return
    href = await anchors[0].get_attribute("href")
    sample = urljoin(HOMEPAGE, href)
    await page.goto(sample, timeout=60000)
    await page.wait_for_load_state("domcontentloaded")
    await idle_with_activity(page, 5)
    await scroll_to_bottom(page, max_rounds=10)
    (INSPECT_DIR / "post.html").write_text(await page.content())
    print(f"  wrote {INSPECT_DIR / 'post.html'}  (sample: {sample})")


async def scrape(term, max_threads, inspect):
    async with async_playwright() as p:
        browser = await connect_to_chrome(p)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        try:
            if not await ensure_logged_in(page):
                print("Still not logged in — aborting scrape.")
                return
            if inspect:
                await dump_inspect(page, term)
                return
            print(f"Searching for: {term}")
            print(f"Max threads: {max_threads}")
            await goto_search(page, term)
            posts = await gather_post_urls_via_scroll(page, max_threads)
            print(f"Collected {len(posts)} post URLs")
            if not posts:
                print("Nothing to scrape.")
                return
            try:
                results, out_path = await scrape_all(page, posts, term)
                print(f"Saved {len(results)}/{len(posts)} threads → {out_path}")
            except Exception as e:
                print(f"\nScrape interrupted: {type(e).__name__}: {e}")
                print("Partial results were saved after each successful thread.")
        finally:
            try:
                await page.close()
            except Exception:
                pass


def parse_args():
    parser = argparse.ArgumentParser(
        description="Scrape teamblind.com search results into JSON."
    )
    parser.add_argument("term", help="Search term, e.g. openai or 'machine learning'.")
    parser.add_argument(
        "--max-threads",
        type=int,
        default=100,
        help="Max threads to scrape (default: 100).",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Dump search.html and a sample post.html under ./inspect/ for selector tuning, then exit.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    asyncio.run(scrape(args.term, args.max_threads, args.inspect))
