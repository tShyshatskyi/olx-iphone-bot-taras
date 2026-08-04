# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Two-file Python project:

- `olx_iphone_monitor.py` — scraping/filtering/AI logic (imported by the bot).
- `olx_bot.py` — long-running Telegram bot: polls for button taps, posts new
  listings, optionally enriches them with an AI verdict.

State of already-seen listings lives in `bot_state.json`. Code comments and
console output are in Ukrainian.

## Commands

```bash
# Setup (Windows venv already present under venv/; Python 3.14)
venv/Scripts/pip install -r requirements.txt

# One-time group setup
venv\Scripts\python olx_bot.py setup

# Run the bot (normal mode)
venv\Scripts\python olx_bot.py

# With AI analysis enabled
$env:ANTHROPIC_API_KEY="sk-ant-..."; venv\Scripts\python olx_bot.py

# One-shot scrape (for testing)
venv\Scripts\python olx_bot.py scrape

# Re-post the control panel button
venv\Scripts\python olx_bot.py panel
```

```bash
# Filter/parser checks — no token, no network
python test_filters.py

# ... plus one real OLX request: proves the selectors still work and prints
# exactly what would be posted to each topic
python test_filters.py --live
```

There is no linter or build step.

## Architecture

### Main loop (`olx_bot.py → run()`)

The main loop is deliberately **single-threaded**:

1. `getUpdates` (long-poll, 20 s) — receives button taps and reactions.
2. `handle_update()` — dispatches callbacks/messages/reactions.
3. `scrape_and_post(state)` — if `SCRAPE_INTERVAL` has elapsed, fetches OLX
   and posts new listings immediately.
4. `save_state(state)`.

`scrape_and_post` posts listings **without waiting for AI** — each message goes
out in < 1 second.

### AI Worker thread

If `$ANTHROPIC_API_KEY` is set, `run()` starts a single `threading.Thread`
(daemon, name `"ai-worker"`) **before** the main loop. It runs `_ai_worker()`
in a loop forever.

**Why asynchronous?**  
Fetching the listing detail page + downloading up to 3 photos + calling the
Claude API takes 10–30 seconds per listing. Running this synchronously inside
`scrape_and_post()` would block the main loop for that entire duration, making
the bot unresponsive to button presses. The worker runs in the background while
the main loop continues polling Telegram normally.

**Queue protocol (`queue.Queue`):**  
`scrape_and_post` puts `(chat_id, message_id, listing)` tuples into the global
`_ai_queue`. The worker consumes them one by one.

**editMessageText:**  
The worker edits the already-posted message by calling `editMessageText` with:
- `text = format_listing(listing) + format_verdict_block(verdict)` — the full
  updated text.
- `reply_markup = listing_buttons(listing_id)` — **critical**: must be passed on
  every edit, otherwise Telegram removes the inline buttons.

**State mutations from the worker:**  
The worker never touches `state` at all — everything it needs travels in the queue
item. That is why there is no lock: don't add one, and don't pass `state` in.

**Crash protection:**  
The entire body of `_ai_worker`'s `while True` loop is wrapped in
`try/except Exception`. An unexpected error is logged and the loop continues —
the thread never dies silently.

### Rate limiting

| Concern | Measure |
|---|---|
| OLX IP ban | `time.sleep(AI_INTER_DELAY)` (3 s) between AI tasks in the worker |
| Max photos per listing | 3 (not 4) |
| Max AI tasks per pass | `MAX_AI_PER_PASS = 10`; only the 10 cheapest listings are analysed |
| Telegram rate limits | `time.sleep(1)` after each `sendMessage` in `scrape_and_post` |

### seen.add() placement

`seen.add(l["id"])` is called **immediately after a successful `sendMessage`**,
not at the end of the loop. This means a crash mid-pass will not cause the bot
to re-post already-sent listings on the next startup.

### Battery hard rule

Applied in **Python** after receiving the Claude response — the model's own
verdict is overridden:

```python
if battery_health_percent is not None and battery_health_percent < 90:
    verdict = "ПОГАНО"
```

This is enforced in `ask_claude_verdict()` in `olx_iphone_monitor.py` regardless
of what the model returned.

### Cost optimisation

`extract_battery_from_text(description)` runs regex patterns over the listing
description before calling the API. If a battery percentage is found in the
text, **no photos are sent** to the API (text-only request). Photos are sent
only when the percentage is absent from the text. This significantly reduces
token cost for vision calls.

