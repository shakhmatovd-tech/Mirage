"""Сборка отчёта: JSON для фронтенда + Excel."""
import datetime
from pathlib import Path
from typing import List

SCHEMA = {
    "invoice": {"number": "str", "items": "int", "vat_note": "str"},
    "checked_at": "str", "region": "str",
    "summary": {"ok": "int", "over": "int", "not_found": "int",
                "overpay_total": "float", "under_total": "float"},
    "items": [{"no": "int", "flag": "str", "name_invoice": "str",
               "article": "str|null", "name_site": "str|null", "url": "str|null",
               "found_by_name": "bool", "price_invoice": "float|null",
               "price_site": "float|null", "diff": "float|null",
               "diff_pct": "float|null", "diff_text": "str|null",
               "stock": "str|null", "status": "str", "warnings": ["str"]}],
    "notes": ["str"],
}


def build_report(checked: List[dict]) -> dict:
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7)))
    items, notes = [], []
    s_ok = s_over = s_nf = 0
    overpay_total = under_total = 0.0
    for i, it in enumerate(checked, 1):
        site = _pick_candidate(it)
        warnings = []
        if it.get("qty_restored"): warnings.append("количество восстановлено из суммы")
        if not it.get("cross_ok", True): warnings.append("количество × цена ≠ сумма строки")
        price_inv, price_site = it.get("price"), (site or {}).get("price")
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
        diff_text = (f"{'+' if diff and diff > 0 else ''}{diff} ₽ ({diff_pct}%)"
                     if diff is not None else None)
        items.append({
            "no": i, "flag": flag, "name_invoice": it["name"],
            "article": it.get("article"), "name_site": (site or {}).get("title"),
            "url": (site or {}).get("url"), "found_by_name": it.get("found_by_name", False),
            "price_invoice": price_inv, "price_site": price_site,
            "diff": diff, "diff_pct": diff_pct, "diff_text": diff_text,
            "stock": (site or {}).get("stock"), "status": status, "warnings": warnings,
        })
        if site and (site.get("stock") or "").isdigit():
            try:
                if int(site["stock"]) < (it.get("qty") or 0):
                    notes.append(f"Позиция {i}: остаток {site['stock']} шт меньше "
                                 f"количества в счёте — перепроверьте наличие")
            except ValueError:
                pass
    if not any("сайт" in n for n in notes) and all(it.get("search", {}).get("site_ok") is False for it in checked):
        notes.append("Сайт был недоступен — цены не проверены, отчёт неполный")
    return {
        "invoice": {"number": None, "items": len(items), "vat_note": None},
        "checked_at": now.strftime("%d.%m.%Y %H:%M (Красноярск)"),
        "region": "Красноярск (www.virage24.ru)",
        "summary": {"ok": s_ok, "over": s_over, "not_found": s_nf,
                    "overpay_total": round(overpay_total, 2),
                    "under_total": round(under_total, 2)},
        "items": items, "notes": notes,
    }


def _pick_candidate(it: dict):
    """Выбор кандидата: точное совпадение артикула, иначе — по названию."""
    res = it.get("search") or {}
    art = (it.get("article") or "").lower().replace(" ", "").replace("-", "")
    for c in res.get("candidates", []):
        c_title = (c.get("title") or "").lower()
        if art and art in re.sub(r"[\s-]", "", c_title):
            return c
    for c in res.get("candidates", []):
        # грубое совпадение по названию — TODO: заменить на LLM-сопоставление
        words = [w for w in re.split(r"[\s,.]+", it["name"].lower()) if len(w) > 3]
        if words and sum(w in c_title for w in words) / len(words) > 0.7:
            it["found_by_name"] = True
            return c
    return None


import re  # noqa: E402


def build_xlsx(checked: List[dict], out_dir: Path) -> Path:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    rep = build_report(checked)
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
