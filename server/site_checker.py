"""Живая проверка цен на www.virage24.ru — только публичные страницы сайта.

Гарантия промта: цены достаёт этот код напрямую с сайта (его собственный
JSON-API поиска и страницы товаров), а не модель. Сниппеты, кеш поисковых
систем и сохранённые копии страниц не используются вообще.
"""
import json, math, re, time, threading, urllib.parse
from decimal import Decimal
import requests
from bs4 import BeautifulSoup
from catalog_1c import load_lookups, unit_key as catalog_unit_key

BASE = "https://www.virage24.ru"
SEARCH_API = BASE + "/api/virage/search?page={page}&term={term}"
SEARCH_URL = BASE + "/search/?term={term}"     # человекочитаемая выдача (запасной вариант)
PRODUCT_URL = BASE + "/product/{slug}"
ALLOWED_HOST = "www.virage24.ru"   # все остальные домены/поддомены — запрет
REGION_KEYWORD = "Красноярск"
UA = "Mozilla/5.0 (compatible; invoice-checker-bot; +contact via MAX bot)"

_cache: dict = {}
_standard_cache: dict = {}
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
            r = requests.get(url, headers={"User-Agent": UA}, timeout=20, allow_redirects=False)
            if r.status_code == 200: return r.text
        except requests.RequestException:
            pass
        time.sleep(1.5)
    return None


def verify_region(*, retry_failed=False) -> bool:
    """Подтверждение региона по содержимому сайта (город на главной странице).

    Один раз за процесс; результат кешируется. False — регион не подтверждён,
    поиск отключается (сверка пометит сайт недоступным).
    """
    if _region_state[0] is not None and not (retry_failed and _region_state[0] is False):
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
            r = requests.get(url, headers={"User-Agent": UA}, timeout=20, allow_redirects=False)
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
        try:
            q = int(p.get("quantity_from") or 1)
        except (TypeError, ValueError):
            continue
        try:
            price = float(p.get("price"))
        except (TypeError, ValueError):
            price = None
        # Не подменяем недоступную цену достигнутого порога розничной ценой.
        if price is not None and (not math.isfinite(price) or price <= 0):
            price = None
        tiers.append((q, price))
    tiers.sort(key=lambda t: t[0])
    return tiers


def _stock_text(rem, unit="шт") -> str | None:
    if not rem or rem.get("sum") is None:
        return None
    total, stores = rem.get("sum"), rem.get("count")
    if stores and int(stores) > 1:
        return f"В наличии: {total} {unit} (в {int(stores)} магазинах)"
    return f"В наличии: {total} {unit}"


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
    if not any(price is not None for _, price in tiers):
        return None
    base = tiers[0][1] if tiers[0][0] <= 1 else None
    rem = it.get("remainder") or {}
    unit = (it.get("measure") or {}).get("symbol_rus")
    return {
        "url": PRODUCT_URL.format(slug=it.get("slug") or ""),
        "title": (it.get("title") or "")[:200],
        "article": it.get("article"),
        "code": it.get("code"),
        "price": base,
        "volume_prices": [
            {"from": f, "price": p, "base": base} for f, p in tiers if f > 1
        ],
        "stock": rem.get("sum"),
        "stock_text": _stock_text(rem, unit or "шт"),
        "unit": unit,
    }


_CABLE_MARK = re.compile(r"\b(?:шввп|ввг|пвс|пугвв?|аввг|кгнг|сип)[\w()\-]*", re.I)
_CABLE_SIZE = re.compile(r"(?<!\w)(\d+)\s*[*xх×]\s*(\d+(?:[,.]\d+)?)(?![\d.,])", re.I)
_CABLE_STANDARD = re.compile(r"\bгост\s+(\d+(?:[.\-–‑]\d+)+)", re.I)
_CABLE_LENGTH = re.compile(r"/\s*(\d+(?:[,.]\d+)?)\s*/|(?<![\d.,])(\d+(?:[,.]\d+)?)\s*м(?!\w)", re.I)
_METER_UNITS = {"м", "метр", "метра", "метров", "погм", "мп", "мпог"}
_COIL_UNITS = {"шт", "штука", "штук", "бухта", "бухт", "рулон", "рул"}


