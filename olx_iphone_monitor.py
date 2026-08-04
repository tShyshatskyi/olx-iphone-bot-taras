#!/usr/bin/env python3
"""
OLX iPhone 16 Pro monitor.

Що робить:
- Раз за запуск завантажує сторінку пошуку OLX за заданим запитом.
- Парсить список оголошень (назва, ціна, посилання, id).
- Фільтрує за ключовими словами (neverlock, стан) і виключає "биті"/"на запчастини".
- Порівнює з базою вже баченого (seen.json) і надсилає в Telegram лише НОВІ оголошення.

Запускати періодично через cron / systemd timer (див. README.md).

ВАЖЛИВО: OLX періодично міняє HTML-розмітку сайту. Якщо скрипт перестав
знаходити оголошення - відкрий сторінку пошуку в браузері, натисни
"Переглянути код елемента" на картці оголошення і онови CSS-селектори
в функції parse_listings().
"""

import base64
import json
import os
import re
import sys
import time
import urllib.parse
from html import escape

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# НАЛАШТУВАННЯ
# ---------------------------------------------------------------------------

SEARCH_QUERY = "iphone 16 pro"
MIN_PRICE_UAH = 18000  # відсіює аксесуари (чохли, скло) - вони коштують значно дешевше
MAX_PRICE_UAH = 30000

# Слова, які МАЮТЬ бути в назві/описі (хоча б одне з кожної групи не обов'язково,
# але neverlock бажано перевіряти вручну - продавці не завжди пишуть чесно)
REQUIRED_KEYWORDS = ["neverlock", "неверлок", "невірлок"]

# Слова-стоп: якщо є в назві/описі - оголошення пропускаємо
EXCLUDE_KEYWORDS = [
    "запчастин", "розбит", "трещин", "тріщин", "битий", "не працює",
    "на восстановление", "на відновлення", "на деталі", "на детали",
    "донор", "дефект", "лок",  # "лок" ловить "icloud lock" тощо
    "заблокован", "заблокований",
]
# "неверлок" сам містить підрядок "лок" - прибираємо його зі стоп-слів окремо нижче
# Pro Max тут свідомо НЕ фільтруємо підрядком: "pro max" вбивав живі оголошення, де
# продавець перелічує моделі на обмін ("iPhone 16 Pro 128Gb ... Обмін 15 16Pro max 17").
# Інша модель відсікається позитивною перевіркою MODEL_* нижче.

# Аксесуари, а не сам телефон - здебільшого це чохли та захисне скло.
# Ловляться за підрядком (напр. "чохл" ловить "чохол"/"чохли").
ACCESSORY_KEYWORDS = [
    "чехол", "чохол", "чехл", "чохл", "кейс", "case",
    "скло", "стекло", "плівк", "пленк", "захисне скло",
    "бампер", "накладк", "книжк", "flip",
    "зарядк", "зарядн", "кабель", "адаптер", "перехідник", "перехідник",
    "навушник", "наушник", "airpods", "power bank", "повербанк",
]

STOP_KEYWORDS = [w for w in EXCLUDE_KEYWORDS if w != "лок"]
STOP_KEYWORDS.append("icloud lock")
STOP_KEYWORDS.append("заблокован")
STOP_KEYWORDS.extend(ACCESSORY_KEYWORDS)

# Позитивна перевірка моделі. Пошук OLX нечіткий: за запитом "iphone 16 pro" він
# повертає і Samsung Galaxy S24, і Pixel 9 Pro, і iPhone 14 Pro. Стоп-слів для цього
# замало - треба вимагати саму модель у назві. Негативний lookahead відсікає Pro Max,
# не чіпаючи оголошення, де Pro Max згадано лише в списку на обмін.
MODEL_16_PRO = r"16\s*pro(?!\s*max)|16\s*про(?!\s*макс)"
MODEL_17 = r"(?:iphone|айфон)\s*17(?!\s*(?:e|air|pro|про))"  # 17e і 17 Air - окремі моделі
MODEL_17_PRO = r"17\s*pro(?!\s*max)|17\s*про(?!\s*макс)"

# Приблизний URL пошуку OLX для телефонів. Регіон/категорію можна змінити.
# base_url формується нижче програмно з SEARCH_QUERY і MAX_PRICE_UAH.
BASE_SEARCH_URL = "https://www.olx.ua/uk/list/q-{query}/"

SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
}

# ---------------------------------------------------------------------------
# AI-АНАЛІЗ (Claude)
# ---------------------------------------------------------------------------

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL = "claude-sonnet-4-5"
ANTHROPIC_ENDPOINT = "https://api.anthropic.com/v1/messages"

