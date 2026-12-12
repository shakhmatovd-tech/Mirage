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
import re
from pathlib import Path
from typing import List, Optional

SCHEMA = {
    "invoice": {"number": "str|null", "items": "int", "vat_note": "str|null"},
    "checked_at": "str", "region": "str",
    "summary": {"ok": "int", "over": "int", "not_found": "int",
                "overpay_total": "float", "under_total": "float"},
    "items": [{"no": "int", "flag": "str", "name_invoice": "str",
               "article": "str|null", "name_site": "str|null", "url": "str|null",
               "found_by_name": "bool", "base_price_for_reference": "float|null",
               "price_invoice": "float|null",
               "price_site": "float|null", "diff": "float|null",
               "diff_pct": "float|null", "diff_text": "str|null",
               "stock": "str|null", "status": "str", "warnings": ["str"]}],
    "notes": ["str"],
}

_PACK_UNITS = {"упак", "уп", "пач", "пачка", "компл", "комплект", "набор", "наб"}
_STOCK_UNITS = {"шт", "штука", "штук"}


def _norm_art(a) -> str:
    return re.sub(r"[\s\-./]+", "", str(a or "").lower())


def _best_tier(volume_prices, qty: float):
    """Объёмная цена для количества qty (наибольший достигнутый порог)."""
    if not volume_prices or qty is None:
        return None
    hit = None
    for t in volume_prices:
        try:
            if qty >= float(t.get("from", 1)):
                hit = t
        except (TypeError, ValueError):
            continue
    return hit


def build_report(checked: List[dict], meta: Optional[dict] = None) -> dict:
    meta = meta or {}
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7)))
    items, notes = [], []
    s_ok = s_over = s_nf = 0
    overpay_total = under_total = 0.0
    for i, it in enumerate(checked, 1):
        site = _pick_candidate(it)
        warnings = []
        if it.get("qty_restored"): warnings.append("количество восстановлено из суммы")
        if not it.get("cross_ok", True): warnings.append("количество × цена ≠ сумма строки")

        inv_unit = (it.get("unit") or "").strip().lower().rstrip(".")
        if site:
            site_unit = (site.get("unit") or "").strip().lower()
            if site_unit == "шт" and inv_unit in _PACK_UNITS:
                warnings.append(f"единицы различаются: в счёте «{it.get('unit')}», "
                                f"на сайте «{site_unit}» — перепроверьте пересчёт")

        price_inv, base_price = it.get("price"), (site or {}).get("price")
        price_site = base_price
        tier = _best_tier((site or {}).get("volume_prices"), it.get("qty")) if site else None
        if tier:
            price_site = tier["price"]
            warnings.append(f"сверка по объёмной цене (от {tier['from']}): "
                            f"{tier['price']} ₽; базовая {base_price} ₽")
        diff = diff_pct = None
        if price_inv is not None and price_site:
            diff = round(price_inv - price_site, 2)
            diff_pct = round(diff / price_site * 100, 1)
        if site is None:
            flag, status = "", "позиция не найдена на сайте"; s_nf += 1
        else:
            overpay = round((price_inv - price_site) * (it.get("qty") or 0), 2) \
                      if price_inv is not None else 0
            if diff is not None and diff > 0:
                flag, s_over = "❌", s_over + 1
                status = f"цена выше сайта: переплата {overpay} ₽ за строку"
                overpay_total += overpay
            else:
                flag, s_ok = "✅", s_ok + 1
                underpay = -overpay if price_inv is not None else 0
                under_total += underpay
                status = "цена совпала" if diff == 0 else "счёт ниже сайта"
            if it.get("found_by_name"):
                status += " · найдено по названию, не по артикулу"
        if warnings:
            status += " · " + "; ".join(warnings)
        diff_text = (f"{'+' if diff and diff > 0 else ''}{diff} ₽ ({diff_pct}%)"
                     if diff is not None else None)
        items.append({
            "no": i, "flag": flag, "name_invoice": it["name"],
            "article": it.get("article"), "name_site": (site or {}).get("title"),
            "url": (site or {}).get("url"), "found_by_name": it.get("found_by_name", False),
            "base_price_for_reference": base_price,
            "price_invoice": price_inv, "price_site": price_site,
            "diff": diff, "diff_pct": diff_pct, "diff_text": diff_text,
            "stock": (site or {}).get("stock_text"), "status": status, "warnings": warnings,
        })
        if site and site.get("stock") is not None and it.get("qty") is not None:
            try:
                if int(site["stock"]) < it["qty"]:
                    notes.append(f"Позиция {i}: остаток {site['stock']} шт меньше "
                                 f"количества в счёте — перепроверьте наличие")
            except (TypeError, ValueError):
                pass
        if it.get("ambiguous_match"):
            notes.append(f"Позиция {i}: на сайте несколько товаров с артикулом "
                         f"{it.get('article') or '—'} — сверка по первому совпадению, "
                         f"уточните позицию")
    if not any("сайт" in n for n in notes) and checked and \
            all(it.get("search", {}).get("site_ok") is False for it in checked):
        notes.append("Сайт был недоступен — цены не проверены, отчёт неполный")
    return {
        "invoice": {"number": meta.get("number"), "items": len(items),
                    "vat_note": meta.get("vat_note")},
        "checked_at": now.strftime("%d.%m.%Y %H:%M (Красноярск)"),
        "region": "Красноярск (www.virage24.ru)",
        "summary": {"ok": s_ok, "over": s_over, "not_found": s_nf,
                    "overpay_total": round(overpay_total, 2),
                    "under_total": round(under_total, 2)},
        "items": items, "notes": notes,
    }


