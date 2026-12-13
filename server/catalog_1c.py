"""Импорт справочника 1С и чтение сопоставлений без сохранения цен."""
import argparse
from contextlib import closing
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

LOGGER = logging.getLogger(__name__)
DEFAULT_PATH = Path.home() / "catalog-1c.sqlite3"
SCHEMA_VERSION = 1


def text(value):
    return " ".join(str(value).split()) if value is not None else ""


def code_key(value):
    return text(value).upper().replace("–", "-").replace("−", "-")


def name_key(value):
    return text(value).casefold().replace("ё", "е")


_UNIT_ALIASES = {
    "шт": {"штука", "штук", "штуки", "уп", "упак", "упаковка", "упаковок", "пач", "пачка", "пачек"},
    "м": {"m", "метр", "метра", "метров", "погм", "мп", "мпог", "пм",
          "погонныйметр", "погонныеметры", "погонныхметров", "метрпогонный"},
    "м2": {"m2", "квм", "квадратныйметр", "квадратныеметры", "квадратныхметров", "метрквадратный"},
    "л": {"l", "литр", "литра", "литры", "литров"},
    "компл": {"комплект"},
    "набор": {"наб"},
    "пар": {"пара", "пары"},
    "рул": {"рулон", "рулоны"},
    "кг": {"килограмм", "килограмма", "килограммов"},
}
_CANONICAL_UNIT = {alias: unit for unit, aliases in _UNIT_ALIASES.items() for alias in aliases}


def unit_key(value):
    normalized = text(value).lower().replace("²", "2").replace("³", "3")
    normalized = re.sub(r"^\(1 (.+)\)$", r"\1", normalized)
    normalized = re.sub(r"[.\s]", "", normalized)
    return _CANONICAL_UNIT.get(normalized, normalized)


@dataclass(frozen=True)
class Product:
    code_1c: str
    virage_code: str
    name: str
    unit: str


@dataclass(frozen=True)
class Lookup:
    product: Product | None = None
    issue: str | None = None


def lookup(db, item):
    internal = code_key(item.get("code_1c"))
    if not internal:
        return Lookup()
    rows = db.execute(
        "SELECT code_1c, virage_code, name, unit FROM products WHERE code_key = ?",
        (internal,),
    )
    products = [Product(*row) for row in rows]
    if not any(product.virage_code for product in products):
        return Lookup()
    unit = unit_key(item.get("unit"))
    if unit:
        compatible = [p for p in products if not p.unit or unit_key(p.unit) == unit]
        if not compatible:
            units = ", ".join(sorted({p.unit for p in products}))
            return Lookup(issue=f"код 1С {internal}: единица в счёте «{item['unit']}», в справочнике «{units}»")
        products = compatible
    exact = [p for p in products if name_key(p.name) == name_key(item["name"])]
    if exact:
        products = exact
    choices = {(p.virage_code, unit_key(p.unit)) for p in products}
    if len(choices) > 1:
        if not any(p.virage_code for p in products):
            return Lookup()
        return Lookup(issue=f"код 1С {internal}: в справочнике несколько вариантов кода или фасовки")
    if products and products[0].virage_code:
        return Lookup(product=products[0])
    return Lookup()


def load_lookups(items):
    path = Path(os.environ.get("MIRAGE_CATALOG_1C") or DEFAULT_PATH)
    if not path.is_file():
        return [Lookup() for _ in items]
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ValueError("неподдерживаемая версия каталога")
            return [lookup(db, item) for item in items]
    except (sqlite3.Error, ValueError):
        LOGGER.exception("Не удалось прочитать справочник 1С")
        return [Lookup() for _ in items]


def read_export(path):
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in wb:
            columns = None
            for row in sheet.values:
                if columns is None:
                    labels = [text(value).casefold() for value in row]
                    internal = next((i for i, label in enumerate(labels) if label == "номенклатура.код"), None)
                    label = next((i for i, value in enumerate(labels)
                                  if "номенклатура.кодвираж" in value and "наименование для печати" in value), None)
                    if internal is not None and label is not None:
                        columns = (internal, label)
                    continue
                internal, info = (text(row[i]) for i in columns)
                if not internal or not info:
                    continue
                raw_code, sep, remainder = info.partition(",")
                fields = remainder.rsplit(",", 3)
                if not sep or len(fields) != 4:
                    raise ValueError(f"Непонятный формат строки для кода 1С {internal}")
                name, _, _, unit = map(text, fields)
                # В коде встречаются неразрывные пробелы между группами цифр.
                code = re.sub(r"\s+", "", raw_code)
                virage = code if re.fullmatch(r"[0-9]{1,20}", code) else ""
                yield internal, virage, name, unit, text(raw_code)
    finally:
        wb.close()


def import_catalog(source, target, excel=None):
    target = target.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        with closing(sqlite3.connect(pending)) as db, db:
            db.executescript(f"""
                PRAGMA user_version = {SCHEMA_VERSION};
                CREATE TABLE products (
                    code_key TEXT NOT NULL, code_1c TEXT NOT NULL,
                    virage_code TEXT NOT NULL, name TEXT NOT NULL, unit TEXT NOT NULL,
                    raw_virage_code TEXT NOT NULL
                );
            """)
            db.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)",
                           ((code_key(row[0]), *row) for row in read_export(source)))
            db.execute("CREATE INDEX products_by_code ON products(code_key)")
            stats = db.execute("""
                SELECT count(*), count(DISTINCT code_key),
                       sum(virage_code != ''), sum(raw_virage_code = ''),
                       sum(virage_code = '' AND raw_virage_code != '')
                FROM products
            """).fetchone()
            if not stats[0] or not stats[2]:
                raise ValueError("В выгрузке не найдены связи между кодами 1С и «Виража».")
            if excel:
                export_xlsx(db, excel)
        pending.replace(target)
        return stats
    finally:
        pending.unlink(missing_ok=True)


def export_xlsx(db, path):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Сопоставление")
    ws.freeze_panes = "C2"
    for column, width in zip("ABCDE", (20, 18, 82, 20, 26)):
        ws.column_dimensions[column].width = width
    ws.append(("Код 1С", "Код «Виража»", "Наименование 1С", "Ед. 1С", "Код в исходной выгрузке"))
    for row in db.execute("SELECT code_1c, virage_code, name, unit, raw_virage_code FROM products"):
        cells = []
        for value in row:
            cell = WriteOnlyCell(ws, value=value)
            cell.data_type = "s"
            cells.append(cell)
        ws.append(cells)
    wb.save(path)


def main():
    parser = argparse.ArgumentParser(description="Собрать справочник кодов 1С для Mirage")
    parser.add_argument("source", type=Path, help="Выгрузка 1С в XLSX")
    parser.add_argument("--db", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--excel", type=Path, help="Дополнительно сохранить таблицу соответствий")
    args = parser.parse_args()
    stats = import_catalog(args.source, args.db, args.excel)
    print("Строк {}, кодов 1С {}, с кодом «Виража» {}, без кода {}, некорректный код {}".format(*stats))


if __name__ == "__main__":
    main()
