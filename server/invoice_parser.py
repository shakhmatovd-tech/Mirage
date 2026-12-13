"""Парсинг счёта (PDF/Excel) -> список позиций + метаданные (номер, НДС)."""
from pathlib import Path
from typing import List
import re

SCHEMA = {
    "name": str, "article": str | None, "code_1c": str | None, "qty": float | None,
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
        m2 = re.search(r"\bНДС\s*[:(]?\s*(\d{1,2}(?:[.,]\d)?)\s*%", blob, re.I)
        if m2:
            vat = f"НДС {m2.group(1).replace(',', '.')}%"
        elif re.search(r"без\s*НДС", blob, re.I):
            vat = "без НДС"
    except Exception:
        pass
    return {"number": number, "vat_note": vat}


_CODE_HEADERS = {"код", "код товара", "код 1с", "код номенклатуры", "номенклатура.код"}


def _norm_header(h: str) -> str:
    h = " ".join(str(h or "").lower().split()).rstrip(".")
    if h in _CODE_HEADERS: return "code_1c"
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
        items.append(_make_item(name, get("article"), get("qty"),
                                get("unit"), get("price"), get("sum"), code_1c=get("code_1c")))
    return items


def _pdf_header_field(cell: str | None) -> str | None:
    label = " ".join((cell or "").lower().split()).rstrip(".")
    if label in _CODE_HEADERS:
        return "code_1c"
    if label.startswith(("наименован", "товар", "номенклатур")):
        return "name"
    if label in ("артикул", "арт"):
        return "article"
    if label in ("количество", "кол-во", "кол"):
        return "qty"
    if label in ("ед", "ед. изм", "единица измерения"):
        return "unit"
    if label in ("цена", "цена за единицу"):
        return "price"
    if label in ("сумма", "стоимость"):
        return "sum"
    return None


def _parse_pdf(path: Path) -> List[dict]:
    import pdfplumber

    items = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                columns = {}
                for row in table:
                    labels = [_pdf_header_field(cell) for cell in row]
                    if "name" in labels and "price" in labels and "sum" in labels:
                        columns = {field: index for index, field in enumerate(labels)
                                   if field and labels.count(field) == 1}
                        if not {"name", "price", "sum"} <= columns.keys():
                            columns = {}
                            continue
                        # В 1С заголовок «Количество» может объединять число и единицу.
                        unit_column = columns.get("qty", -2) + 1
                        if "unit" not in columns and 0 <= unit_column < len(row):
                            if row[unit_column] is None:
                                columns["unit"] = unit_column
                        continue
                    if not columns:
                        continue

                    cells = dict(enumerate(row))
                    name = " ".join((cells.get(columns["name"]) or "").split())
                    if not name or re.match(r"^(?:итого|всего)\b", name, re.I):
                        continue
                    price = cells.get(columns["price"])
                    total = cells.get(columns["sum"])
                    if _num(price) is None and _num(total) is None:
                        continue
                    items.append(_make_item(
                        name, cells.get(columns.get("article")),
                        cells.get(columns.get("qty")), cells.get(columns.get("unit")),
                        price, total, code_1c=cells.get(columns.get("code_1c")),
                    ))
    return items


def _num(s):
    try:
        return float("".join(str(s).split()).replace(",", "."))
    except Exception:
        return None


def _make_item(name, article, qty, unit, price, total, *, code_1c=None) -> dict:
    qty, price, total = _num(qty), _num(price), _num(total)
    qty_restored = False
    if qty is None and price and total:
        qty = round(total / price, 4); qty_restored = True
    cross_ok = qty is not None and price is not None and total is not None and \
               abs(qty * price - total) < 0.05
    if isinstance(code_1c, float) and code_1c.is_integer():
        code_1c = int(code_1c)
    return {
        "name": str(name).strip(), "article": str(article).strip() if article else None,
        "code_1c": str(code_1c).strip() if code_1c is not None else None,
        "qty": qty, "unit": str(unit).strip() if unit else None,
        "price": price, "sum": total,
        "qty_restored": qty_restored, "cross_ok": cross_ok, "ambiguous": False,
    }
