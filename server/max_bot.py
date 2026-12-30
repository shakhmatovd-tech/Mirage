"""Приём счетов и повторная сверка позиций в личном чате MAX."""
import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import hmac
import logging
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
import time
from urllib.parse import quote, urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import requests
from fastapi import HTTPException, Request

from agent import build_invoice_report, check_invoice

API = "https://platform-api2.max.ru"
PUBLIC_ORIGIN = os.environ.get("MIRAGE_PUBLIC_ORIGIN", "https://mirage.e5k.ru").rstrip("/")
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
WEBHOOK = "/api/max/webhook"
EVENT_TYPES = ["message_created", "message_callback", "bot_started"]
FILE_LIMIT = 25 * 1024 * 1024
REPORT_TTL = 24 * 60 * 60
MAX_REPORTS = 256
LOGGER = logging.getLogger(__name__)
REPORT_ID = r"[a-f0-9]{12}"
HELP = "Прикрепите счёт в PDF или XLSX. Я сверю цены с «Виражом» в Красноярске и пришлю отчёт Excel."
PAGE_SIZE = 5
CATEGORIES = (
    ("over", "Дороже в счёте", "❌"),
    ("missing", "Не найдено на сайте", "🔎"),
    ("unverified", "Не подтверждено", "⚠️"),
    ("ok", "Совпали или дешевле", "✅"),
)
CATEGORY_NAMES = {key: title for key, title, _ in CATEGORIES}


def button(text, payload):
    return {"type": "callback", "text": text, "payload": payload}


def nav(ref, action):
    return f"mirage:nav:{ref}:{action}"


def home_button():
    return [button("🏠 Главное меню", "mirage:menu:home")]


def category_key(row):
    diff = row.get("diff")
    if diff is None:
        return "unverified" if row.get("url") or row.get("match_incomplete") else "missing"
    return "over" if diff > 0 else "ok"


def report_menu(ref, report):
    counts = {key: 0 for key in CATEGORY_NAMES}
    for row in report["items"]:
        counts[category_key(row)] += 1
    return [[button(f"{icon} {title} ({counts[key]})", nav(ref, f"list:{key}:1"))]
            for key, title, icon in CATEGORIES] + [
        [button("📥 Получить Excel", nav(ref, "excel"))],
        [button("📎 Проверить новый счёт", "mirage:menu:new")],
        home_button(),
    ]


def category_page(ref, report, key, page):
    rows = [row for row in report["items"] if category_key(row) == key]
    total = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total))
    subset = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    lines = [f"{CATEGORY_NAMES[key]} ({len(rows)}) · стр. {page}/{total}", ""]
    lines.extend(position_label(row) for row in subset)
    if subset:
        lines.extend(("", "Выберите номер позиции."))
    else:
        lines.append("В этом разделе нет позиций.")
    buttons = [[button(str(row["no"]), nav(ref, f"row:{key}:{page}:{row['no']}"))
                for row in subset]] if subset else []
    paging = []
    if page > 1:
        paging.append(button("◀️ Пред.", nav(ref, f"list:{key}:{page - 1}")))
    if page < total:
        paging.append(button("След. ▶️", nav(ref, f"list:{key}:{page + 1}")))
    if paging:
        buttons.append(paging)
    buttons.extend([[button("⬅️ Назад к отчёту", nav(ref, "summary"))], home_button()])
    return "\n".join(lines), buttons


def virage_link(url):
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == "www.virage24.ru"
            and len(url) <= 2048)



def webhook_secret(token):
    return hmac.new(token.encode(), b"mirage-max-webhook-v1", hashlib.sha256).hexdigest()


class MaxError(RuntimeError):
    def __init__(self, status, code=""):
        self.status = status
        self.code = code
        super().__init__(f"MAX API: HTTP {status}, код {code or 'не указан'}")


def api_result(response):
    try:
        data = response.json()
    except ValueError:
        raise MaxError(response.status_code) from None
    if not isinstance(data, dict):
        raise MaxError(response.status_code)
    if not 200 <= response.status_code < 300 or data.get("success") is False:
        code = str(data.get("code", ""))
        raise MaxError(response.status_code, code if re.fullmatch(r"[a-z0-9._-]{1,80}", code) else "")
    return data


def media_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password or
            not any(host == domain or host.endswith("." + domain)
                    for domain in ("max.ru", "oneme.ru", "okcdn.ru")) or
            parsed.port not in (443, None)):
        raise ValueError("MAX не предоставил поддерживаемую ссылку на файл.")
    return url


