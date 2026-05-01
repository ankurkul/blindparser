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
# Confirmed against inspect/{search,post,homepage}.html (Apr 2026). Blind's
# data-testid attributes survive Tailwind class-hash churn, so prefer those.
#
# Search results page:
SEL_SEARCH_RESULT_CARD = '[data-testid="article-preview-card"]'
SEL_SEARCH_RESULT_LINK = 'a[data-testid="article-preview-click-box"]'
SEL_SEARCH_RESULT_TITLE = '[data-testid="article-preview-title"]'
# Post page:
SEL_POST_TITLE = '[data-testid="article-title"]'
# OP body — the post title is in <h1 data-testid="article-title">; the body is
# its next-sibling <p>.
SEL_POST_BODY = '[data-testid="article-title"] + p'
# Author company badge appears as `<a href="/company/<name>">` inside the post
# header section. Scoped via :has() so we don't match the first comment's
# company link.
SEL_POST_AUTHOR_COMPANY = (
    'section:has([data-testid="article-title"]) a[href^="/company/"]'
)
# Comment structure: <div id="comment-group-<id>"> wraps the parent comment +
# (optional) reply container. Inside the group, descendants matching
# SEL_COMMENT_NODE are the parent (first) and flat replies (rest).
SEL_COMMENT_GROUP = '[id^="comment-group-"]'
SEL_COMMENT_NODE = '[id^="comment-"]:not([id^="comment-group-"])'
# Within a comment node, the body text is in a <p> (typically with
# whitespace-pre-wrap). The author company is the first /company/ link.
SEL_COMMENT_TEXT = "p"
SEL_COMMENT_AUTHOR_COMPANY = 'a[href^="/company/"]'
# Buttons like "View 3 more replies..." that hide deeper threads. Their
# aria-expanded flips to "true" after click.
SEL_REPLY_TOGGLE = 'button[aria-expanded="false"]'
# Logged-out heuristic: Blind shows a "Sign in" / "Log in" CTA in the header
# only when logged out. Its absence indicates a logged-in session.
SEL_SIGN_IN_CTA = (
    'a[href*="/login" i], a[href*="/signin" i], '
    'button:has-text("Sign in"), button:has-text("Log in")'
)
# -----------------------------------------------------------------------------

POST_URL_RE = re.compile(r"^/post/[^/?#]+")


async def human_pause(lo=3, hi=6):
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
        await asyncio.sleep(min(remaining, random.uniform(3.0, 7.0)))
        if loop.time() >= end:
            return
        try:
            await page.mouse.move(random.randint(100, 1100), random.randint(100, 700))
        except Exception:
            return


async def is_logged_in(page, wait_sec=5):
    """Heuristic: when logged out, Blind renders a 'Sign in' CTA in the
    header. Its absence is taken as logged-in. Wait briefly for the SPA to
    hydrate before checking — otherwise we'd false-positive on first paint."""
    try:
        await page.wait_for_load_state("networkidle", timeout=wait_sec * 1000)
    except Exception:
        pass
    try:
        signin = await page.query_selector(SEL_SIGN_IN_CTA)
        return signin is None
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


async def ensure_logged_in(page, skip_check=False):
    # wait_until="domcontentloaded" — Blind keeps long-lived connections open
    # so the default "load" event can hang past 60s. domcontentloaded fires as
    # soon as the HTML is parsed, which is enough for our subsequent selectors.
    await page.goto(HOMEPAGE, timeout=60000, wait_until="domcontentloaded")
    await human_pause(3, 6)
    if skip_check:
        print("Skipping login check (--skip-login-check). Assuming logged in.")
        return True
    if await is_logged_in(page):
        print("Logged in — using existing Chrome session.")
        return True
    return await wait_for_login(page)


async def goto_search(page, term):
    url = SEARCH_URL_TEMPLATE.format(term=term)
    await page.goto(url, timeout=60000, wait_until="domcontentloaded")
    await human_pause(4, 7)
    try:
        await page.wait_for_selector(SEL_SEARCH_RESULT_LINK, timeout=20000)
    except Exception:
        print("  (no results visible — check SEL_SEARCH_RESULT_LINK)")


