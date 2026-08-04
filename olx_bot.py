#!/usr/bin/env python3
"""
OLX -> Telegram forum-group bot.

Scrapes OLX for several iPhone models and posts new listings into per-model
Topics ("folders") of a Telegram forum group. Each listing carries inline
buttons to file it:

    ❤️  -> copy into the "❤️ Liked" topic       (stays in the model topic too)
    🌑  -> dismiss: delete the message, save nowhere
    ☃️  -> copy into the "☃️ Different city" topic (stays in the model topic too)
    👎  -> dismiss: delete the message, save nowhere

Folders (Telegram forum Topics):
    iPhone 16 Pro | iPhone 17 | iPhone 17 Pro | ❤️ Liked | ☃️ Different city

ONE-TIME SETUP
    1. In Telegram create a group. Open its settings and turn ON "Topics".
    2. Add @observingeyebot to the group and promote it to Admin with:
         - Manage Topics
         - Delete Messages
         - (Send Messages)
    3. Send any message in the group (e.g. "hi" or "/setup").
    4. Run:   venv\\Scripts\\python olx_bot.py setup
       -> finds the group, creates the 5 topics, saves ids to bot_state.json
    5. Run the bot: venv\\Scripts\\python olx_bot.py
       Leave it running. It scrapes every few minutes and reacts to buttons.

Token is read from $TELEGRAM_BOT_TOKEN, or from secrets.json {"bot_token": "..."}.
Runtime state (group id, topic ids, seen listings) lives in bot_state.json.

AI WORKER (optional)
    If $ANTHROPIC_API_KEY is set, a background daemon thread analyses each new
    listing via Claude and edits the already-posted Telegram message with a
    verdict block. If the key is not set, the bot works exactly as before.
    See CLAUDE.md -> "AI Worker" for the full architecture description.
"""

import json
import os
import queue
import sys
import threading
import time

import requests
from html import escape

# Make emoji-safe console output on Windows (cp1251 console would crash on 📱).
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# Reuse the scraping/filtering logic from the standalone monitor.
from olx_iphone_monitor import (
    ANTHROPIC_API_KEY,
    build_search_url,
    fetch_page,
    fetch_listing_details,
    parse_listings,
    passes_filters,
    matches_model,
    parse_price,
    ask_claude_verdict,
    format_verdict_block,
    MIN_PRICE_UAH,
    MAX_PRICE_UAH,
    MODEL_16_PRO,
    MODEL_17,
    MODEL_17_PRO,
)

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "bot_state.json")

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

# Newer models cost more, so each search gets its own max price. Adjust freely.
# `model` is mandatory: OLX's fuzzy search returns Samsung/Pixel/other iPhones for
# every one of these queries, and it returns the same ad for several of them. Without
# a positive model check, ads land in the wrong topic and `seen` starves later
# searches (measured: iPhone 17 Pro lost 8 of 21 matches every pass).
SEARCHES = [
    {"key": "iphone_16_pro", "name": "iPhone 16 Pro", "query": "iphone 16 pro",
     "max_price": 30000, "model": MODEL_16_PRO},
    {"key": "iphone_17",     "name": "iPhone 17",     "query": "iphone 17",
     "max_price": 42000, "model": MODEL_17},
    {"key": "iphone_17_pro", "name": "iPhone 17 Pro", "query": "iphone 17 pro",
     "max_price": 46000, "model": MODEL_17_PRO},
]

# Display names of every topic ("folder"), including the two special ones.
TOPIC_NAMES = {
    "iphone_16_pro":  "iPhone 16 Pro",
    "iphone_17":      "iPhone 17",
    "iphone_17_pro":  "iPhone 17 Pro",
    "liked":          "❤️ Liked",
    "different_city": "☃️ Different city",
}
TOPIC_ORDER = ["iphone_16_pro", "iphone_17", "iphone_17_pro", "liked", "different_city"]

