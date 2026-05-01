# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Single-stage Playwright scraper for `teamblind.com`:

- `scrape.py` — drives a logged-in Chrome session over CDP, runs the
  `/search/<term>` query, infinite-scrolls to collect post URLs, then visits
  each post and captures the body + flattened comment list to JSON.

Modeled on the sister project at `../question_scraper` (1point3acres). Same
CDP-attach pattern, same human-like dwell behavior, same atomic incremental
saves. Differences: no images, no author handles, no date filter (capped by
`--max-threads` instead), flat output filename per month.

## Prerequisites (required before running `scrape.py`)

The scraper **does not launch its own browser.** It attaches to an existing
Chrome instance over CDP so it runs inside a real, logged-in profile.

1. Quit Chrome, then start it with remote debugging:

   ```
   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
       --remote-debugging-port=9222 \
       --user-data-dir="$HOME/chrome-cdp-profile"
   ```

2. In that Chrome window, log in to `https://www.teamblind.com/`.
3. Keep `chrome://settings/performance` → **Memory Saver OFF** (or add the site
   to "Always keep active"). Discarded tabs surface as `TargetClosedError` and
   kill the run. Plug in the laptop for the same reason.

## Commands

```
python3 scrape.py openai                           # default --max-threads 100
python3 scrape.py "machine learning" --max-threads 50
python3 scrape.py openai --inspect                 # dump live HTML for selector tuning
```

No tests, no build step, no linter.

Dependencies: `pip install playwright` + `playwright install chromium` (the
chromium download is only used as a fallback; the real flow uses system Chrome
via CDP).

## Output layout

```
scraped/<term>_<YY>_<MM>.json
inspect/search.html
inspect/post.html
```

`<YY>_<MM>` is the **scrape time**, not a thread date. Re-running the same term
in the same calendar month appends to (and dedupes against) the same file.

Output JSON shape:

```json
{
  "search_term": "openai",
  "scraped_at": "2026-04-30T12:00:00",
  "count": 42,
  "threads": [
    {
      "title": "...",
      "url": "https://www.teamblind.com/post/...",
      "company": "Anthropic",
      "body": "...",
      "comments": [
        {
          "text": "...",
          "company": "Meta",
          "replies": [
            {"text": "...", "company": "Google"}
          ]
        }
      ]
    }
  ]
}
```

## Architecture

Flow in `scrape.py`:

1. `connect_to_chrome` — attaches to CDP on `:9222` (errors if Chrome isn't
   launched with `--remote-debugging-port=9222`).
2. `ensure_logged_in` — navigates to the homepage and probes `SEL_LOGGED_IN`.
   If not logged in, polls every 2s for up to 5 min while the user signs in
   manually in the same Chrome window.
3. `goto_search(term)` → `gather_post_urls_via_scroll(max_threads)` —
   infinite-scrolls the search results, deduping by `/post/<slug>` URL. Stops
   on `max_threads` reached or 4 stagnant scroll rounds.
4. `scrape_all(posts, term)` — visits each post URL, captures title + body +
   comments, saves a full JSON snapshot after every thread (atomic temp-file +
   rename).

Per-thread (`scrape_thread`):

- `bring_to_front()` — Chrome discards background tabs first under memory
  pressure; foregrounding makes us less likely to be killed.
- `read_like_human()` — initial dwell, chunked scrolls, occasional scroll-back.
- `scroll_to_bottom()` — drives lazy-loaded comments into the DOM.
- `expand_replies()` — clicks "View replies" / "Show more" toggles, bounded.
- `extract_comments()` — flat list of `{text}` dicts, deduped.

Invariants:

- **Resume is URL-keyed and cross-month.** `load_existing(term)` globs
  `scraped/<term>_NN_NN.json` (strict 2-digit month/year — won't false-match a
  similarly-prefixed term). Threads with a non-empty body are skipped on
  re-run; null-body entries are retried. When a URL appears in multiple
  monthly files, the body-present version wins so a half-failed prior run
  can't shadow a successful re-scrape.
