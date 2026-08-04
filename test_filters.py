#!/usr/bin/env python3
"""
Перевірка фільтрів і парсера. Токен не потрібен.

    python test_filters.py          # офлайн, миттєво
    python test_filters.py --live   # + один реальний запит на OLX

Всі назви нижче - справжні заголовки з видачі OLX.
"""
import sys

from olx_iphone_monitor import (
    MODEL_16_PRO, MODEL_17, MODEL_17_PRO,
    build_search_url, matches_model, parse_listings, parse_price, passes_filters,
    format_verdict_block,
)


def ad(title, price="29 000 грн."):
    return {"id": "x", "title": title, "price_text": price, "link": "https://olx.ua/x-IDx.html"}


def test_model_match():
    # Своя модель проходить
    assert matches_model(ad("iPhone 16 Pro 128 Gb Black Titanium"), MODEL_16_PRO)
    assert matches_model(ad("Iphone 16 pro 256gb gold"), MODEL_16_PRO)
    assert matches_model(ad("Apple iPhone 17 256Gb. ( Black )"), MODEL_17)
    assert matches_model(ad("iPhone 17 Pro 256gb neverlock"), MODEL_17_PRO)

    # Чужі телефони з нечіткої видачі OLX - головна причина сміття в топіках
    assert not matches_model(ad("Як НОВИЙ Samsung galaxy s24 plus 12 на 256"), MODEL_16_PRO)
    assert not matches_model(ad("Google Pixel 9 Pro 16/128GB Вживаний"), MODEL_16_PRO)
    assert not matches_model(ad("Iphone 14 pro 128gb, 100 акб, супер стан"), MODEL_16_PRO)
    assert not matches_model(ad("iPhone 16 Новий! 128ГБ Black Neverlock"), MODEL_16_PRO)

    # Pro Max - інша модель
    assert not matches_model(ad("Iphone 16 pro max 256 gb Neverlok"), MODEL_16_PRO)
    assert not matches_model(ad("Apple Iphone 16 Pro Max 256 gb айфон Про Макс"), MODEL_16_PRO)

    # Топіки 17 і 17 Pro не мають перетинатись - інакше seen краде оголошення
    assert not matches_model(ad("Apple iPhone 17 Pro 256Gb. ( Deep Blue )"), MODEL_17)
    assert not matches_model(ad("iPhone 17e 256GB Black MDM Гарантія"), MODEL_17)
    assert not matches_model(ad("Apple iPhone 17 Air 256Gb. ( Space Black )"), MODEL_17)
    assert not matches_model(ad("Iphone 17 pro max 512 blue"), MODEL_17_PRO)


def test_trade_in_list_not_rejected():
    """Продавці перелічують моделі на обмін. Стоп-слово "pro max" підрядком
    вбивало ці оголошення - тепер модель визначається позитивно."""
    t = "iPhone 16 Pro 128Gb Natural Обмін XR 11 12 13 14Plus 15 16Pro max 17"
    assert matches_model(ad(t), MODEL_16_PRO)
    assert passes_filters(ad(t), 18000, MODEL_16_PRO)


def test_stop_words():
    assert not passes_filters(ad("Iphone 16 pro 256 Black на запчастини"), 18000, MODEL_16_PRO)
    assert not passes_filters(ad("iPhone 16 Pro 256gb iCloud заблокований"), 18000, MODEL_16_PRO)
    assert not passes_filters(ad("IPHONE 16 PRO 256Gb Blue НА ДЕТАЛІ"), 18000, MODEL_16_PRO)
    assert not passes_filters(ad("Чохол на iPhone 16 Pro", "250 грн."), 18000, MODEL_16_PRO)
    # "неверлок" містить підрядок "лок" - не має відсіюватись
    assert passes_filters(ad("iPhone 16 Pro 256 Neverlock ідеал"), 18000, MODEL_16_PRO)
    assert passes_filters(ad("iPhone 16 Pro неверлок"), 18000, MODEL_16_PRO)


