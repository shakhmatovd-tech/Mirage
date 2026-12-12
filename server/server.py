"""Бэкенд мини-приложения «Сверка счетов — Вираж Красноярск».

Запуск:
    pip install -r server/requirements.txt
    uvicorn --app-dir server server:app --host 127.0.0.1 --port 8000

Раздаёт фронтенд (index.html, app.js, styles.css) и API:
  POST /api/auth        — обмен initData на JWT
  POST /api/reconcile   — приём файла счёта, запуск сверки
  GET  /api/status/{id} — статус сверки и готовый отчёт (JSON)
  POST /api/reconcile/{id}/items/{no}/retry — уточнение позиции по коду
  GET  /files/{id}.xlsx — полная таблица для скачивания

Хостинг: только HTTPS (требование MAX), домен <= 1024 символов.
"""
import os, uuid, hmac, hashlib, json, time, re, secrets
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qsl

from fastapi import FastAPI, UploadFile, File, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
import jwt  # PyJWT

from agent import build_invoice_report, check_invoice
from max_bot import attach_chat_webhook
from report import PriceCheckError
from site_checker import find_product_by_code

BOT_TOKEN = os.environ.get("MAX_BOT_TOKEN", "")
JWT_SECRET = os.environ.get("JWT_SECRET", secrets.token_hex(32))
FILES_DIR = Path("generated"); FILES_DIR.mkdir(exist_ok=True)

app = FastAPI(title="Virage Reconcile Mini App")
# Фронтенд может лежать на другом домене (например, GitHub Pages) — разрешаем CORS.
# Открыто специально: приложение публичное, авторизация и так через JWT.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
JOBS: dict = {}  # В памяти: публичный статус и данные для повторной сверки строки.


class RetryItemRequest(BaseModel):
    code: str


def _validate_init_data(init_data: str) -> dict:
    """Проверка URL-кодированных параметров запуска MAX."""
    if not init_data:
        return {"user_id": 0, "guest": True}
    if not BOT_TOKEN:
        raise HTTPException(503, "Авторизация MAX не настроена")

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise HTTPException(401, "Некорректные данные запуска MAX") from exc
    params = dict(pairs)
    if len(params) != len(pairs):
        raise HTTPException(401, "Параметры запуска MAX повторяются")
    received_hash = params.pop("hash", "")
    if not re.fullmatch(r"[a-f0-9]{64}", received_hash):
        raise HTTPException(401, "Некорректная подпись initData")

    data_check = "\n".join(f"{key}={value}" for key, value in sorted(params.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(401, "Подпись initData не совпала")

    try:
        user_id = json.loads(params["user"])["id"]
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Некорректные данные пользователя MAX") from exc
    if type(user_id) is not int or user_id <= 0:
        raise HTTPException(401, "Некорректный ID пользователя MAX")
    return {"user_id": user_id, "guest": False}


@app.post("/api/auth")
async def auth(req: Request):
    body = await req.json()
    user = _validate_init_data(body.get("init_data", ""))
    token = jwt.encode(
        {"sub": str(user["user_id"]), "guest": user["guest"], "iat": int(time.time()),
         "jti": uuid.uuid4().hex},
        JWT_SECRET, algorithm="HS256")
    return {"token": token}


def _verify(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Нет токена")
    try:
        jwt.decode(auth[7:], JWT_SECRET, algorithms=["HS256"])
    except jwt.InvalidTokenError as exc:
        raise HTTPException(401, "Токен недействителен") from exc
    return hashlib.sha256(auth[7:].encode()).digest()


@app.post("/api/reconcile")
async def reconcile(request: Request, file: UploadFile = File(...)):
    owner = _verify(request)
    name = Path((file.filename or "invoice.pdf").replace("\\", "/")).name
    if not name.lower().endswith((".pdf", ".xlsx", ".xls")):
        raise HTTPException(400, "Нужен файл PDF или Excel")
    job_id = uuid.uuid4().hex[:12]
    path = FILES_DIR / f"{job_id}_{name}"
    with open(path, "wb") as f:
        f.write(await file.read())
    job = {"owner": owner, "lock": Lock(),
           "status": {"state": "running", "progress": "Счёт принят, разбираем…"}}
    JOBS[job_id] = job
    Thread(target=_run_job, args=(job, path), daemon=True).start()
    return {"id": job_id}


def _run_job(job: dict, path: Path):
    try:
        job["status"]["progress"] = "Читаем счёт…"
        checked, meta = check_invoice(path, progress=lambda p: job["status"].__setitem__("progress", p))
        job["status"]["progress"] = "Формируем отчёт…"
        report = build_invoice_report(checked, meta)
        job.update(checked=checked, meta=meta, status={"state": "done", "report": report})
    except Exception as e:  # noqa
        job["status"] = {"state": "error", "error": str(e)[:300]}


@app.get("/api/status/{job_id}")
async def status(job_id: str, request: Request):
    _verify(request)
    job = JOBS.get(job_id)
    return job["status"] if job else {"state": "error", "error": "Задача не найдена"}


@app.post("/api/reconcile/{job_id}/items/{item_no}/retry")
def retry_item(job_id: str, item_no: int, correction: RetryItemRequest, request: Request):
    owner = _verify(request)
    job = JOBS.get(job_id)
    if not job or not hmac.compare_digest(job["owner"], owner):
        raise HTTPException(404, "Отчёт недоступен. Загрузите счёт заново.")
    return correct_item(job, item_no, correction.code)


def correct_item(job: dict, item_no: int, code: str):
    code = code.strip()
    if not re.fullmatch(r"[0-9]{1,20}", code):
        raise HTTPException(400, "Введите числовой код товара с сайта «Виража».")

    with job["lock"]:
        status = job["status"]
        if status["state"] != "done":
            raise HTTPException(409, "Дождитесь завершения сверки.")
        if not 1 <= item_no <= len(job["checked"]):
            raise HTTPException(404, "Позиция не найдена в счёте.")
        index = item_no - 1
        if status["report"]["items"][index]["url"]:
            raise HTTPException(409, "Для этой позиции уже найдена карточка.")

        checked = [item.copy() for item in job["checked"]]
        item = checked[index]
        try:
            item["manual_candidate"] = find_product_by_code(code, item)
        except ConnectionError as exc:
            raise HTTPException(503, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            report = build_invoice_report(checked, job["meta"])
        except PriceCheckError as exc:
            raise HTTPException(422, str(exc)) from exc
        job.update(checked=checked, status={"state": "done", "report": report})
    return report


attach_chat_webhook(app, BOT_TOKEN, correct_item)


@app.get("/generated/{fname}")
@app.get("/files/{fname}")
async def files(fname: str):
    if not re.fullmatch(r"svodka_[a-f0-9]{32}\.xlsx", fname):
        raise HTTPException(404)
    path = FILES_DIR / fname
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, filename=fname)


FRONTEND_DIR = Path(__file__).resolve().parent.parent


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def index():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.api_route("/{asset}", methods=["GET", "HEAD"], include_in_schema=False)
async def frontend_asset(asset: str):
    if asset not in {"index.html", "app.js", "styles.css"}:
        raise HTTPException(404)
    return FileResponse(FRONTEND_DIR / asset)