def _cable_description(name):
    name = name.lower().replace("ё", "е")
    mark = _CABLE_MARK.search(name)
    sizes = tuple((int(cores), Decimal(section.replace(",", ".")))
                  for cores, section in _CABLE_SIZE.findall(name))
    if not mark or not sizes:
        return None

    standard = _CABLE_STANDARD.search(name)
    length = _CABLE_LENGTH.search(name)
    qualifiers = name[:mark.start()] + " " + name[mark.end():]
    for pattern in (_CABLE_SIZE, _CABLE_STANDARD, _CABLE_LENGTH):
        qualifiers = pattern.sub(" ", qualifiers)
    qualifiers = set(re.findall(r"\w+", qualifiers)) - {
        "провод", "кабель", "гост", "бухта", "рулон", "м", "мм", "мм²",
    }
    return {
        "mark": re.sub(r"[^\w]", "", mark[0]),
        "sizes": sizes,
        "standard": _standard_id(standard[0]) if standard else None,
        "length": Decimal((length[1] or length[2]).replace(",", ".")) if length else None,
        "qualifiers": qualifiers,
    }


def _standard_id(value):
    standard = _CABLE_STANDARD.search(value or "")
    return re.sub(r"[–‑]", "-", standard[1]) if standard else None


def _unit_key(value):
    return re.sub(r"[\s.]+", "", (value or "").lower())


def _product_standard(url):
    with _lock:
        cached = _standard_cache.get(url)
        if cached and time.time() - cached[0] < CACHE_TTL:
            return cached[1]
    _sleep_throttle()
    page = get_product_page(url)
    standard = _standard_id((page or {}).get("standard"))
    if standard:
        with _lock:
            _standard_cache[url] = (time.time(), standard)
    return standard


def _match_cable(cable, unit, candidates):
    matches = []
    incomplete = False
    invoice_unit = _unit_key(unit)
    for candidate in candidates:
        product = _cable_description(candidate["title"])
        if not product or (product["mark"], product["sizes"]) != (cable["mark"], cable["sizes"]):
            continue
        if not cable["qualifiers"] <= product["qualifiers"]:
            continue

        site_unit = _unit_key(candidate.get("unit"))
        if invoice_unit in _METER_UNITS:
            if site_unit not in _METER_UNITS:
                continue
        elif invoice_unit in _COIL_UNITS and cable["length"] is not None:
            if site_unit not in _COIL_UNITS or product["length"] != cable["length"]:
                continue
        else:
            incomplete = True
            continue

        if cable["standard"]:
            standard = product["standard"] or _product_standard(candidate["url"])
            if not standard:
                incomplete = True
                continue
            if standard != cable["standard"]:
                continue
        matches.append(candidate)
    return matches, incomplete


def _name_queries(name):
    if not name:
        return []
    size_query, replacements = re.subn(r"(?<=\d)\s*[*xх×]\s*(?=\d)", "х", name, flags=re.I)
    if not replacements:
        return [name]
    size_query = re.sub(r"(?<=\d)\s*(?:см|мм)\.?(?=\s|[,.;)]|$)", " ", size_query, flags=re.I)
    return list(dict.fromkeys((name, " ".join(size_query.split()))))


def search_product(article: str, name: str = None, *, refresh=False):
    """Единственный инструмент поиска для агента. Возвращает JSON-подобный dict.

    Сначала собирает выдачу по наименованию, затем уточняет по артикулу.
    Какой запрос вернул кандидатов, видно в result["query_used"].
    """
    key = (article or "") + "|" + (name or "")
    with _lock:
        if not refresh and key in _cache and time.time() - _cache[key][0] < CACHE_TTL:
            return _cache[key][1]
    result = {"query_article": article, "found": False, "candidates": [],
              "site_ok": False, "query_used": None}
    if not verify_region(retry_failed=refresh):
        # регион не подтверждён по содержимому сайта — сверки не делаем
        with _lock:
            _cache[key] = (time.time(), result)
        return result
    article_queries = _variants(article) if article else []
    article_keys = {query.casefold() for query in article_queries}
    name_queries = _name_queries(name)
    short_name = " ".join(name_queries[-1].split()[:4]) if name_queries else ""
    if not short_name or short_name in name_queries:
        short_name = None
    queries = dict.fromkeys(name_queries + ([short_name] if short_name else []) + article_queries)
    cable = _cable_description(name or "")
    candidates = {}
    exact_article_found = False
    for q in queries:
        if q == short_name and candidates:
            continue
        by_name = q in name_queries or q == short_name
        if not by_name and exact_article_found:
            break
        _sleep_throttle()
        data = _search_api(q)
        if data is None: continue
        result["site_ok"] = True
        products = list(data.get("data") or [])
        if cable and by_name:
            for page in range(2, (data.get("last_page") or 1) + 1):
                _sleep_throttle()
                next_data = _search_api(q, page=page)
                if next_data is None:
                    result["incomplete"] = True
                    break
                products.extend(next_data.get("data") or [])
        matches = [candidate for product in products if (candidate := _make_candidate(product))]
        if not matches:
            continue
        result["query_used"] = q
        for candidate in matches:
            candidates.setdefault(candidate["url"], candidate)
        if not name and any(str(c.get("code")) == article for c in matches):
            break
        exact_article_found = exact_article_found or any(
            str(candidate.get("article") or "").strip().casefold() in article_keys
            for candidate in matches
        )
    result["candidates"] = list(candidates.values())
    result["found"] = bool(candidates)
    with _lock:
        _cache[key] = (time.time(), result)
    return result


