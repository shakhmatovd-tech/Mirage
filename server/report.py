"""Сборка отчёта: JSON для фронтенда + Excel.

Правила отчёта — по регламенту сверки:
- порядок позиций строго как в счёте, ненайденные не пропускать;
- объёмные цены: сверять по объёмной, если количество счёта достигает порога,
  базовую цену держать для справки (base_price_for_reference);
- предупреждения (восстановленное количество, не сходится сумма строки,
  разные единицы, объёмная цена) — в статусе позиции и в warnings;
- остаток меньше количества счёта — прямое предупреждение в notes.
"""
import datetime
import math
import uuid
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import List, Optional

from catalog_1c import unit_key

SCHEMA = {
    "invoice": {"number": "str|null", "items": "int", "vat_note": "str|null"},
    "checked_at": "str", "region": "str",
    "summary": {"ok": "int", "over": "int", "not_found": "int",
                "ambiguous": "int", "unverified": "int",
                "overpay_total": "float", "under_total": "float"},
    "items": [{"no": "int", "flag": "str", "name_invoice": "str",
               "article": "str|null", "name_site": "str|null", "url": "str|null",
               "found_by_name": "bool", "ambiguous_match": "bool", "match_incomplete": "bool",
               "selected_from": "int",
               "base_price_for_reference": "float|null",
               "qty_invoice": "float|null", "unit_invoice": "str|null",
               "price_invoice": "float|null",
               "price_site": "float|null", "diff": "float|null",
               "diff_pct": "float|null", "diff_text": "str|null", "line_diff": "float|null",
               "stock": "str|null", "stock_sufficient": "bool|null", "status": "str", "warnings": ["str"]}],
    "notes": ["str"],
}

_CENT = Decimal("0.01")


class PriceCheckError(ValueError):
    """Ручной выбор нельзя сохранить без сверки цены."""