- **Save path is computed up-front** from `(term, scrape time)`, so every
  incremental save in a run targets the same file even across crashes.
  Earlier months' files are read-only sources of cache, never mutated.
- **Comments are 2-level**: each top-level comment carries a `replies` list,
  flat (Blind itself only renders one indent level). Deeper threads collapse
  into the same flat list at the parent level.

## Selectors

Confirmed against `inspect/{search,post,homepage}.html` (Apr 2026). Blind's
`data-testid` attributes survive Tailwind class-hash churn, so the selectors
prefer those over class-name matching:

- `[data-testid="article-preview-card"]` — search result card
- `a[data-testid="article-preview-click-box"]` — post URL link
- `[data-testid="article-preview-title"]` — post title in search results
- `[data-testid="article-title"]` — post title on the post page
- `[data-testid="article-title"] + p` — post body (next-sibling)
- `section:has([data-testid="article-title"]) a[href^="/company/"]` — OP company badge
- `[id^="comment-group-"]` — top-level comment thread wrapper
- `[id^="comment-"]:not([id^="comment-group-"])` — individual comment node
- `a[href^="/company/"]` (within a comment) — commenter company badge
- `button[aria-expanded="false"]` containing "more repl" — reply expand toggle

Comment nesting on Blind is exactly **two levels** — a parent comment and a
flat list of replies, both rendered with `pl-[52px]` indentation. Deeper
threads are collapsed into the same flat reply list.

Re-run `--inspect` if Blind ships a UI change and selectors break. Diagnostics:

- `gather_post_urls_via_scroll` reports `+0` from the start → search selectors broken.
- Per-thread `body=no` everywhere → post-page selectors broken.
- `comments=0+0` everywhere → comment-group selector broken.

## Search-results cap

Blind serves at most **20 results per `/search/<term>` page** with no infinite
scroll or "load more" affordance. `--max-threads N` with N > 20 will still
return only ~20 threads from a single term. Run multiple, more-specific
searches (e.g. "Anthropic onsite", "Anthropic SWE", "Anthropic L5") to widen
coverage.

## Human-like behavior (don't trip anti-bot)

`scrape.py` interleaves realistic dwell time so Cloudflare and Chrome's
tab-discarding don't punish us:

- `read_like_human(page)` — 5–10s initial dwell, 2–4 scroll chunks each
  followed by 6–12s dwell, 30% chance of a brief scroll-back (4–8s).
- `gather_post_urls_via_scroll` — 5–10s dwell between scroll-down rounds on
  the search-results page.
- `idle_with_activity(page, duration)` — all pauses ≥5s wrap this, which nudges
  `page.mouse.move` to a random viewport location every 3–7s. Prevents macOS
  battery saver / Chrome discarding the tab as inactive.
- `scrape_thread` calls `page.bring_to_front()` before each navigation.
- Inter-thread pauses: 10–22s normally, 15% chance of a 35–75s "longer break."
- `expand_replies` adds 0.6–1.4s before and 1.0–2.2s after each click.

Calibrated for a fast-but-real reader — long enough to actually consume a
post body, short enough to finish 100 threads in a reasonable session.

Do not remove these without thinking — the sister project hit `TargetClosedError`
repeatedly before they were added.

## Never commit

- `chrome_profile/` — cookies, Login Data, session storage. Treat any leak as
  credential compromise.
- `scraped/` — third-party thread contents.
- `inspect/` — raw page dumps include logged-in user state.

All four are gitignored.

## Known gotchas

- **Selectors break first.** Any UI change on Blind's side will break a SEL_*
  constant before anything else. Re-run `--inspect` and adjust.
- **`comments: []` does not mean "no comments"** — it can also mean the
  comment selector is wrong, or comments lazy-loaded after `scroll_to_bottom`
  finished. Cross-check against the live page.
- **`title` and `body` of `None`** indicates broken post-page selectors, not a
  deleted post. Inspect the actual HTML.
- Search terms with spaces work (`"machine learning"`) — the URL template
  passes the term through unencoded; Blind's router handles it.