# Регулярні вирази для пошуку % батареї в тексті (щоб не витрачати API на фото).
# Порядок важливий: перевіряємо конкретніші шаблони першими.
_BATTERY_PATTERNS = [
    r"battery\s*health\s*[:\-]?\s*(\d{2,3})\s*%",   # battery health 95%
    r"стан\s*батаре[їі]\s*[:\-]?\s*(\d{2,3})\s*%",  # стан батареї 94%
    r"ємність\s*батаре[їі]\s*[:\-]?\s*(\d{2,3})\s*%",
    r"ємність\s*[:\-]?\s*(\d{2,3})\s*%",
    r"акб\s*[:\-]?\s*(\d{2,3})\s*%?",               # акб 92 / акб 92%
    r"акб\s+(\d{2,3})",
    r"\b(\d{2,3})\s*%\s*(?:батаре[їі]|акб|battery)",
    r"(?:батарея|батареї|акб|battery)[^\d]{0,20}(\d{2,3})\s*%",
    r"\b(\d{2,3})\s*%",                              # запасний варіант: просто 92%
]


def extract_battery_from_text(text: str):
    """
    Шукає відсоток батареї в тексті регулярками.
    Повертає int (наприклад 94) або None якщо не знайдено.
    Відсіює значення поза діапазоном 50-100 (щоб не плутати з ціною / іншими числами).
    """
    text_lower = text.lower()
    for pattern in _BATTERY_PATTERNS:
        m = re.search(pattern, text_lower)
        if m:
            val = int(m.group(1))
            if 50 <= val <= 100:
                return val
    return None