def _price(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0:
            return None
        return amount.quantize(_CENT, rounding=ROUND_HALF_UP) or None
    except InvalidOperation:
        return None


def _rub(amount):
    return f"{amount:.2f} ₽".replace(".", ",")


def _norm_art(a) -> str:
    return re.sub(r"[\s\-./]+", "", str(a or "").lower())


def _best_tier(volume_prices, qty: float):
    """Объёмная цена для количества qty (наибольший достигнутый порог)."""
    if not volume_prices or qty is None:
        return None
    hit = None
    for t in volume_prices:
        try:
            threshold = float(t.get("from", 1))
            if qty >= threshold and (hit is None or threshold > float(hit.get("from", 1))):
                hit = t
        except (TypeError, ValueError):
            continue
    return hit


def build_report(checked: List[dict], meta: Optional[dict] = None) -> dict:
    meta = meta or {}
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7)))
    items, notes = [], []
    s_ok = s_over = s_nf = s_unverified = 0
    overpay_total = under_total = Decimal(0)
    for i, it in enumerate(checked, 1):
        site = _pick_candidate(it)
        selected_from = it.get("selected_from", 0)
        warnings = []
        if it.get("qty_restored"): warnings.append("количество восстановлено из суммы")
        if it.get("unit_from_catalog"): warnings.append(f"единица «{it['unit']}» взята из справочника 1С")
        if not it.get("cross_ok", True): warnings.append("количество × цена ≠ сумма строки")

        qty = it.get("qty")
        if qty is not None and (not math.isfinite(qty) or qty <= 0):
            qty = None
        price_inv = _price(it.get("price"))
        base_price = _price((site or {}).get("price"))
        tiers = (site or {}).get("volume_prices")
        tier = _best_tier(tiers, qty)
        price_site = _price(tier["price"]) if tier else base_price
        diff = diff_pct = line_diff = None
        inv_unit = it.get("unit")
        site_unit = (site or {}).get("unit")
        inv_unit_key, site_unit_key = unit_key(inv_unit), unit_key(site_unit)
        units_differ = inv_unit_key and site_unit_key and inv_unit_key != site_unit_key
        issue = None
        if price_inv is None:
            issue = "в счёте нет корректной цены за единицу"
        elif tiers and qty is None:
            issue = "без количества в счёте нельзя выбрать объёмную или обычную цену"
            price_site = None
        elif price_site is None:
            issue = "на сайте нет действующей цены для количества из счёта"
        elif units_differ:
            issue = f"единицы различаются, в счёте «{inv_unit}», на сайте «{site_unit}»"
        if tier and price_site is not None:
            base_note = f", базовая {_rub(base_price)}" if base_price is not None else ""
            warnings.append(f"объёмная цена от {tier['from']} — {_rub(price_site)}{base_note}")
        if site is None:
            flag = ""
            if it.get("catalog_issue"):
                s_unverified += 1
                status = it["catalog_issue"]
            elif it.get("search", {}).get("match_incomplete"):
                s_unverified += 1
                status = "не удалось подтвердить характеристики или единицу продажи"
            else:
                s_nf += 1
                status = "позиция не найдена на сайте"
        elif issue:
            status = "Цены не сверены — " + issue
            if it.get("manual_candidate"):
                raise PriceCheckError(status)
            flag = ""
            s_unverified += 1
        else:
            diff = price_inv - price_site
            diff_pct = (diff / price_site * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            if qty is not None:
                line_diff = (diff * Decimal(str(qty))).quantize(_CENT, rounding=ROUND_HALF_UP)
            else:
                warnings.append("нет количества, разница за строку не рассчитана")
            if diff > 0:
                flag, s_over = "❌", s_over + 1
                status = "в счёте дороже"
                if line_diff is not None:
                    status += f" · переплата за строку {_rub(line_diff)}"
                    overpay_total += line_diff
            else:
                flag, s_ok = "✅", s_ok + 1
                status = "цены совпадают" if diff == 0 else "в счёте дешевле"
                if diff < 0 and line_diff is not None:
                    status += f" · экономия за строку {_rub(-line_diff)}"
                    under_total -= line_diff
            if it.get("manual_candidate"):
                status += f" · код «Виража» {site['code']} · {site['title']}"
            elif it.get("catalog_candidate"):
                status += f" · по справочнику 1С {it['code_1c']} → «Вираж» {site['code']}"
            elif it.get("found_by_name"):
                status += " · сопоставлено по названию"
            if selected_from > 1:
                status += f" · выбран ближайший из {selected_from} подходящих"
                code = f" (код {site['code']})" if site.get("code") else ""
                notes.append(f"Позиция {i}: автоматически выбран «{site['title']}»{code} "
                             f"из {selected_from} подходящих товаров.")
        if warnings:
            status += " · " + "; ".join(warnings)
        diff_text = (f"{'+' if diff > 0 else ''}{diff:.2f} ₽ ({diff_pct}%)".replace(".", ",")
                     if diff is not None else None)
        stock_sufficient = None
        if site and qty is not None and inv_unit_key and inv_unit_key == site_unit_key:
            try:
                available = float(site.get("stock"))
            except (TypeError, ValueError):
                available = None
            if available is not None and math.isfinite(available) and available >= 0:
                stock_sufficient = available >= qty
            if stock_sufficient is False:
                notes.append(f"Позиция {i}: остаток {site['stock']} {site_unit} меньше "
                             f"количества в счёте — перепроверьте наличие")
        items.append({
            "no": i, "flag": flag, "name_invoice": it["name"],
            "article": it.get("article"), "name_site": (site or {}).get("title"),
            "url": (site or {}).get("url"), "found_by_name": it.get("found_by_name", False),
            "ambiguous_match": False, "selected_from": selected_from,
            "match_incomplete": bool(site is None and (it.get("catalog_issue")
                                                       or it.get("search", {}).get("match_incomplete"))),
            "base_price_for_reference": float(base_price) if base_price is not None else None,
            "qty_invoice": qty, "unit_invoice": inv_unit,
            "price_invoice": float(price_inv) if price_inv is not None else None,
            "price_site": float(price_site) if price_site is not None else None,
            "diff": float(diff) if diff is not None else None,
            "diff_pct": float(diff_pct) if diff_pct is not None else None, "diff_text": diff_text,
            "line_diff": float(line_diff) if line_diff is not None else None,
            "stock": (site or {}).get("stock_text"), "stock_sufficient": stock_sufficient,
            "status": status, "warnings": warnings,
        })
    if checked and all(not it.get("manual_candidate") and it.get("search", {}).get("site_ok") is False
                       for it in checked):
        notes.append("Сайт был недоступен — цены не проверены, отчёт неполный")
    return {
        "invoice": {"number": meta.get("number"), "items": len(items),
                    "vat_note": meta.get("vat_note")},
        "checked_at": now.strftime("%d.%m.%Y %H:%M (Красноярск)"),
        "region": "Красноярск (www.virage24.ru)",
        "summary": {"ok": s_ok, "over": s_over, "not_found": s_nf,
                    "ambiguous": 0, "unverified": s_unverified,
                    "overpay_total": float(overpay_total),
                    "under_total": float(under_total)},
        "items": items, "notes": notes,
    }


_DIMENSIONS = re.compile(r"(?<!\w)(\d+(?:,\d+)?(?:х\d+(?:,\d+)?)+)\s*(мм|см|м)?(?!\w)")


def _normalize_name(name):
    name = name.lower().replace("ё", "е")
    name = re.sub(r"(?<=\d)\s*[*xх×]\s*(?=\d)", "х", name)
    name = re.sub(r"(?<=\d)\.(?=\d)", ",", name)
    return re.sub(r"(?<=\d)(?=(?:мм|см|м)\b)", " ", name)


def _name_tokens(name):
    return set(re.findall(r"\w+(?:,\d+)?", _normalize_name(name)))


def _closest_candidate(matches, item, article):
    invoice_words = _name_tokens(item["name"])
    qty = item.get("qty")

    def rank(candidate):
        words = _name_tokens(candidate.get("title") or "")
        similarity = len(invoice_words & words) / max(1, len(invoice_words | words))
        article_matches = article and _norm_art(candidate.get("article")) == article
        try:
            stock = float(candidate.get("stock") or 0)
        except (TypeError, ValueError):
            stock = 0
        enough_stock = stock > 0 and (qty is None or stock >= qty)
        tier = _best_tier(candidate.get("volume_prices"), qty)
        price = tier["price"] if tier else candidate["price"]
        return (-similarity, not article_matches, not enough_stock, stock <= 0,
                price if price is not None else float("inf"), candidate["url"])

    return min(matches, key=rank)


def _pick_candidate(it: dict):
    """Название определяет совпадение, артикул уточняет выбор или служит запасным ключом."""
    direct = it.get("manual_candidate") or it.get("catalog_candidate")
    if direct:
        return direct
    search = it.get("search") or {}
    if search.get("match_incomplete"):
        return None
    cable_matches = search.get("cable_matches")
    candidates = cable_matches if cable_matches is not None else (search.get("candidates") or [])
    # При постраничном поиске одна карточка может попасть в выдачу повторно.
    candidates = list({candidate["url"]: candidate for candidate in candidates}.values())
    article = _norm_art(it.get("article"))
    invoice_words = _name_tokens(it["name"])
    significant_words = {word for word in invoice_words if len(word) > 3} or invoice_words
    invoice_dimensions = _DIMENSIONS.findall(_normalize_name(it["name"]))
    exact_names, partial_names, articles = [], [], []
    for candidate in candidates:
        title = candidate.get("title") or ""
        words = _name_tokens(title)
        if cable_matches is None:
            dimensions = _DIMENSIONS.findall(_normalize_name(title))
            size_matches = all(any(size == other and (not unit or not other_unit or unit == other_unit)
                                   for other, other_unit in dimensions)
                               for size, unit in invoice_dimensions)
            if dimensions and not size_matches:
                continue
        else:
            size_matches = True

        if invoice_words and invoice_words == words:
            exact_names.append(candidate)
        elif cable_matches is not None or (
            size_matches and significant_words and
            sum(word in words or (word.isalpha() and any(term.startswith(word) for term in words))
                for word in significant_words) / len(significant_words) > 0.7
        ):
            partial_names.append(candidate)
        if article and _norm_art(candidate.get("article")) == article:
            articles.append(candidate)

    matches = exact_names or partial_names or articles
    if not matches:
        return None
    it["found_by_name"] = bool(exact_names or partial_names)
    it["selected_from"] = len(matches)
    return _closest_candidate(matches, it, article) if len(matches) > 1 else matches[0]


def build_xlsx(checked: List[dict], out_dir, meta: Optional[dict] = None, *, report=None) -> Path:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    out_dir = Path(out_dir)
    rep = report if report is not None else build_report(checked, meta)
    wb = openpyxl.Workbook(); ws = wb.active
    ws.title = "Сверка"
    ws.append(["№ счёта", "✅/❌", "Наименование в счёте", "Артикул",
               "Наименование на сайте", "Цена в счёте", "Цена на сайте",
               "Расхождение", "Остаток на сайте", "Статус", "Карточка товара"])
    for c in ws[1]: c.font = Font(bold=True)
    red = PatternFill("solid", fgColor="FDE7E7"); green = PatternFill("solid", fgColor="E5F2E6")
    for it in rep["items"]:
        ws.append([it["no"], it["flag"], it["name_invoice"], it["article"],
                   it["name_site"], it["price_invoice"], it["price_site"],
                   it["diff_text"], it["stock"], it["status"], None])
        if it["url"]:
            cell = ws.cell(ws.max_row, 11, "Открыть на сайте")
            cell.hyperlink = it["url"]
            cell.style = "Hyperlink"
        fill = red if it["flag"] == "❌" else green if it["flag"] == "✅" else None
        if fill:
            for c in ws[ws.max_row]: c.fill = fill
    for col, w in zip("ABCDEFGHIJK", (7, 5, 40, 14, 40, 12, 12, 18, 14, 34, 24)):
        ws.column_dimensions[col].width = w
    p = out_dir / f"svodka_{uuid.uuid4().hex}.xlsx"
    wb.save(p)
    return p