def _pick_candidate(it: dict):
    """Выбор кандидата: точное совпадение артикула, иначе — по названию.

    Совпадение артикула проверяется по полю article из ответа сайта (как на
    карточке), нормализация: регистр, пробелы, дефисы, точки, слэши.
    Несколько совпадений по артикулу — неоднозначность (ambiguous_match),
    выбор первого совпадения + примечание в отчёте.
    """
    res = it.get("search") or {}
    cands = res.get("candidates") or []
    art = _norm_art(it.get("article") or "")
    if art:
        art_matches = [c for c in cands if _norm_art(c.get("article")) == art]
        if len(art_matches) > 1:
            it["ambiguous_match"] = True
        if art_matches:
            return art_matches[0]
    for c in cands:
        # грубое совпадение по названию — TODO: заменить на LLM-сопоставление
        c_title = (c.get("title") or "").lower()
        words = [w for w in re.split(r"[\s,.]+", it["name"].lower()) if len(w) > 3]
        if words and sum(w in c_title for w in words) / len(words) > 0.7:
            it["found_by_name"] = True
            return c
    return None


def build_xlsx(checked: List[dict], out_dir, meta: Optional[dict] = None) -> Path:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    out_dir = Path(out_dir)
    rep = build_report(checked, meta)
    wb = openpyxl.Workbook(); ws = wb.active
    ws.title = "Сверка"
    ws.append(["№ счёта", "✅/❌", "Наименование в счёте", "Артикул",
               "Наименование на сайте", "Цена в счёте", "Цена на сайте",
               "Расхождение", "Остаток на сайте", "Статус"])
    for c in ws[1]: c.font = Font(bold=True)
    red = PatternFill("solid", fgColor="FDE7E7"); green = PatternFill("solid", fgColor="E5F2E6")
    for it in rep["items"]:
        ws.append([it["no"], it["flag"], it["name_invoice"], it["article"],
                   it["name_site"], it["price_invoice"], it["price_site"],
                   it["diff_text"], it["stock"], it["status"]])
        fill = red if it["flag"] == "❌" else green if it["flag"] == "✅" else None
        if fill:
            for c in ws[ws.max_row]: c.fill = fill
    for col, w in zip("ABCDEFGHIJ", (7, 5, 40, 14, 40, 12, 12, 18, 14, 34)):
        ws.column_dimensions[col].width = w
    p = out_dir / f"svodka_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}.xlsx"
    wb.save(p)
    return p