def test_price():
    assert parse_price("29 000 грн.") == 29000
    assert parse_price("26 000 грн.Договірна") == 26000
    assert parse_price("Безкоштовно") is None
    # Дешевше за мінімум - майже напевно аксесуар
    assert not passes_filters(ad("iPhone 16 Pro", "900 грн."), 18000, MODEL_16_PRO)


def test_search_url_sorted_by_date():
    """Без цього параметра OLX сортує за релевантністю і сторінка 1 - не найновіше."""
    assert "created_at%3Adesc" in build_search_url("iphone 16 pro", 18000, 30000)


def test_parse_listings_dedupes():
    """OLX показує промо-оголошення двічі на сторінці -> два повідомлення в Telegram."""
    card = (
        '<div data-cy="l-card">'
        '<a href="/d/uk/obyavlenie/iphone-16-pro-ID10XTeU.html">'
        '<h4>iPhone 16 Pro 128 Gb</h4>'
        '<p data-testid="ad-price">29 000 грн.</p></a></div>'
    )
    out = parse_listings(card * 3)
    assert len(out) == 1, f"дублі не прибрані: {len(out)}"
    assert out[0]["id"] == "10XTeU"
    assert out[0]["link"].startswith("https://www.olx.ua/")


def test_verdict_block_escapes_html():
    """Текст від моделі йде в parse_mode="HTML"; один "<" валив би sendMessage."""
    block = format_verdict_block({
        "verdict": "ДОБРЕ", "condition": "ідеальний",
        "battery_health_percent": 94, "battery_source": "опис",
        "reasoning": "стан <ідеальний> & чесно",
    })
    assert "<ідеальний>" not in block
    assert "&lt;ідеальний&gt; &amp; чесно" in block
    assert "94% (з опису)" in block


def fetch_cards(name, query, maxp):
    """OLX інколи віддає HTTP 200 зі сторінкою без жодної картки. Одна порожня
    відповідь ще нічого не означає, тому пробуємо двічі; якщо порожньо і вдруге -
    зберігаємо HTML, бо далі гадати немає сенсу, треба дивитись що прийшло."""
    import time
    from olx_iphone_monitor import fetch_page

    url = build_search_url(query, 18000, maxp)
    html = ""
    for attempt in (1, 2):
        html = fetch_page(url)          # 4xx/5xx тут кинули б HTTPError самі
        listings = parse_listings(html)
        if listings:
            return listings
        print(f"  {name}: спроба {attempt} — 0 карток, повторюю…")
        time.sleep(3)

    with open("empty_page.html", "w", encoding="utf-8") as f:
        f.write(html)
    raise AssertionError(
        f"{name}: 0 оголошень двічі поспіль (HTTP 200, {len(html)} байт).\n"
        f"    Сторінку збережено в empty_page.html — відкрий її в браузері:\n"
        f"    - нормальна видача OLX -> змінились селектори, див. parse_listings()\n"
        f"    - капча / помилка / порожньо -> збій на боці OLX, просто повтори тест"
    )


def live():
    """Реальні запити на OLX: чи живі селектори і що б реально запостилось."""
    searches = [("iPhone 16 Pro", "iphone 16 pro", 30000, MODEL_16_PRO),
                ("iPhone 17", "iphone 17", 42000, MODEL_17),
                ("iPhone 17 Pro", "iphone 17 pro", 46000, MODEL_17_PRO)]
    seen = set()
    for name, query, maxp, model in searches:
        listings = fetch_cards(name, query, maxp)
        posts = [l for l in listings
                 if l["id"] not in seen and passes_filters(l, 18000, model)]
        for l in listings:
            if matches_model(l, model):
                seen.add(l["id"])
        print(f"\n=== {name}: {len(listings)} на сторінці -> запостить {len(posts)} ===")
        for l in posts[:5]:
            print(f"  {l['price_text']:24} {l['title'][:60]}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} тестів пройдено.")
    if "--live" in sys.argv:
        live()
        print("\nlive ok — селектори OLX робочі.")