Battery regex patterns recognise (case-insensitive):
- `battery health 95%`
- `акб 92` / `акб 92%`
- `стан батареї 94%`
- `ємність 88%`
- bare `92%` (fallback, only values 50–100 accepted)

## Key gotchas

- **Stop-word substring trap:** `EXCLUDE_KEYWORDS` contains `"лок"` to catch
  "icloud lock", but that substring also appears inside `"neverlock"`/`"неверлок"`
  (a *wanted* term). The code deliberately strips bare `"лок"` out of
  `STOP_KEYWORDS` and re-adds only the safe `"icloud lock"` / `"заблокован"`.
  Preserve this logic when editing keyword lists.
- **Stop words alone cannot identify a model — `MODEL_*` regexes do.** OLX's `q-`
  search is fuzzy: `"iphone 16 pro"` returns Samsung Galaxy S24, Pixel 9 Pro and
  iPhone 14 Pro too, and the *same* ad comes back for several of the three
  searches. Every entry in `SEARCHES` therefore carries a `model` regex, passed
  into `passes_filters(l, MIN_PRICE_UAH, search["model"])`. Do not try to solve
  this with stop words: `"pro max"` as a substring used to kill genuine listings
  whose title lists trade-in models (`"iPhone 16 Pro … Обмін 15 16Pro max 17"`).
  The negative lookahead in `MODEL_16_PRO` handles Pro Max without that damage.
- **`seen` is shared by all three searches, so mark it per model.** The loop at
  the end of each search adds only listings where `matches_model()` is true. Going
  back to "mark everything on the page" re-breaks the iPhone 17 Pro topic: the
  `iphone_17` search runs first, claims the Pro listings, and the Pro topic starves
  (measured: 8 of 21 matches lost every pass).
- **The search URL must carry `search[order]=created_at:desc`.** Without it OLX
  sorts by relevance, and page 1 is not the newest listings — a monitor for *new*
  ads then misses ~34 of the 47 freshest ones. It lives in `build_search_url()`.
- **`REQUIRED_KEYWORDS` is currently unused** — `passes_filters()` applies stop
  words and the model regex; it does not require neverlock keywords (sellers omit
  them, so it's intentionally soft).
- **Everything seller-controlled is `html.escape`d** before it goes into a
  `parse_mode="HTML"` message (`format_listing`, `format_verdict_block`). One raw
  `<` or `&` makes Telegram reject the send with 400 and the listing vanishes
  silently. Claude's `reasoning` counts as untrusted text here too.
- **`parse_listings()` deduplicates by id.** OLX repeats promoted ads on the same
  page (4 of 52 measured); without this each one became two Telegram messages.
- **`bot_state.json` is live state**, not a fixture — don't clear it casually or
  every existing listing will re-notify on the next run.
- **AI worker is optional** — if `ANTHROPIC_API_KEY` is not set, the worker
  thread is never started and the bot behaves identically to before AI was added.
- **`parse_listings()` is the fragile part.** OLX changes its HTML/CSS regularly.
  If the script stops finding listings, inspect a live listing card in the browser
  (F12 → Elements) and update the selectors.
- The docstring references a `README.md` for scheduling setup, but no README
  exists in the repo.

## Configuration

Tuning knobs are module-level constants:

| File | Constant | Purpose |
|---|---|---|
| `olx_iphone_monitor.py` | `MIN_PRICE_UAH` / `MAX_PRICE_UAH` | Price filter |
| `olx_bot.py` | `SCRAPE_INTERVAL` | Seconds between scrape passes |
| `olx_bot.py` | `FIRST_RUN_LIMIT` | Max listings posted on first run per model |
| `olx_bot.py` | `MAX_AI_PER_PASS` | Max listings analysed by AI per pass |
| `olx_bot.py` | `AI_INTER_DELAY` | Seconds between AI tasks (rate limiting) |
| `olx_iphone_monitor.py` | `MODEL_16_PRO` / `MODEL_17` / `MODEL_17_PRO` | Which titles belong to which topic |

Secrets:
- `TELEGRAM_BOT_TOKEN` (required) — env var, or `secrets.json` `{"bot_token": "..."}`;
  `load_token()` checks the env var first. See `secrets.json.example`.
- `ANTHROPIC_API_KEY` (optional — enables AI analysis) — env var only.