SCRAPE_INTERVAL = 300   # seconds between scrape passes
FIRST_RUN_LIMIT = 5     # per model: how many to post on the very first pass (avoid flooding)
POLL_TIMEOUT = 20       # getUpdates long-poll seconds

# AI rate limiting
MAX_AI_PER_PASS = 10    # max listings to analyse per scrape pass (cheapest first)
AI_INTER_DELAY = 3      # seconds to sleep between AI analyses in the worker

# ---------------------------------------------------------------------------
# GLOBAL AI QUEUE  (producer: scrape_and_post; consumer: _ai_worker)
# ---------------------------------------------------------------------------

# Each item: (chat_id: int, message_id: int, listing: dict)
# The worker never touches `state`, so no lock is needed - everything it has to
# know travels in the queue item.
_ai_queue: queue.Queue = queue.Queue()

# ---------------------------------------------------------------------------
# TELEGRAM API
# ---------------------------------------------------------------------------


def load_token() -> str:
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if tok:
        return tok
    path = os.path.join(HERE, "secrets.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            tok = json.load(f).get("bot_token", "").strip()
        if tok:
            return tok
    sys.exit('No bot token. Set $TELEGRAM_BOT_TOKEN or create secrets.json {"bot_token": "..."}.')


TOKEN = load_token()
API = f"https://api.telegram.org/bot{TOKEN}/"


class TgError(Exception):
    pass


def tg(method: str, _http_timeout: int = 40, **params):
    """Call a Telegram Bot API method. `params` is sent as JSON (nested ok)."""
    params = {k: v for k, v in params.items() if v is not None}
    resp = requests.post(API + method, json=params, timeout=_http_timeout)
    data = resp.json()
    if not data.get("ok"):
        raise TgError(f"{method}: {data.get('description')}")
    return data["result"]


# ---------------------------------------------------------------------------
# STATE
# ---------------------------------------------------------------------------


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    else:
        s = {}
    s.setdefault("group_chat_id", None)
    s.setdefault("topics", {})              # key -> message_thread_id
    s.setdefault("update_offset", 0)
    s.setdefault("seen", [])                # listing ids already processed
    s.setdefault("listings", {})            # id -> {title, price_text, link, model_name}
    s.setdefault("initialized_models", [])  # keys that finished their baseline pass
    s.setdefault("last_scrape", 0)
    s.setdefault("forwarded_reactions", {})  # "chat:msg" -> topic key (dedupe)
    return s


def save_state(s: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------------------
# MESSAGE FORMATTING
# ---------------------------------------------------------------------------


def format_listing(l: dict, prefix: str = "") -> str:
    # Seller-controlled text goes into a parse_mode="HTML" message: a single "<"
    # or "&" in a title makes Telegram reject the whole send with 400, and the
    # listing disappears silently.
    return (
        f"{prefix}📱 <b>{escape(l['title'])}</b>\n"
        f"💰 {escape(l['price_text'])}\n"
        f"🏷 {escape(l.get('model_name', ''))}\n"
        f"🔗 {escape(l['link'])}"
    )


def listing_buttons(listing_id: str) -> dict:
    return {
        "inline_keyboard": [[
            {"text": "❤️", "callback_data": f"like:{listing_id}"},
            {"text": "🌑", "callback_data": f"moon:{listing_id}"},
            {"text": "☃️", "callback_data": f"snow:{listing_id}"},
            {"text": "👎", "callback_data": f"dis:{listing_id}"},
        ]]
    }


def control_buttons() -> dict:
    return {"inline_keyboard": [[{"text": "🔍 Search now", "callback_data": "scan"}]]}


def send_control_panel(state: dict) -> None:
    """Post the control panel (with the 'Search now' button) into the group's
    General topic, and pin it so it's always reachable."""
    msg = tg("sendMessage", chat_id=state["group_chat_id"],
             text="🔍 <b>OLX monitor</b>\nTap to search all models now.",
             parse_mode="HTML", reply_markup=control_buttons())
    try:
        tg("pinChatMessage", chat_id=state["group_chat_id"],
           message_id=msg["message_id"], disable_notification=True)
    except TgError:
        pass


# ---------------------------------------------------------------------------
# SETUP (create the forum topics)
# ---------------------------------------------------------------------------


def _chat_from_update(upd: dict):
    for key in ("message", "channel_post", "my_chat_member"):
        if key in upd:
            return upd[key]["chat"]
    return None


def cmd_setup(state: dict) -> None:
    print("Setup: I need to see your group.")
    print("  1) Enable Topics in the group settings.")
    print("  2) Add @observingeyebot as admin (Manage Topics + Delete Messages).")
    print("  3) Send any message in the group now (e.g. 'hi').")
    print("Waiting up to 3 minutes...")

    group_id = state.get("group_chat_id")
    group_title = ""
    deadline = time.time() + 180
    while group_id is None and time.time() < deadline:
        updates = tg("getUpdates", _http_timeout=45, offset=state["update_offset"],
                     timeout=30, allowed_updates=["message", "my_chat_member", "channel_post"])
        for upd in updates:
            state["update_offset"] = upd["update_id"] + 1
            chat = _chat_from_update(upd)
            if chat and chat.get("type") in ("group", "supergroup"):
                group_id = chat["id"]
                group_title = chat.get("title", "")
                break
        save_state(state)

    if group_id is None:
        sys.exit("Timed out. Make sure Topics are ON and you sent a message in the group.")

    print(f"Found group: {group_title} ({group_id})")
    state["group_chat_id"] = group_id

    for key in TOPIC_ORDER:
        if key in state["topics"]:
            print(f"  topic already exists: {TOPIC_NAMES[key]}")
            continue
        try:
            res = tg("createForumTopic", chat_id=group_id, name=TOPIC_NAMES[key])
        except TgError as e:
            sys.exit(
                f"Could not create topic '{TOPIC_NAMES[key]}': {e}\n"
                "-> Enable 'Topics' in the group and give the bot 'Manage Topics' admin rights."
            )
        state["topics"][key] = res["message_thread_id"]
        print(f"  created topic: {TOPIC_NAMES[key]} (thread {res['message_thread_id']})")
        save_state(state)
        time.sleep(0.5)

    try:
        tg("sendMessage", chat_id=group_id, message_thread_id=state["topics"]["iphone_16_pro"],
           text="✅ OLX monitor connected. New listings will appear in each model's topic.\n"
                "Use the buttons: ❤️ Like · 🌑 Skip · ☃️ Other city · 👎 Dislike.")
    except TgError as e:
        print(f"  (welcome message skipped: {e})")
    try:
        send_control_panel(state)
    except TgError as e:
        print(f"  (control panel skipped: {e})")
    save_state(state)
    print("Setup complete. Start the bot with:  python olx_bot.py")


# ---------------------------------------------------------------------------
# AI WORKER  (background daemon thread)
# ---------------------------------------------------------------------------


def _ai_worker() -> None:
    """
    Background daemon that consumes (_ai_queue) tasks and appends AI verdicts
    to already-posted Telegram messages via editMessageText.

    Architecture:
    - Runs in a daemon thread started once at run() startup.
    - Receives tasks: (chat_id, message_id, listing).
    - Fetches listing details (description + photos) from OLX.
    - Calls Claude API for analysis.
    - Edits the Telegram message to append the verdict block.
    - Preserves the listing buttons by passing reply_markup to editMessageText.
    - Sleeps AI_INTER_DELAY seconds between tasks to respect OLX rate limits.
    - The whole body is wrapped in try/except so an exception never kills the thread.
    """
    print("[ai-worker] started")
    while True:
        try:
            chat_id, message_id, listing = _ai_queue.get(block=True, timeout=60)
        except queue.Empty:
            continue

        try:
            listing_id = listing.get("id", "")
            link = listing.get("link", "")
            print(f"[ai-worker] analysing {listing_id} …")

            # 1. Fetch listing page
            details = fetch_listing_details(link)
            description = details.get("description", "")
            image_urls = details.get("image_urls", [])

            # 2. Call Claude
            verdict = ask_claude_verdict(listing, description, image_urls)
            if verdict is None:
                print(f"[ai-worker] no verdict for {listing_id}")
                _ai_queue.task_done()
                time.sleep(AI_INTER_DELAY)
                continue

            # 3. Build new message text (base listing + verdict block)
            new_text = format_listing(listing) + format_verdict_block(verdict)

            # 4. Edit the Telegram message; keep buttons alive
            try:
                tg(
                    "editMessageText",
                    chat_id=chat_id,
                    message_id=message_id,
                    text=new_text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=listing_buttons(listing_id),
                )
                print(f"[ai-worker] edited message {message_id} for {listing_id}")
            except TgError as e:
                print(f"[ai-worker] editMessageText failed for {listing_id}: {e}")

        except Exception as e:
            # Never let the thread die on any unexpected error
            print(f"[ai-worker] unexpected error: {e}")

        _ai_queue.task_done()
        time.sleep(AI_INTER_DELAY)


# ---------------------------------------------------------------------------
# SCRAPING -> POSTING
# ---------------------------------------------------------------------------


def scrape_and_post(state: dict) -> None:
    seen = set(state["seen"])
    ai_candidates = []  # (listing, price) to maybe enqueue for AI

    for search in SEARCHES:
        try:
            url = build_search_url(search["query"], MIN_PRICE_UAH,
                                   search.get("max_price", MAX_PRICE_UAH))
            html = fetch_page(url)
            listings = parse_listings(html)
        except Exception as e:
            print(f"[scrape] {search['name']}: fetch failed: {e}")
            continue

        # OLX occasionally answers 200 with a page that has no listing cards at
        # all. That is not evidence of anything, so don't act on it: falling
        # through would mark the model "initialized" on an empty baseline, and
        # the next healthy pass would then dump the entire page at once instead
        # of FIRST_RUN_LIMIT. Next pass is 5 minutes away; just skip.
        if not listings:
            print(f"[scrape] {search['name']}: empty page, skipping this pass")
            continue

        matches = [l for l in listings
                   if l["id"] not in seen
                   and passes_filters(l, MIN_PRICE_UAH, search["model"])]

        # Post cheapest first. Listings with no parseable price go last.
        matches.sort(key=lambda l: (parse_price(l["price_text"]) is None,
                                    parse_price(l["price_text"]) or 0))

        first_run = search["key"] not in state["initialized_models"]
        to_post = matches[:FIRST_RUN_LIMIT] if first_run else matches

        posted = 0
        for l in to_post:
            l["model_name"] = search["name"]
            try:
                result = tg(
                    "sendMessage",
                    chat_id=state["group_chat_id"],
                    message_thread_id=state["topics"][search["key"]],
                    text=format_listing(l), parse_mode="HTML",
                    disable_web_page_preview=False,
                    reply_markup=listing_buttons(l["id"]),
                )
            except TgError as e:
                print(f"[post] {search['name']}: {e}")
                continue

            # Mark seen IMMEDIATELY after successful post (not at end of loop).
            # This prevents re-posting if a crash happens mid-pass.
            seen.add(l["id"])
            state["seen"] = list(seen)

            state["listings"][l["id"]] = {
                "title": l["title"], "price_text": l["price_text"],
                "link": l["link"], "model_name": search["name"],
            }
            posted += 1

            # Collect for AI analysis (enqueuing happens after the loop)
            if ANTHROPIC_API_KEY:
                price_val = parse_price(l["price_text"]) or 0
                ai_candidates.append((
                    state["group_chat_id"],
                    result["message_id"],
                    {**l},
                    price_val,
                ))

            time.sleep(1)  # don't hit Telegram rate limits

        # Mark this model's listings as seen, including the ones stop-words rejected.
        # Listings for OTHER models must NOT be marked here: `seen` is shared across
        # searches, the same ad appears in several of them, and marking it would
        # starve the search that actually owns it.
        for l in listings:
            if matches_model(l, search["model"]):
                seen.add(l["id"])

        if first_run:
            state["initialized_models"].append(search["key"])
        print(f"[scrape] {search['name']}: {len(listings)} on page, posted {posted}")

    state["seen"] = list(seen)

    # Enqueue AI tasks — cheapest MAX_AI_PER_PASS listings only
    if ANTHROPIC_API_KEY and ai_candidates:
        ai_candidates.sort(key=lambda x: x[3])  # sort by price ascending
        for chat_id, message_id, listing, _ in ai_candidates[:MAX_AI_PER_PASS]:
            _ai_queue.put((chat_id, message_id, listing))
        skipped = max(0, len(ai_candidates) - MAX_AI_PER_PASS)
        if skipped:
            print(f"[ai] {skipped} listing(s) skipped (MAX_AI_PER_PASS={MAX_AI_PER_PASS})")


# ---------------------------------------------------------------------------
# BUTTON HANDLING
# ---------------------------------------------------------------------------


def handle_callback(state: dict, cq: dict) -> None:
    data = cq.get("data", "")
    action, _, lid = data.partition(":")
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")

    def ack(text=""):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        except TgError:
            pass

    # Control panel: run a scrape of every model right now.
    if action == "scan":
        ack("🔍 Searching all models...")
        try:
            scrape_and_post(state)
            save_state(state)
        except Exception as e:
            print(f"[scan] {e}")
        return

    # Dismiss actions: delete the message, keep nothing.
    if action in ("moon", "dis"):
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TgError:
            pass
        state["listings"].pop(lid, None)
        ack("🗑 Dismissed")
        return

    listing = state["listings"].get(lid)
    if listing is None:
        ack("Expired — will refresh on next scan")
        return

    if action == "like":
        topic_key, marker, note = "liked", "❤️ <b>Liked</b>\n\n", "❤️ Saved to Liked"
    elif action == "snow":
        topic_key, marker, note = "different_city", "☃️ <b>Different city</b>\n\n", "☃️ Saved to Different city"
    else:
        ack()
        return

    # Copy into the target topic.
    try:
        tg("sendMessage",
           chat_id=state["group_chat_id"],
           message_thread_id=state["topics"][topic_key],
           text=format_listing(listing), parse_mode="HTML",
           disable_web_page_preview=False)
    except TgError as e:
        print(f"[callback] copy failed: {e}")
        ack("Error saving")
        return

    # Mark the original (and drop its buttons so it can't be filed twice).
    try:
        tg("editMessageText", chat_id=chat_id, message_id=message_id,
           text=marker + format_listing(listing), parse_mode="HTML",
           disable_web_page_preview=False)
    except TgError:
        pass
    ack(note)


# Emoji reactions (e.g. from the old private chat) mapped to folders.
# Snowman/moon reactions need Telegram Premium, so hearts are the common case.
LIKE_EMOJI = {"❤", "❤️", "🧡", "💛", "💚", "💙", "💜", "🖤", "🤍", "🤎",
              "💖", "💗", "💓", "💕", "❣", "❣️", "😍", "🥰"}
CITY_EMOJI = {"☃", "☃️", "⛄", "⛄️"}


def _reaction_emojis(reactions) -> set:
    out = set()
    for r in reactions or []:
        if r.get("type") == "emoji":
            out.add(r.get("emoji", ""))
    return out


def handle_reaction(state: dict, mr: dict) -> None:
    """A user added/changed a reaction. ❤️ -> forward the message into the
    Liked topic; ☃️ -> Different city. Forwarding preserves the listing text
    (title/price/link), so no mapping to the original listing is needed."""
    chat_id = mr.get("chat", {}).get("id")
    message_id = mr.get("message_id")
    emojis = _reaction_emojis(mr.get("new_reaction"))
    if not emojis or chat_id is None or message_id is None:
        return  # reaction removed, or nothing to do

    if emojis & LIKE_EMOJI:
        topic_key = "liked"
    elif emojis & CITY_EMOJI:
        topic_key = "different_city"
    else:
        return  # dislike / moon / anything else -> not saved

    dedupe_key = f"{chat_id}:{message_id}"
    if state["forwarded_reactions"].get(dedupe_key) == topic_key:
        return  # already filed this one

    try:
        tg("forwardMessage",
           chat_id=state["group_chat_id"],
           message_thread_id=state["topics"][topic_key],
           from_chat_id=chat_id, message_id=message_id)
    except TgError as e:
        print(f"[reaction] forward {dedupe_key} failed: {e}")
        return
    state["forwarded_reactions"][dedupe_key] = topic_key
    print(f"[reaction] filed {dedupe_key} -> {topic_key}")


def handle_message(state: dict, msg: dict) -> None:
    text = (msg.get("text") or "").strip().lower()
    if text.startswith("/search") or text.startswith("/scan"):
        tg("sendMessage", chat_id=msg["chat"]["id"],
           message_thread_id=msg.get("message_thread_id"),
           text="🔍 Searching all models...")
        try:
            scrape_and_post(state)
            save_state(state)
        except Exception as e:
            print(f"[search] {e}")


def handle_update(state: dict, upd: dict) -> None:
    state["update_offset"] = upd["update_id"] + 1
    if "callback_query" in upd:
        try:
            handle_callback(state, upd["callback_query"])
        except Exception as e:
            print(f"[callback] error: {e}")
    elif "message" in upd:
        try:
            handle_message(state, upd["message"])
        except Exception as e:
            print(f"[message] error: {e}")
    elif "message_reaction" in upd:
        try:
            handle_reaction(state, upd["message_reaction"])
        except Exception as e:
            print(f"[reaction] error: {e}")


# ---------------------------------------------------------------------------
# MAIN LOOP
# ---------------------------------------------------------------------------


def run(state: dict) -> None:
    if not state["group_chat_id"] or len(state["topics"]) < len(TOPIC_ORDER):
        sys.exit("Not set up yet. Run:  python olx_bot.py setup")

    # Start AI worker if API key is available
    if ANTHROPIC_API_KEY:
        worker = threading.Thread(target=_ai_worker, daemon=True, name="ai-worker")
        worker.start()
        print(f"[ai] worker started (model={__import__('olx_iphone_monitor').ANTHROPIC_MODEL})")
    else:
        print("[ai] ANTHROPIC_API_KEY not set — AI analysis disabled")

    print("Bot running. Press Ctrl+C to stop.")
    while True:
        # ── Poll Telegram for updates ────────────────────────────────────────
        try:
            updates = tg("getUpdates", _http_timeout=POLL_TIMEOUT + 15,
                         offset=state["update_offset"], timeout=POLL_TIMEOUT,
                         allowed_updates=["callback_query", "message", "message_reaction"])
        except Exception as e:
            print(f"[poll] {e}")
            time.sleep(5)
            updates = []

        for upd in updates:
            handle_update(state, upd)

        # ── Periodic scrape ──────────────────────────────────────────────────
        if time.time() - state.get("last_scrape", 0) >= SCRAPE_INTERVAL:
            try:
                scrape_and_post(state)
            except Exception as e:
                print(f"[scrape] unhandled error: {e}")
            state["last_scrape"] = time.time()

        save_state(state)


def main() -> None:
    state = load_state()
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "setup":
        cmd_setup(state)
    elif mode == "run":
        run(state)
    elif mode == "scrape":          # one-shot scrape, for testing
        if not state["group_chat_id"]:
            sys.exit("Not set up yet. Run:  python olx_bot.py setup")
        scrape_and_post(state)
        save_state(state)
    elif mode == "panel":           # (re)post the 'Search now' control button
        if not state["group_chat_id"]:
            sys.exit("Not set up yet. Run:  python olx_bot.py setup")
        send_control_panel(state)
        print("Control panel posted.")
    else:
        sys.exit("usage: olx_bot.py [setup|run|scrape|panel]")


if __name__ == "__main__":
    main()