class MaxApi:
    def __init__(self, token):
        self.headers = {"Authorization": token}
        self.verify = os.environ.get("MAX_CA_BUNDLE") or True

    def request(self, method, path, **kwargs):
        return api_result(requests.request(
            method, API + path, headers=self.headers, timeout=(5, 25),
            allow_redirects=False, verify=self.verify, **kwargs,
        ))

    def send(self, user_id, text, *, buttons=(), file_token=None, reply_to=None):
        body = {"text": text}
        attachments = []
        if file_token:
            attachments.append({"type": "file", "payload": {"token": file_token}})
        if buttons:
            attachments.append({"type": "inline_keyboard", "payload": {"buttons": buttons}})
        if attachments:
            body["attachments"] = attachments
        if reply_to:
            body["link"] = {"type": "reply", "mid": reply_to}
        for delay in (0, 1, 2, 4, 8):
            if delay:
                time.sleep(delay)
            try:
                return self.request("POST", "/messages", params={
                    "user_id": user_id, "disable_link_preview": "true",
                }, json=body)
            except MaxError as exc:
                if exc.code != "attachment.not.ready" or delay == 8:
                    raise

    def upload(self, path, filename):
        target = self.request("POST", "/uploads", params={"type": "file"})
        with path.open("rb") as stream:
            response = requests.post(
                media_url(target["url"]), files={"data": (filename, stream, XLSX_MIME)},
                timeout=(5, 40), allow_redirects=False, verify=self.verify,
            )
        token = api_result(response).get("token") or target.get("token")
        if not isinstance(token, str) or not token:
            raise MaxError(response.status_code, "upload.token.missing")
        return token


@dataclass
class ChatReport:
    owner: int
    job: dict
    created: float = field(default_factory=time.monotonic)
    prompts: OrderedDict = field(default_factory=OrderedDict)
    delivery_lock: Lock = field(default_factory=Lock)


def money(amount):
    if amount is None:
        return "—"
    return f"{amount:,.2f} ₽".replace(",", " ").replace(".", ",")


def position_label(row):
    name = " ".join(row["name_invoice"].split())
    if len(name) > 180:
        name = name[:179] + "…"
    return f"№{row['no']} · {name}"


def report_sections(items):
    expensive, missing, unverified = [], [], []
    for row in items:
        diff = row.get("diff")
        if diff is None:
            if row.get("url") or row.get("match_incomplete"):
                unverified.append(position_label(row))
            else:
                missing.append(position_label(row))
        elif diff > 0:
            line_diff = row.get("line_diff")
            total = (f"переплата за строку {money(line_diff)}" if line_diff is not None
                     else "переплата за строку не рассчитана")
            expensive.append(
                f"{position_label(row)}\n"
                f"За единицу: в счёте {money(row['price_invoice'])}, "
                f"на сайте {money(row['price_site'])}. Дороже на {money(diff)}, {total}."
            )
    return [(title, entries) for title, entries in (
        ("Дороже в счёте", expensive),
        ("Не найдено на сайте", missing),
        ("Не подтверждено", unverified),
    ) if entries]


def fits_message(text):
    # Запас для сообщения об ошибке отправки Excel и перевода строки.
    return len(text.encode("utf-16-le")) // 2 <= 3800


def report_pages(header, sections, details, invoice_heading):
    # В первом сообщении виден хотя бы один результат из каждого непустого раздела.
    counts = [1] * len(sections)
    more = "Продолжение списков — в следующих сообщениях."

    def first_page():
        lines = list(header)
        for (title, entries), count in zip(sections, counts):
            lines.extend(("", title, *entries[:count]))
        if any(count < len(entries) for (_, entries), count in zip(sections, counts)):
            lines.extend(("", more))
        return "\n".join(lines + [""] + details).rstrip()

    for index, (_, entries) in enumerate(sections):
        while counts[index] < len(entries):
            counts[index] += 1
            if not fits_message(first_page()):
                counts[index] -= 1
                break

    yield first_page()
    for (title, entries), count in zip(sections, counts):
        if count == len(entries):
            continue
        heading = f"{invoice_heading}\n{title} · продолжение"
        page = [heading]
        for entry in entries[count:]:
            if not fits_message("\n".join(page + [entry])):
                yield "\n".join(page)
                page = [heading]
            page.append(entry)
        yield "\n".join(page)


