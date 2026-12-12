"""Живая проверка цен на www.virage24.ru — только публичные страницы сайта.

Гарантия промта: цены достаёт этот код напрямую с сайта (его собственный
JSON-API поиска и страницы товаров), а не модель. Сниппеты, кеш поисковых
систем и сохранённые копии страниц не используются вообще.
"""
import re, time, threading, urllib.parse
import requests
from bs4 import BeautifulSoup

BASE = "https://www.virage24.ru"
SEARCH_API = BASE + "/api/virage/search?page={page}&term={term}"
SEARCH_URL = BASE + "/search/?term={term}"     # человекочитаемая выдача (запасной вариант)
PRODUCT_URL = BASE + "/product/{slug}"
ALLOWED_HOST = "www.virage24.ru"   # все остальные домены/поддомены — запрет
REGION_KEYWORD = "Красноярск"
UA = "Mozilla/5.0 (compatible; invoice-checker-bot; +contact via MAX bot)"

_cache: dict = {}
_lock = threading.Lock()
_last_req = [0.0]
DELAY = 0.8          # пауза между запросами к сайту
CACHE_TTL = 600      # 10 минут

_region_state = [None]   # None | True | False — проверка региона один раз за процесс


def _sleep_throttle():
    with _lock:
        dt = time.time() - _last_req[0]
        if dt < DELAY: time.sleep(DELAY - dt)
        _last_req[0] = time.time()


def _get(url: str, tries: int = 2):
    """GET текста публичной страницы только с разрешённого домена."""
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname and parsed.hostname != ALLOWED_HOST:
        raise ValueError(f"Запрещённый домен: {parsed.hostname}")
    for i in range(tries):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
            if r.status_code == 200: return r.text
        except requests.RequestException:
            pass
        time.sleep(1.5)
    return None


def verify_region() -> bool:
    """Подтверждение региона по содержимому сайта (город на главной странице).

    Один раз за процесс; результат кешируется. False — регион не подтверждён,
    поиск отключается (сверка пометит сайт недоступным).
    """
    if _region_state[0] is not None:
        return _region_state[0]
    html = _get(BASE + "/")
    ok = bool(html and REGION_KEYWORD in html)
    with _lock:
        _region_state[0] = ok
    return ok


def _search_api(term: str, page: int = 1):
    """JSON-API поиска сайта: цены (включая объёмные), остатки, артикулы."""
    url = SEARCH_API.format(page=page, term=urllib.parse.quote(str(term or ""), safe=""))
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname and parsed.hostname != ALLOWED_HOST:
        raise ValueError(f"Запрещённый домен: {parsed.hostname}")
    for i in range(2):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
            if r.status_code == 200:
                return r.json()
        except (requests.RequestException, ValueError):
            pass
        time.sleep(1.5)
    return None


def _price_tiers(prices):
    """[(quantity_from, price)] из ответа API, отсортировано по порогу."""
    tiers = []
    for p in prices or []:
        q = p.get("quantity_from") or 1
        try:
            tiers.append((int(q), float(p.get("price"))))
        except (TypeError, ValueError):
            continue
    tiers.sort(key=lambda t: t[0])
    return tiers


def _stock_text(rem) -> str | None:
    if not rem or rem.get("sum") is None:
        return None
    total, stores = rem.get("sum"), rem.get("count")
    if stores and int(stores) > 1:
        return f"В наличии: {total} шт (в {int(stores)} магазинах)"
    return f"В наличии: {total} шт"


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


def _make_candidate(it: dict) -> dict | None:
    tiers = _price_tiers(it.get("prices"))
    if not tiers:
        return None
    rem = it.get("remainder") or {}
    measure = it.get("measure") or {}
    return {
        "url": PRODUCT_URL.format(slug=it.get("slug") or ""),
        "title": (it.get("title") or "")[:200],
        "article": it.get("article"),
        "code": it.get("code"),
        "price": tiers[0][1],                       # базовая цена (от 1 шт)
        "volume_prices": [
            {"from": f, "price": p, "base": tiers[0][1]} for f, p in tiers if f > 1
        ],
        "stock": rem.get("sum"),
        "stock_text": _stock_text(rem),
        "unit": measure.get("symbol_rus"),
    }


def search_product(article: str, name: str = None):
    """Единственный инструмент поиска для агента. Возвращает JSON-подобный dict.

    Порядок запросов: варианты написания артикула (как в счёте, без пробелов,
    с пробелами вместо дефисов, с ведущими нулями) — при неудаче поиск по
    наименованию. Какой вариант сработал, видно в result["query_used"].
    """
    key = (article or "") + "|" + (name or "")
    with _lock:
        if key in _cache and time.time() - _cache[key][0] < CACHE_TTL:
            return _cache[key][1]
    result = {"query_article": article, "found": False, "candidates": [],
              "site_ok": False, "query_used": None}
    if not verify_region():
        # регион не подтверждён по содержимому сайта — сверки не делаем
        with _lock:
            _cache[key] = (time.time(), result)
        return result
    queries = _variants(article) if article else []
    if not queries and name: queries = [name]
    for q in queries:
        _sleep_throttle()
        data = _search_api(q)
        if data is None: continue
        result["site_ok"] = True
        for it in (data or {}).get("data") or []:
            cand = _make_candidate(it)
            if cand: result["candidates"].append(cand)
        if result["candidates"]:
            result["found"] = True
            result["query_used"] = q
            break
    with _lock:
        _cache[key] = (time.time(), result)
    return result


def get_product_page(url: str):
    """Карточка товара: точное название из h1 (запасной источник заголовка).

    Цену и остаток здесь не парсим: данные карточки уже приходят из JSON-API
    поиска (prices, remainder). Если понадобится разбор состояния SPA —
    TODO: распарсить window.__NUXT__ на странице /product/{slug}.
    """
    html = _get(url)
    if html is None: return None
    soup = BeautifulSoup(html, "lxml")
    title = soup.select_one("h1")
    return {
        "url": url,
        "title": title.get_text(strip=True) if title else None,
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