def find_product_by_code(code: str, item: dict, *, refresh=True):
    """Запрашивает актуальные цены по коду, даже если его уже искали в этом счёте."""
    result = search_product(code, refresh=refresh)
    if not result["site_ok"]:
        raise ConnectionError("Сайт «Вираж» не ответил. Повторите поиск позже.")
    matches = [candidate for candidate in result["candidates"]
               if str(candidate.get("code") or "").strip() == code]
    if not matches:
        raise ValueError(f"Товар с кодом {code} не найден или у него нет цены на сайте.")
    if len(matches) > 1:
        raise ValueError(f"По коду {code} найдено несколько карточек. Проверьте код.")
    cable = _cable_description(item["name"])
    if cable:
        compatible, incomplete = _match_cable(cable, item.get("unit"), matches)
        if incomplete:
            raise ValueError("Не удалось подтвердить характеристики или единицу продажи кабеля.")
        if not compatible:
            raise ValueError("По этому коду найден кабель с другими характеристиками или единицей продажи.")
    return matches[0]


def _nuxt_product_standard(soup, slug):
    script = soup.find("script", id="__NUXT_DATA__")
    if not script or not script.string:
        return None
    try:
        data = json.loads(script.string)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None

    def dereference(index):
        if type(index) is int and 0 <= index < len(data):
            return data[index]
        return None

    for product in data:
        if not isinstance(product, dict) or dereference(product.get("slug")) != slug:
            continue
        properties = dereference(product.get("properties"))
        if not isinstance(properties, list):
            continue
        for ref in properties:
            prop = dereference(ref)
            if isinstance(prop, dict) and dereference(prop.get("name")) == "Стандарт":
                value = dereference(prop.get("value"))
                return value if isinstance(value, str) else None
    return None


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
    standard_label = soup.find("span", string="Стандарт")
    standard = None
    if standard_label:
        cells = standard_label.parent.find_all("span", recursive=False)
        if len(cells) >= 3:
            standard = cells[-1].get_text(" ", strip=True)
    if not standard:
        slug = urllib.parse.urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        standard = _nuxt_product_standard(soup, slug)
    return {
        "url": url,
        "title": title.get_text(strip=True) if title else None,
        "standard": standard,
    }


def check_catalog_product(item, product):
    """Используем только карточку с указанным кодом и той же единицей продажи."""
    item["catalog_code"] = product.virage_code
    if not item.get("unit") and product.unit:
        item["unit"] = product.unit
        item["unit_from_catalog"] = True
    try:
        candidate = find_product_by_code(product.virage_code, item, refresh=False)
    except (ValueError, ConnectionError) as exc:
        item["catalog_issue"] = f"Код «Виража» {product.virage_code} из справочника 1С: {exc}"
        return
    invoice_unit = catalog_unit_key(item.get("unit"))
    site_unit = catalog_unit_key(candidate.get("unit"))
    if not invoice_unit or invoice_unit != site_unit:
        item["catalog_issue"] = (
            f"Код «Виража» {product.virage_code}: единицы не подтверждены "
            f"(1С «{item.get('unit') or '—'}», сайт «{candidate.get('unit') or '—'}»)"
        )
        return
    item["catalog_candidate"] = candidate


def check_items(items, progress=None):
    checked = []
    for i, (it, match) in enumerate(zip(items, load_lookups(items))):
        if progress and i % 10 == 0:
            progress(f"Позиция {i + 1} из {len(items)}…")
        it = dict(it)
        if match.issue:
            it["catalog_issue"] = match.issue
        elif match.product:
            check_catalog_product(it, match.product)
        if match.issue or match.product:
            checked.append(it)
            continue
        article = it.get("article") or ""
        name = it["name"]
        res = search_product(article, name)
        cable = _cable_description(name)
        if cable:
            # Правила единиц зависят от строки счёта, поэтому не меняем общий кеш поиска.
            matches, incomplete = _match_cable(cable, it.get("unit"), res["candidates"])
            res = {**res, "cable_matches": matches,
                   "match_incomplete": incomplete or res.get("incomplete", False)}
        it["search"] = res
        checked.append(it)
    return checked
