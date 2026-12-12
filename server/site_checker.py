"""Живая проверка цен на www.virage24.ru — только публичные страницы.

Гарантия промта: цены достаёт этот код, а не модель. search_product —
единственный источник данных для агента.
"""
import re, time, threading, urllib.parse
import requests
from bs4 import BeautifulSoup

BASE = "https://www.virage24.ru"
SEARCH_URL = BASE + "/search/?q={q}"
ALLOWED_HOST = "www.virage24.ru"   # все остальные домены/поддомены — запрет

_cache: dict = {}
_lock = threading.Lock()
_last_req = [0.0]
DELAY = 0.8          # пауза между запросами к сайту
CACHE_TTL = 600      # 10 минут


def _sleep_throttle():
    with _lock:
        dt = time.time() - _last_req[0]
        if dt < DELAY: time.sleep(DELAY - dt)
        _last_req[0] = time.time()


def _get(url: str, tries: int = 2):
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname and parsed.hostname != ALLOWED_HOST:
        raise ValueError(f"Запрещённый домен: {parsed.hostname}")
    headers = {"User-Agent": "Mozilla/5.0 (сверка счетов; контакт-бот сверки)"}
    for i in range(tries):
        try:
            r = requests.get(url, headers=headers, timeout=20)
            if r.status_code == 200: return r.text
        except requests.RequestException:
            pass
        time.sleep(1.5)
    return None


def _variants(article: str):
    a = article.strip()
    out = [a, a.replace(" ", ""), a.replace("-", " "), a.replace("-", "")]
    if not a.startswith("0") and a.isdigit() and len(a) < 7:
        out.append(a.zfill(6))
    seen = set(); uniq = []
    for v in out:
        v = v.strip()
        if v and v.lower() not in seen: seen.add(v.lower()); uniq.append(v)
    return uniq


def search_product(article: str, name: str = None):
    """Единственный инструмент поиска для агента. Возвращает JSON-подобный dict."""
    key = (article or "") + "|" + (name or "")
    with _lock:
        if key in _cache and time.time() - _cache[key][0] < CACHE_TTL:
            return _cache[key][1]
    result = {"query_article": article, "found": False, "candidates": [],
              "site_ok": False}
    queries = _variants(article) if article else []
    if not queries and name: queries = [name]
    site_alive = False
    for q in queries:
        _sleep_throttle()
        html = _get(SEARCH_URL.format(q=urllib.parse.quote(q)))
        if html is None: continue
        site_alive = True
        soup = BeautifulSoup(html, "lxml")
        # TODO: сверить CSS-селекторы с реальной выдачей поиска virage24.ru
        for card in soup.select(".product-card, .product-item, [class*=product] a[href]"):
            link = card.get("href") or (card.select_one("a[href]") or {}).get("href")
            if not link: continue
            title = (card.get_text(" ", strip=True) or "")[:120]
            price = _price_from_text(card.get_text(" ", strip=True))
            if not title: continue
            result["candidates"].append({"url": urllib.parse.urljoin(BASE, link),
                                         "title": title, "price": price})
    result["site_ok"] = site_alive
    # Совпадение по артикулу в карточке — проверяем в агенте/отчёте
    with _lock:
        _cache[key] = (time.time(), result)
    return result


def _price_from_text(text: str):
    m = re.search(r"([0-9]+(?:[ ,][0-9]{3})*(?:[.,][0-9]{1,2})?)\s*(?:₽|руб)", text or "")
    if not m: return None
    try:
        return float(m.group(1).replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def get_product_page(url: str):
    """Карточка товара: точное название, цена/шт, объёмные цены, остаток."""
    html = _get(url)
    if html is None: return None
    soup = BeautifulSoup(html, "lxml")
    title = soup.select_one("h1")
    # TODO: сверить селекторы цены и остатка с реальной карточкой товара
    price_el = soup.select_one("[class*=price], .product-price")
    stock_el = soup.select_one("[class*=stock], [class*=avail]")
    return {
        "url": url,
        "title": title.get_text(strip=True) if title else None,
        "price": _price_from_text(price_el.get_text(" ", strip=True)) if price_el else None,
        "stock": stock_el.get_text(" ", strip=True) if stock_el else None,
    }


def check_items(items, progress=None):
    checked = []
    for i, it in enumerate(items):
        if progress and i % 10 == 0:
            progress(f"Позиция {i + 1} из {len(items)}…")
        res = search_product(it.get("article") or "", it["name"])
        it = dict(it)
        it["search"] = res
        checked.append(it)
    return checked