async def gather_post_urls_via_scroll(page, max_threads):
    """Collect post URLs from the search-results page.

    Blind caps a single search query at 20 results — there's no infinite-scroll
    or 'load more' affordance on this surface. We still scroll a bit (humanlike
    + in case Blind ever serves more), but exit fast on stagnation.

    Returns ordered list of {title, url}.
    """
    seen = {}
    stagnant_rounds = 0
    rounds = 0
    while len(seen) < max_threads and stagnant_rounds < 2:
        rounds += 1
        cards = await page.query_selector_all(SEL_SEARCH_RESULT_CARD)
        before = len(seen)
        for card in cards:
            link = await card.query_selector(SEL_SEARCH_RESULT_LINK)
            if not link:
                continue
            href = await link.get_attribute("href")
            if not href or not POST_URL_RE.match(href):
                continue
            full = urljoin(HOMEPAGE, href.split("?")[0].split("#")[0])
            if full in seen:
                continue
            title_el = await card.query_selector(SEL_SEARCH_RESULT_TITLE)
            title = (await title_el.inner_text()).strip() if title_el else ""
            seen[full] = {"url": full, "title": title}
            if len(seen) >= max_threads:
                break
        added = len(seen) - before
        print(f"  scroll round {rounds}: +{added} (total {len(seen)})")
        if added == 0:
            stagnant_rounds += 1
        else:
            stagnant_rounds = 0
        if len(seen) >= max_threads:
            break
        # Human-like: scroll about a viewport, then dwell long enough to skim
        # a handful of post titles.
        await page.evaluate(
            "window.scrollBy(0, document.documentElement.clientHeight * 0.85)"
        )
        await idle_with_activity(page, random.uniform(5.0, 10.0))
    return list(seen.values())[:max_threads]


async def read_like_human(page):
    """Land on a thread, scroll in chunks with dwell pauses, occasionally
    scroll back. Dwell pauses include sporadic mouse movement so the OS/Chrome
    don't classify us as idle. Dwells are tuned for a fast-but-real reader —
    long enough to actually consume a post."""
    await idle_with_activity(page, random.uniform(5, 10))
    for _ in range(random.randint(2, 4)):
        scroll_px = random.randint(250, 600)
        await page.evaluate(f"window.scrollBy(0, {scroll_px})")
        await idle_with_activity(page, random.uniform(6, 12))
    if random.random() < 0.3:
        await page.evaluate(f"window.scrollBy(0, -{random.randint(150, 400)})")
        await idle_with_activity(page, random.uniform(4, 8))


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
        await idle_with_activity(page, random.uniform(3.0, 6.0))


async def expand_replies(page, max_clicks=200):
    """Click 'View N more replies...' toggles so deeper replies hydrate into
    the DOM. Bounded by `max_clicks` total. Each click flips the button's
    aria-expanded to 'true', so the same loop selector won't re-pick it."""
    clicks = 0
    while clicks < max_clicks:
        toggles = await page.query_selector_all(SEL_REPLY_TOGGLE)
        clicked_this_round = False
        for t in toggles:
            try:
                txt = (await t.inner_text()).strip().lower()
            except Exception:
                continue
            if "more" not in txt or "repl" not in txt:
                continue
            try:
                await t.scroll_into_view_if_needed()
                await human_pause(0.6, 1.4)
                await t.click()
                clicks += 1
                clicked_this_round = True
                await human_pause(1.0, 2.2)
            except Exception:
                pass
            if clicks >= max_clicks:
                break
        if not clicked_this_round:
            return
    if clicks:
        print(f"  expanded {clicks} reply group(s)")


async def _first_text(elements):
    """Return the inner_text of the first element with non-empty text, or None.

    Each Blind comment has two `/company/<X>` anchors — a logo wrapper around
    an <img> (empty innerText) followed by the labeled link with the company
    name. query_selector picks the first one and yields "", so we have to walk
    the list and skip text-empty anchors."""
    for el in elements:
        try:
            text = (await el.inner_text()).strip()
        except Exception:
            continue
        if text:
            return text
    return None


async def _extract_comment_node(node):
    """Pull {text, company} out of a single DOM comment node."""
    try:
        txt_el = await node.query_selector(SEL_COMMENT_TEXT)
        text = (await (txt_el or node).inner_text()).strip() if txt_el else ""
    except Exception:
        text = ""
    company = None
    try:
        links = await node.query_selector_all(SEL_COMMENT_AUTHOR_COMPANY)
        company = await _first_text(links)
    except Exception:
        pass
    return {"text": text, "company": company}


async def extract_comments(page):
    """Walk the DOM and return a list of top-level comments, each with a
    `replies` list. Blind nests replies one level deep under each comment-group,
    so the structure is: parent comment + flat list of replies."""
    groups = await page.query_selector_all(SEL_COMMENT_GROUP)
    out = []
    for g in groups:
        nodes = await g.query_selector_all(SEL_COMMENT_NODE)
        if not nodes:
            continue
        parent = await _extract_comment_node(nodes[0])
        if not parent["text"]:
            continue
        replies = []
        for r in nodes[1:]:
            data = await _extract_comment_node(r)
            if data["text"]:
                replies.append(data)
        parent["replies"] = replies
        out.append(parent)
    return out