def download(url, path):
    with requests.get(
        media_url(url), stream=True, timeout=(5, 20),
        allow_redirects=False, verify=os.environ.get("MAX_CA_BUNDLE") or True,
    ) as response:
        if response.status_code != 200:
            raise OSError("MAX не выдал файл")
        count = 0
        with path.open("wb") as stream:
            for chunk in response.iter_content(64 * 1024):
                count += len(chunk)
                if count > FILE_LIMIT:
                    raise ValueError("Файл больше 25 МБ. Отправьте счёт меньшего размера.")
                stream.write(chunk)


def invoice_suffix(path):
    with path.open("rb") as stream:
        header = stream.read(1024)
    if b"%PDF-" in header:
        return ".pdf"
    if header.startswith(b"PK\x03\x04"):
        try:
            with ZipFile(path) as workbook:
                workbook.getinfo("[Content_Types].xml")
                workbook.getinfo("xl/workbook.xml")
            return ".xlsx"
        except (BadZipFile, KeyError):
            pass
    raise ValueError("Полученный файл не распознан как PDF или XLSX.")


class ChatReconciler:
    def __init__(self, api, correct_item):
        self.api = api
        self.correct_item = correct_item
        self.reports = OrderedDict()
        self.seen = OrderedDict()
        self.pending = OrderedDict()
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="max-chat")
        self.slots = BoundedSemaphore(32)

    def dispatch(self, event):
        kind = event.get("update_type")
        message = event.get("message") or {}
        body = message.get("body") or {}
        callback = event.get("callback") or {}
        if kind == "message_created":
            if (message.get("recipient") or {}).get("chat_type") != "dialog":
                return
            user = message.get("sender") or {}
            key = body.get("mid")
        elif kind == "message_callback":
            if (message.get("recipient") or {}).get("chat_type") != "dialog":
                return
            user = callback.get("user") or {}
            key = callback.get("callback_id")
        elif kind == "bot_started":
            user = event.get("user") or {}
            key = (user.get("user_id"), event.get("timestamp"))
        else:
            return

        user_id = user.get("user_id")
        if type(user_id) is not int or user_id <= 0 or user.get("is_bot") or not key:
            return
        key = (kind, key)
        with self.lock:
            if key in self.seen:
                return
            if not self.slots.acquire(blocking=False):
                raise HTTPException(503, "Очередь сверки заполнена.")
            self.seen[key] = None
            if len(self.seen) > 4000:
                self.seen.popitem(last=False)
        try:
            self.pool.submit(self.handle, user_id, kind, event)
        except RuntimeError as exc:
            with self.lock:
                self.seen.pop(key, None)
            self.slots.release()
            raise HTTPException(503, "Сервис останавливается.") from exc

    def handle(self, user_id, kind, event):
        try:
            if kind == "bot_started":
                self.home(user_id)
            elif kind == "message_callback":
                self.callback(user_id, event["callback"])
            else:
                self.message(user_id, event["message"])
        except HTTPException as exc:
            self.send_error(user_id, str(exc.detail))
        except ValueError as exc:
            self.send_error(user_id, str(exc))
        except Exception as exc:
            # Исключения сетевой библиотеки могут содержать подписанные ссылки MAX.
            LOGGER.warning("Обработка сообщения MAX завершилась ошибкой (%s)", type(exc).__name__)
            self.send_error(user_id, "Не удалось выполнить операцию. Попробуйте ещё раз.")
        finally:
            self.slots.release()

    def send_error(self, user_id, text):
        try:
            self.api.send(user_id, text[:400])
        except (requests.RequestException, MaxError):
            LOGGER.warning("Не удалось отправить сообщение об ошибке в MAX")

    def get_report(self, user_id, ref):
        with self.lock:
            report = self.reports.get(ref)
            if report and time.monotonic() - report.created >= REPORT_TTL:
                del self.reports[ref]
                report = None
        if not report or report.owner != user_id:
            raise ValueError("Эта сверка недоступна для уточнения. Пришлите счёт заново.")
        return report

    def clear_pending(self, user_id):
        with self.lock:
            self.pending.pop(user_id, None)

    def home(self, user_id):
        self.clear_pending(user_id)
        self.api.send(user_id, "Mirage 01 · Сверка счетов\nВыберите действие.", buttons=[
            [button("📎 Проверить счёт", "mirage:menu:new")],
            [button("📋 Последняя сверка", "mirage:menu:last")],
        ])

    def latest(self, user_id):
        now = time.monotonic()
        with self.lock:
            return next((ref for ref, record in reversed(self.reports.items())
                         if record.owner == user_id and now - record.created < REPORT_TTL), None)

    def show_upload(self, user_id):
        self.clear_pending(user_id)
        self.api.send(user_id, HELP, buttons=[home_button()])

    def summary_view(self, user_id, ref):
        record = self.get_report(user_id, ref)
        with record.delivery_lock:
            report = record.job["status"]["report"]
            self.api.send(user_id, self.summary_text(ref, report),
                          buttons=report_menu(ref, report))

    @staticmethod
    def summary_text(ref, report, prefix=""):
        totals = report["summary"]
        number = str(report["invoice"]["number"] or "без номера")
        lines = [
            f"Счёт {number[:100]} · сверка {ref}",
            f"Позиций {len(report['items'])}. Совпали или дешевле {totals['ok']}, дороже {totals['over']}.",
            f"Не найдено {totals['not_found']}, не подтверждено {totals['unverified']}.",
            f"Общая переплата {money(totals['overpay_total'])}.",
        ]
        if prefix:
            lines.insert(0, prefix + "\n")
        if report["notes"]:
            lines.append("Примечание · " + report["notes"][0][:240])
        lines.append("\nВыберите раздел отчёта.")
        return "\n".join(lines)

    def show_category(self, user_id, ref, key, page):
        record = self.get_report(user_id, ref)
        with record.delivery_lock:
            text, buttons = category_page(ref, record.job["status"]["report"], key, page)
            self.api.send(user_id, text, buttons=buttons)

    def show_position(self, user_id, ref, key, page, no):
        record = self.get_report(user_id, ref)
        with record.delivery_lock:
            row = next((r for r in record.job["status"]["report"]["items"] if r["no"] == no), None)
            if row is None:
                raise ValueError("Позиция отсутствует в счёте.")
            qty = row.get("qty_invoice")
            sufficient = row.get("stock_sufficient")
            stock_icon = "🟢 " if sufficient is True else "🔴 " if sufficient is False else ""
            text = "\n".join([
                position_label(row),
                "",
                f"Требуется по счёту: {qty if qty is not None else '—'} {row.get('unit_invoice') or ''}",
                f"Цена в счёте: {money(row.get('price_invoice'))}",
                f"Цена на сайте: {money(row.get('price_site'))}",
                f"Разница за единицу: {row.get('diff_text') or '—'}",
                f"Разница за строку: {money(row.get('line_diff'))}",
                f"{stock_icon}В наличии: {row.get('stock') or '—'}",
                "",
                str(row.get("status") or "")[:1200],
            ])
            buttons = []
            if virage_link(row.get("url")):
                buttons.append([{"type": "link", "text": "Открыть товар на сайте", "url": row["url"]}])
            if not row.get("url"):
                buttons.append([button("Уточнить код товара", nav(ref, f"code:{key}:{page}:{no}"))])
            buttons.extend([[button("⬅️ Назад к списку", nav(ref, f"list:{key}:{page}"))], home_button()])
            self.api.send(user_id, text, buttons=buttons)

    def callback(self, user_id, callback):
        payload = callback.get("payload") or ""
        if not isinstance(payload, str) or not payload.startswith("mirage:"):
            return
        self.api.request("POST", "/answers", params={"callback_id": callback["callback_id"]},
                         json={"notification": "Открываю…"})
        if payload == "mirage:menu:home":
            self.home(user_id)
            return
        self.clear_pending(user_id)
        if payload == "mirage:menu:new":
            self.show_upload(user_id)
            return
        if payload == "mirage:menu:last":
            ref = self.latest(user_id)
            if ref:
                self.summary_view(user_id, ref)
            else:
                self.api.send(user_id, "Сохранённых сверок нет. Прикрепите новый счёт.",
                              buttons=[[button("📎 Проверить счёт", "mirage:menu:new")], home_button()])
            return
        # Старые кнопки уточнения в ранее отправленных отчётах остаются рабочими.
        old = re.fullmatch(rf"mirage:({REPORT_ID}):([1-9][0-9]{{0,8}})", payload)
        if old:
            self.prompt(user_id, old[1], int(old[2]), "missing", 1)
            return
        match = re.fullmatch(rf"mirage:nav:({REPORT_ID}):(summary|excel|list|row|code)(?::(over|missing|unverified|ok):([1-9][0-9]{{0,8}})(?::([1-9][0-9]{{0,8}}))?)?", payload)
        if not match:
            return
        ref, action, key, page, no = match.groups()
        if action in ("summary", "excel") and key is None:
            if action == "summary":
                self.summary_view(user_id, ref)
            else:
                record = self.get_report(user_id, ref)
                with record.delivery_lock:
                    self.send_report(record, ref, record.job["status"]["report"])
        elif action == "list" and key and not no:
            self.show_category(user_id, ref, key, int(page))
        elif action in ("row", "code") and key and no:
            if action == "row":
                self.show_position(user_id, ref, key, int(page), int(no))
            else:
                self.prompt(user_id, ref, int(no), key, int(page))

    def message(self, user_id, message):
        body = message["body"]
        files = [entry for entry in body.get("attachments") or []
                 if entry.get("type") == "file"]
        if files:
            if len(files) != 1:
                raise ValueError("Пришлите по одному счёту в сообщении.")
            self.clear_pending(user_id)
            self.reconcile(user_id, files[0], body["mid"])
            return
        text = (body.get("text") or "").strip()
        if text.lower() in ("/start", "/menu", "/меню", "главное меню"):
            self.home(user_id)
            return
        match = re.fullmatch(rf"/код\s+({REPORT_ID})\s+([1-9][0-9]{{0,8}})\s+([0-9]{{1,20}})", text, re.I)
        if match:
            ref, no, code = match.groups()
            self.clear_pending(user_id)
            self.retry(user_id, ref.lower(), int(no), code)
            return
        download_command = re.fullmatch(rf"/отчёт\s+({REPORT_ID})", text, re.I)
        if download_command:
            self.clear_pending(user_id)
            ref = download_command[1].lower()
            record = self.get_report(user_id, ref)
            with record.delivery_lock:
                report = record.job["status"]["report"]
                self.send_report(record, ref, report)
            return
        link = message.get("link") or {}
        if re.fullmatch(r"[0-9]{1,20}", text) and link.get("type") == "reply":
            mid = (link.get("message") or {}).get("mid")
            with self.lock:
                target = next(((ref, entry.prompts[mid]) for ref, entry in self.reports.items()
                               if entry.owner == user_id and mid in entry.prompts), None)
            if target:
                self.clear_pending(user_id)
                self.retry(user_id, *target, text)
                return
        if re.fullmatch(r"[0-9]{1,20}", text):
            with self.lock:
                target = self.pending.pop(user_id, None)
            if target:
                try:
                    self.retry(user_id, *target, text)
                except (ValueError, HTTPException):
                    # Сохранить возможность ввести правильный код после ошибки.
                    with self.lock:
                        self.pending.setdefault(user_id, target)
                    raise
                return
        if text.startswith("/код"):
            self.api.send(user_id, "Введите /код, номер сверки, номер позиции и код товара через пробел.")
        else:
            self.home(user_id)

    def reconcile(self, user_id, attachment, mid):
        payload = attachment.get("payload") or {}
        size = payload.get("size") or attachment.get("size")
        if isinstance(size, int) and size > FILE_LIMIT:
            raise ValueError("Файл больше 25 МБ. Отправьте счёт меньшего размера.")
        url = media_url(payload.get("url") or attachment.get("url") or "")
        self.api.send(user_id, "Счёт принят. Сверяю цены с сайтом «Виража»…", reply_to=mid)
        with TemporaryDirectory(prefix="mirage-max-") as directory:
            received = Path(directory) / "attachment"
            download(url, received)
            path = received.rename(received.with_suffix(invoice_suffix(received)))
            checked, meta = check_invoice(path)
        report = build_invoice_report(checked, meta)
        ref = uuid4().hex[:12]
        record = ChatReport(user_id, {"lock": Lock(), "checked": checked, "meta": meta,
                                      "status": {"state": "done", "report": report}})
        with self.lock:
            self.reports[ref] = record
            if len(self.reports) > MAX_REPORTS:
                self.reports.popitem(last=False)
        with record.delivery_lock:
            self.send_report(record, ref, report, reply_to=mid)

    def prompt(self, user_id, ref, no, key, page):
        record = self.get_report(user_id, ref)
        with record.delivery_lock:
            items = record.job["status"]["report"]["items"]
            row = next((r for r in items if r["no"] == no), None)
            if not row or row.get("url"):
                raise ValueError("Эта позиция уже уточнена или отсутствует в счёте.")
            term = quote(row["name_invoice"], safe="")
            buttons = [[{"type": "link", "text": "Искать на сайте",
                         "url": "https://www.virage24.ru/search?term=" + term}]] if len(term) < 1900 else []
            buttons.extend([[button("⬅️ Назад к позиции", nav(ref, f"row:{key}:{page}:{no}"))], home_button()])
            sent = self.api.send(
                user_id,
                f"Позиция №{no} · {row['name_invoice'][:200]}\n"
                "Отправьте следующим сообщением цифровой код товара с сайта «Виража».",
                buttons=buttons,
            )
            mid = sent["message"]["body"]["mid"]
            with self.lock:
                record.prompts[mid] = no
                if len(record.prompts) > 32:
                    record.prompts.popitem(last=False)
                self.pending[user_id] = (ref, no)
                self.pending.move_to_end(user_id)
                if len(self.pending) > MAX_REPORTS:
                    self.pending.popitem(last=False)

    def retry(self, user_id, ref, no, code):
        record = self.get_report(user_id, ref)
        with record.delivery_lock:
            report = self.correct_item(record.job, no, code)
            row = report["items"][no - 1]
            text = (f"Позиция №{no} · {row['name_invoice'][:180]}\n"
                    f"В счёте {money(row['price_invoice'])}, на сайте {money(row['price_site'])}.\n"
                    f"Разница за единицу {row['diff_text']}.\n{row['status']}")
            self.send_report(record, ref, report, prefix=text)

    def send_report(self, record, ref, report, *, prefix="", reply_to=None):
        text = self.summary_text(ref, report, prefix)
        buttons = report_menu(ref, report)
        report_url = report.get("xlsx_url") or ""
        report_path = Path(report_url.lstrip("/"))
        step = "upload"
        try:
            token = self.api.upload(report_path, f"svodka_{ref}.xlsx")
            step = "send"
            self.api.send(record.owner, text, buttons=buttons, file_token=token, reply_to=reply_to)
        except (MaxError, requests.RequestException, OSError, KeyError, ValueError) as exc:
            error = str(exc) if isinstance(exc, MaxError) else type(exc).__name__
            LOGGER.warning("Excel MAX: report=%s step=%s error=%s", ref, step, error)
            if re.fullmatch(r"/generated/svodka_[a-f0-9]{32}\.xlsx", report_url) and report_path.is_file():
                buttons.append([{"type": "link", "text": "Скачать Excel",
                                 "url": PUBLIC_ORIGIN + report_url}])
                text += "\nExcel доступен по кнопке ниже."
            else:
                text += "\nФайл Excel недоступен. Отправьте счёт повторно."
            self.api.send(record.owner, text, buttons=buttons, reply_to=reply_to)