def fetch_listing_details(link: str) -> dict:
    """
    Відкриває сторінку оголошення і повертає:
      {"description": str, "image_urls": [...]}   (до 3 фото)
    У разі будь-якої помилки повертає порожні значення — не падає.
    """
    empty = {"description": "", "image_urls": []}
    try:
        resp = requests.get(link, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # --- опис ---
        desc_tag = (
            soup.select_one('[data-cy="ad_description"]')
            or soup.select_one(".css-g5mtbi-Text")
            or soup.find("div", class_=re.compile(r"description", re.I))
        )
        description = desc_tag.get_text(separator=" ", strip=True) if desc_tag else ""

        # --- фото (до 3 штук) ---
        image_urls = []
        # Новий OLX кладе фото в <img data-testid="ad-photo">
        for img in soup.select('[data-testid="ad-photo"] img, .swiper-slide img'):
            src = img.get("src") or img.get("data-src") or ""
            if src and src.startswith("http") and src not in image_urls:
                image_urls.append(src)
            if len(image_urls) >= 3:
                break

        # Fallback: всі великі <img> зі словом "photo" / "image" в src
        if not image_urls:
            for img in soup.find_all("img", src=True):
                src = img["src"]
                if re.search(r"(photo|image|img|olx)", src, re.I) and src.startswith("http"):
                    if src not in image_urls:
                        image_urls.append(src)
                if len(image_urls) >= 3:
                    break

        return {"description": description, "image_urls": image_urls}
    except Exception as e:
        print(f"[details] не вдалось завантажити {link}: {e}")
        return empty


def _download_image_as_b64(url: str) -> str | None:
    """Завантажує зображення і повертає base64-рядок або None."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        return base64.standard_b64encode(r.content).decode()
    except Exception as e:
        print(f"[img] не вдалось завантажити фото: {e}")
        return None


def ask_claude_verdict(listing: dict, description: str, image_urls: list) -> dict | None:
    """
    Надсилає оголошення в Anthropic API і повертає dict з вердиктом:
      {
        "condition": "ідеальний" | "незначні сліди" | "є пошкодження",
        "battery_health_percent": int | null,
        "battery_source": "опис" | "фото" | "не вказано",
        "verdict": "ДОБРЕ" | "СУМНІВНО" | "ПОГАНО",
        "reasoning": "1-2 речення"
      }

    ЕКОНОМІЯ: якщо % батареї знайдено в описі регуляркою - фото не надсилаємо.
    ЖОРСТКЕ ПРАВИЛО (застосовується в Python після відповіді): battery < 90 -> verdict = ПОГАНО.
    Повертає None якщо щось пішло не так.
    """
    if not ANTHROPIC_API_KEY:
        return None

    title = listing.get("title", "")
    price = listing.get("price_text", "")
    link = listing.get("link", "")

    # --- перевірка: чи є % батареї вже в тексті? ---
    battery_from_text = extract_battery_from_text(description)
    send_photos = (battery_from_text is None) and bool(image_urls)

    # --- будуємо вміст повідомлення ---
    text_content = (
        f"Оголошення на OLX:\n"
        f"Назва: {title}\n"
        f"Ціна: {price}\n"
        f"Посилання: {link}\n\n"
        f"Опис продавця:\n{description or '(не вказано)'}\n\n"
        "Проаналізуй оголошення. Зверни увагу на:\n"
        "1. Стан телефону (подряпини, сліди вживання, пошкодження)\n"
        "2. Стан батареї (відсоток здоров'я, якщо є)\n"
        "3. Загальна надійність оголошення (чи продавець чесний?)\n\n"
        "Поверни ТІЛЬКИ валідний JSON без жодного іншого тексту:\n"
        "{\n"
        '  "condition": "ідеальний" або "незначні сліди" або "є пошкодження",\n'
        '  "battery_health_percent": число або null,\n'
        '  "battery_source": "опис" або "фото" або "не вказано",\n'
        '  "verdict": "ДОБРЕ" або "СУМНІВНО" або "ПОГАНО",\n'
        '  "reasoning": "1-2 речення українською"\n'
        "}"
    )

    content_blocks = [{"type": "text", "text": text_content}]

    if send_photos:
        for url in image_urls[:3]:
            b64 = _download_image_as_b64(url)
            if b64:
                # Визначаємо media_type за розширенням URL
                ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
                media_type = {
                    "jpg": "image/jpeg", "jpeg": "image/jpeg",
                    "png": "image/png", "gif": "image/gif", "webp": "image/webp",
                }.get(ext, "image/jpeg")
                content_blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })

    payload = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": 512,
        "messages": [{"role": "user", "content": content_blocks}],
    }
    headers = {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    try:
        resp = requests.post(ANTHROPIC_ENDPOINT, json=payload, headers=headers, timeout=60)
        resp.raise_for_status()
        raw = resp.json()["content"][0]["text"].strip()
    except Exception as e:
        print(f"[claude] API помилка: {e}")
        return None

    # Очищаємо markdown-обгортку якщо є
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[claude] не вдалося розпарсити JSON: {e}\nВідповідь: {raw[:200]}")
        return None

    # Якщо ми знайшли % батареї регуляркою і він не потрапив у відповідь - підставляємо
    if battery_from_text is not None and result.get("battery_health_percent") is None:
        result["battery_health_percent"] = battery_from_text
        result["battery_source"] = "опис"

    # ЖОРСТКЕ ПРАВИЛО: battery < 90 -> завжди ПОГАНО
    bh = result.get("battery_health_percent")
    if isinstance(bh, (int, float)) and bh < 90:
        result["verdict"] = "ПОГАНО"

    return result


def format_verdict_block(verdict: dict) -> str:
    """
    Форматує блок вердикту для дописування до повідомлення Telegram.
    """
    v = verdict.get("verdict", "?")
    emoji = {"ДОБРЕ": "✅", "СУМНІВНО": "⚠️", "ПОГАНО": "❌"}.get(v, "🤖")

    bh = verdict.get("battery_health_percent")
    bs = verdict.get("battery_source", "не вказано")
    source_label = {"опис": "з опису", "фото": "з фото", "не вказано": "не вказано"}.get(bs, bs)

    if bh is not None:
        battery_line = f"🔋 Батарея: {bh}% ({source_label})"
    else:
        battery_line = "🔋 Батарея: не вказано - уточнити в продавця"

    # Текст від моделі йде в повідомлення з parse_mode="HTML" - екрануємо,
    # інакше один "<" у відповіді валить увесь editMessageText з 400.
    condition = escape(str(verdict.get("condition", "невідомо")))
    reasoning = escape(str(verdict.get("reasoning", "")))

    return (
        f"\n\n🤖 Вердикт: {emoji} {escape(str(v))}\n"
        f"{battery_line}\n"
        f"📦 Стан: {condition}\n"
        f"💬 {reasoning}"
    )


# ---------------------------------------------------------------------------
# ФУНКЦІЇ
# ---------------------------------------------------------------------------


def build_search_url(query: str = SEARCH_QUERY,
                     min_price: int = MIN_PRICE_UAH,
                     max_price: int = MAX_PRICE_UAH) -> str:
    query_slug = urllib.parse.quote(query.replace(" ", "-"))
    url = BASE_SEARCH_URL.format(query=query_slug)
    params = {
        "search[filter_float_price:from]": str(min_price),
        "search[filter_float_price:to]": str(max_price),
        # Без цього OLX сортує за релевантністю, і сторінка 1 - це НЕ найновіші
        # оголошення. Для монітора нового це головне: без сортування за датою
        # ~34 з 47 найсвіжіших оголошень на сторінку 1 просто не потрапляють.
        "search[order]": "created_at:desc",
        "currency": "UAH",
    }
    return url + "?" + urllib.parse.urlencode(params)


def fetch_page(url: str) -> str:
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    return resp.text


def parse_listings(html: str):
    """Повертає список dict: {id, title, price, link}.

    Селектори орієнтовні і можуть потребувати оновлення - структура сторінки
    OLX змінюється. Перевір актуальні класи через інструменти розробника
    в браузері (F12 -> Elements) на картці оголошення.
    """
    soup = BeautifulSoup(html, "html.parser")
    listings = []

    # Картки оголошень зазвичай мають data-cy="l-card" або тег <a> з href на /d/uk/obyavlenie/
    cards = soup.select('[data-cy="l-card"]') or soup.find_all(
        "a", href=re.compile(r"/d/uk/obyavlenie/")
    )

    for card in cards:
        link_tag = card if card.name == "a" else card.find("a", href=True)
        if not link_tag or not link_tag.get("href"):
            continue
        link = link_tag["href"]
        if link.startswith("/"):
            link = "https://www.olx.ua" + link

        # id оголошення - зазвичай останні цифри в URL перед .html
        m = re.search(r"-ID([a-zA-Z0-9]+)\.html", link)
        listing_id = m.group(1) if m else link

        title_tag = card.find(["h4", "h6", "h3"]) or card.select_one('[data-cy="ad-card-title"]')
        title = title_tag.get_text(strip=True) if title_tag else ""

        price_tag = card.select_one('[data-testid="ad-price"]') or card.find(
            string=re.compile(r"\d+\s*грн")
        )
        price_text = price_tag.get_text(strip=True) if hasattr(price_tag, "get_text") else (price_tag or "")

        listings.append(
            {
                "id": listing_id,
                "title": title,
                "price_text": price_text,
                "link": link,
            }
        )

    # OLX показує промо-оголошення двічі на одній сторінці (заміряно: 4 дублі з 52).
    # Дедуплікуємо тут, бо інакше кожен дубль стає окремим повідомленням у Telegram.
    return list({l["id"]: l for l in listings}.values())


def parse_price(price_text: str):
    """Витягує число з тексту ціни ('18 000 грн' -> 18000). None якщо не вдалось."""
    digits = re.sub(r"[^\d]", "", price_text)
    return int(digits) if digits else None


def matches_model(listing: dict, model: str) -> bool:
    """Чи це справді потрібна модель, а не інший телефон з нечіткої видачі OLX."""
    return bool(re.search(model, listing["title"].lower()))


def passes_filters(listing: dict, min_price: int = MIN_PRICE_UAH, model: str | None = None) -> bool:
    """`model` - регулярка потрібної моделі (MODEL_16_PRO тощо). Якщо задана,
    назва оголошення МУСИТЬ їй відповідати: пошук OLX нечіткий і підмішує чужі
    телефони, а стоп-слова вміють лише викидати, а не підтверджувати модель."""
    text = (listing["title"] + " " + listing["price_text"]).lower()

    if model and not matches_model(listing, model):
        return False

    for stop_word in STOP_KEYWORDS:
        if stop_word in text:
            return False

    # Страховка на випадок, якщо OLX проігнорує фільтр ціни в URL:
    # ціна нижче min_price - майже напевно аксесуар, а не сам телефон.
    price = parse_price(listing["price_text"])
    if price is not None and price < min_price:
        return False

    # Якщо продавець явно написав про блокування/лок стан - відсіюємо.
    # Neverlock не завжди згадується в назві, тому це не жорсткий фільтр,
    # а лише "бонус" - радимо все одно уточнювати в переписці з продавцем.
    return True


def load_seen() -> set:
    if not os.path.exists(SEEN_FILE):
        return set()
    with open(SEEN_FILE, "r", encoding="utf-8") as f:
        try:
            return set(json.load(f))
        except json.JSONDecodeError:
            return set()


def save_seen(seen: set) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen), f, ensure_ascii=False)


def send_telegram(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[!] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID не задані - друкую в консоль:")
        print(message)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        r = requests.post(url, data=payload, timeout=10)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"[!] Помилка надсилання в Telegram: {e}")


def main():
    url = build_search_url()
    print(f"[i] Запит: {url}")

    try:
        html = fetch_page(url)
    except requests.RequestException as e:
        print(f"[!] Не вдалося завантажити сторінку: {e}")
        sys.exit(1)

    listings = parse_listings(html)
    print(f"[i] Знайдено {len(listings)} оголошень на сторінці")

    seen = load_seen()
    new_listings = [l for l in listings if l["id"] not in seen]
    matching = [l for l in new_listings if passes_filters(l, model=MODEL_16_PRO)]

    for listing in matching:
        message = (
            f"📱 <b>{escape(listing['title'])}</b>\n"
            f"💰 {escape(listing['price_text'])}\n"
            f"🔗 {escape(listing['link'])}"
        )
        send_telegram(message)
        time.sleep(1)  # не спамити Telegram API

    # Позначаємо ВСІ побачені оголошення (навіть відфільтровані), щоб не парсити їх повторно
    for listing in listings:
        seen.add(listing["id"])
    save_seen(seen)

    print(f"[i] Надіслано сповіщень: {len(matching)}")


if __name__ == "__main__":
    main()