async def scrape_thread(page, url):
    """Visit a post URL; return {title, url, body, comments}."""
    try:
        await page.bring_to_front()
    except Exception:
        pass
    await page.goto(url, timeout=60000, wait_until="domcontentloaded")
    await read_like_human(page)

    title_el = await page.query_selector(SEL_POST_TITLE)
    title = (await title_el.inner_text()).strip() if title_el else None

    body_el = await page.query_selector(SEL_POST_BODY)
    body = (await body_el.inner_text()).strip() if body_el else None

    # OP company badge — scoped to the post header section so it doesn't pick
    # up the first comment's company link if the OP has no badge. Like comments,
    # the OP can have both a logo-wrapper anchor and a labeled name anchor; pick
    # the first with non-empty text.
    company_links = await page.query_selector_all(SEL_POST_AUTHOR_COMPANY)
    company = await _first_text(company_links)

    # Trigger comment hydration, then expand all reply chains, then re-scroll
    # in case the expansion added new height.
    await scroll_to_bottom(page)
    await expand_replies(page)
    await scroll_to_bottom(page, max_rounds=5)
    await human_pause(1.5, 3.0)
    comments = await extract_comments(page)
    reply_count = sum(len(c.get("replies") or []) for c in comments)
    print(
        f"  body={'yes' if body else 'no'}  company={company or '?'}  "
        f"comments={len(comments)}+{reply_count}"
    )
    return {
        "title": title,
        "url": url,
        "company": company,
        "body": body,
        "comments": comments,
    }


def _safe_term(term):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", term).strip("_") or "search"


def compute_save_path(term):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    return OUTPUT_DIR / f"{_safe_term(term)}_{now:%y_%m}.json"


def load_existing(term):
    """Return {url: entry} for every thread previously saved under the same
    search term, across all monthly snapshots. Strict glob `<term>_NN_NN.json`
    avoids matching a similarly-prefixed term (e.g. `openai` vs `openai_4o`).

    A URL present here with a non-empty body is skipped on re-run; one with a
    null body is retried."""
    if not OUTPUT_DIR.exists():
        return {}
    cache = {}
    pattern = f"{_safe_term(term)}_[0-9][0-9]_[0-9][0-9].json"
    for f in OUTPUT_DIR.glob(pattern):
        try:
            payload = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        for t in payload.get("threads") or []:
            if not (isinstance(t, dict) and t.get("url")):
                continue
            url = t["url"]
            # Prefer the entry with a non-empty body so a half-failed run from
            # one month doesn't shadow a successful re-scrape from another.
            existing = cache.get(url)
            if existing and existing.get("body") and not t.get("body"):
                continue
            cache[url] = t
    return cache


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
    existing = load_existing(term)
    if existing:
        print(f"Resume: {len(existing)} threads already cached for '{term}'")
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
                "company": None,
                "body": None,
                "comments": [],
            }
        results.append(entry)
        save_snapshot(results, out_path, term)
        if i == total:
            break
        if random.random() < 0.15:
            pause = random.uniform(35, 75)
            print(f"  (longer break: {pause:.0f}s)")
            await idle_with_activity(page, pause)
        else:
            await idle_with_activity(page, random.uniform(10, 22))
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
    """Save the live HTML of the homepage, search page, and a sample post page
    so we can fill in the real selector constants. Run once per significant UI
    change."""
    INSPECT_DIR.mkdir(exist_ok=True)
    # Homepage first — used for the logged-in heuristic check on real runs.
    await page.goto(HOMEPAGE, timeout=60000, wait_until="domcontentloaded")
    await idle_with_activity(page, 4)
    (INSPECT_DIR / "homepage.html").write_text(await page.content())
    print(f"  wrote {INSPECT_DIR / 'homepage.html'}")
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
    await page.goto(sample, timeout=60000, wait_until="domcontentloaded")
    await idle_with_activity(page, 5)
    await scroll_to_bottom(page, max_rounds=10)
    (INSPECT_DIR / "post.html").write_text(await page.content())
    print(f"  wrote {INSPECT_DIR / 'post.html'}  (sample: {sample})")


async def scrape(term, max_threads, inspect, skip_login_check):
    async with async_playwright() as p:
        browser = await connect_to_chrome(p)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        try:
            # Inspect mode never blocks on login detection — its whole purpose is
            # to capture HTML we use to fix the login selector.
            if not await ensure_logged_in(page, skip_check=skip_login_check or inspect):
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
        help="Dump homepage.html, search.html, and a sample post.html under ./inspect/ for selector tuning, then exit.",
    )
    parser.add_argument(
        "--skip-login-check",
        action="store_true",
        help="Skip the logged-in detector and proceed assuming the Chrome session is logged in. Use when SEL_LOGGED_IN is wrong.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    asyncio.run(scrape(args.term, args.max_threads, args.inspect, args.skip_login_check))
