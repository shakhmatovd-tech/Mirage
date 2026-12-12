"""Парсинг счёта (PDF/Excel) -> список позиций + метаданные (номер, НДС)."""
from pathlib import Path
from typing import List
import re

SCHEMA = {
    "name": str, "article": str | None, "qty": float | None,
    "unit": str | None, "price": float | None, "sum": float | None,
    "qty_restored": bool, "ambiguous": bool,
}


def parse_invoice(path) -> List[dict]:
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xls"):
        return _parse_excel(path)
    return _parse_pdf(path)


def invoice_meta(path) -> dict:
    """Номер счёта и ставка НДС из шапки файла.

    Ошибки распознавания не критичны: поля остаются None, фронтенд покажет
    «уточняется».
    """
    path = Path(path)
    number, vat = None, None
    try:
        if path.suffix.lower() in (".xlsx", ".xls"):
            import openpyxl
            ws = openpyxl.load_workbook(path, data_only=True).active
            texts = []
            for row in ws.iter_rows(min_row=1, max_row=30, max_col=15, values_only=True):
                texts.extend(str(c) for c in row if c is not None)
            blob = "\n".join(texts)
        else:
            import pdfplumber
            with pdfplumber.open(path) as pdf:
                blob = "\n".join((p.extract_text() or "") for p in pdf.pages[:2])
        m = re.search(r"(?:сч[её]т|счет)\D{0,30}?№\s*([A-Za-zА-Яа-я0-9\-\/_.]+)",
                      blob, re.I | re.S)
        if m: number = m.group(1).strip(" .,;:")
        m2 = re.search(r"НДС\s*(\d{1,2}(?:[.,]\d)?)\s*%", blob, re.I)
        if m2:
            vat = f"НДС {m2.group(1).replace(',', '.')}%"
        elif re.search(r"без\s*НДС", blob, re.I):
            vat = "без НДС"
    except Exception:
        pass
    return {"number": number, "vat_note": vat}


def _norm_header(h: str) -> str:
    h = (h or "").strip().lower()
    if "наименован" in h: return "name"
    if "артикул" in h or "арт." in h: return "article"
    if "кол" in h: return "qty"
    if "ед" in h: return "unit"
    if "цена" in h: return "price"
    if "сумма" in h: return "sum"
    return h


def _parse_excel(path: Path) -> List[dict]:
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    # ищем шапку
    header_idx, header = None, {}
    for i, row in enumerate(rows):
        norm = [_norm_header(c) for c in row if c is not None]
        if any(n == "name" for n in norm) and any(n == "price" for n in norm):
            header_idx = i
            header = {_norm_header(c): j for j, c in enumerate(row) if c is not None}
            break
    if header_idx is None:
        raise ValueError("Не нашёл шапку таблицы (наименование/цена) — проверьте файл")
    items = []
    for row in rows[header_idx + 1:]:
        get = lambda k: row[header[k]] if k in header and header[k] < len(row) else None
        name = get("name")
        if not name or str(name).strip() in ("Итого", "Всего", ""): continue
        if str(get("article") or "").strip().lower() in ("артикул", None): pass
        items.append(_make_item(name, get("article"), get("qty"),
                                get("unit"), get("price"), get("sum")))
    return items


def _parse_pdf(path: Path) -> List[dict]:
    import pdfplumber, re
    items = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            for tbl in page.extract_tables():
                for row in tbl:
                    if not row: continue
                    joined = " | ".join(filter(None, [str(c) if c else "" for c in row]))
                    m = re.search(
                        r"([0-9]+(?:[.,][0-9]+)?)\s*\|\s*(\S.*?)\s*\|.*?"
                        r"([0-9]+(?:[.,][0-9]+)?)\s*\|\s*([0-9]+(?:[.,][0-9]+)?)\s*$",
                        joined)
                    # TODO: подогнать регулярку под реальные счета 1С (колонки, перенос строк)
                    if m and not any(w in joined.lower() for w in ("итого", "всего")):
                        items.append(_make_item(m.group(2), _article_from(joined),
                                                _num(m.group(1)), None, None, _num(m.group(4))))
    return items


def _article_from(joined: str):
    import re
    m = re.search(r"(?:арт\.?:?\s*)?([A-ZА-Я0-9][0-9A-ZА-Я-]{3,})", joined)
    return m.group(1) if m else None


def _num(s):
    try:
        return float(str(s).replace(" ", "").replace(",", "."))
    except Exception:
        return None


def _make_item(name, article, qty, unit, price, total) -> dict:
    qty, price, total = _num(qty), _num(price), _num(total)
    qty_restored = False
    if qty is None and price and total:
        qty = round(total / price, 4); qty_restored = True
    cross_ok = qty is not None and price is not None and total is not None and \
               abs(qty * price - total) < 0.05
    return {
        "name": str(name).strip(), "article": str(article).strip() if article else None,
        "qty": qty, "unit": str(unit).strip() if unit else None,
        "price": price, "sum": total,
        "qty_restored": qty_restored, "cross_ok": cross_ok, "ambiguous": False,
    }