def attach_chat_webhook(app, token, correct_item):
    service = ChatReconciler(MaxApi(token), correct_item) if token else None
    secret = webhook_secret(token) if token else ""

    @app.post(WEBHOOK, include_in_schema=False)
    async def max_webhook(request: Request):
        if not service:
            raise HTTPException(503, "Бот MAX не настроен.")
        supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not hmac.compare_digest(supplied.encode(), secret.encode()):
            raise HTTPException(403)
        try:
            event = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "Некорректное событие MAX.") from exc
        if not isinstance(event, dict):
            raise HTTPException(400)
        service.dispatch(event)
        return {"ok": True}


def register():
    parser = argparse.ArgumentParser(description="Подписать бота Mirage на события MAX")
    parser.add_argument("origin", help="Публичный HTTPS-адрес Mirage, например https://mirage.e5k.ru")
    args = parser.parse_args()
    parsed = urlsplit(args.origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        parser.error("Укажите только публичный HTTPS-адрес Mirage.")
    token = os.environ.get("MAX_BOT_TOKEN")
    if not token:
        parser.exit(1, "MAX_BOT_TOKEN не задан.\n")
    url = args.origin.rstrip("/") + WEBHOOK
    api = MaxApi(token)
    try:
        subscriptions = api.request("GET", "/subscriptions").get("subscriptions", [])
        if any(s.get("url") != url and set(s.get("update_types") or EVENT_TYPES) & set(EVENT_TYPES)
               for s in subscriptions):
            parser.exit(1, "У бота есть другая подписка на сообщения MAX. Проверьте её перед подключением.\n")
        existing = next((s for s in subscriptions if s.get("url") == url), {})
        update_types = sorted(set(EVENT_TYPES) | set(existing.get("update_types") or []))
        api.request("POST", "/subscriptions", json={
            "url": url, "update_types": update_types, "secret": webhook_secret(token),
        })
    except (MaxError, requests.RequestException) as exc:
        detail = str(exc) if isinstance(exc, MaxError) else type(exc).__name__
        parser.exit(1, f"MAX не принял подписку ({detail}).\n")
    print("Подписка MAX активирована.")


if __name__ == "__main__":
    register()
