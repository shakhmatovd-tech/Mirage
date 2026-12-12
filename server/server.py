"""Бэкенд мини-приложения «Сверка счетов — Вираж Красноярск».

Запуск:
    pip install -r requirements.txt
    uvicorn server:app --host 0.0.0.0 --port 8000

Раздаёт фронтенд (index.html, app.js, styles.css) и API:
  POST /api/auth        — обмен initData на JWT
  POST /api/reconcile   — приём файла счёта, запуск сверки
  GET  /api/status/{id} — статус сверки и готовый отчёт (JSON)
  GET  /files/{id}.xlsx — полная таблица для скачивания

Хостинг: только HTTPS (требование MAX), домен <= 1024 символов.
"""
import os, uuid, hmac, hashlib, json, time, base64, secrets
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, UploadFile, File, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
import jwt  # PyJWT

from agent import reconcile_invoice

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
JOBS: dict = {}          # id -> {"state", "progress", "report", "error"}
UPLOADS: dict = {}       # id -> путь к файлу счёта


def _validate_init_data(init_data: str) -> dict:
    """Проверка подписи initData на бэкенде (обязательна по документации MAX).

    Алгоритм: secret = HMAC_SHA256(key="WebAppData", msg=BOT_TOKEN),
    затем hash = HMAC_SHA256(key=secret, msg=data_check_string).
    Сверить с разделом «Валидация данных» на dev.max.ru и при расхождении
    поправить здесь (TODO при интеграции).
    """
    if not init_data:
        # Вне MAX (тест в браузере) — разрешаем, но помечаем
        return {"user_id": 0, "guest": True}
    pairs = dict(p.split("=", 1) for p in init_data.split("&") if "=" in p)
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        raise HTTPException(401, "initData без подписи")
    data_check = "\n".join(
        f"{k}={v}" for k, v in sorted(pairs.items())
    )
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        raise HTTPException(401, "Подпись initData не совпала")
    user_raw = pairs.get("user", "{}")
    try:
        user = json.loads(base64.b64decode(user_raw + "==="))
    except Exception:
        user = {}
    return {"user_id": user.get("id", 0), "guest": False}


@app.post("/api/auth")
async def auth(req: Request):
    body = await req.json()
    user = _validate_init_data(body.get("init_data", ""))
    token = jwt.encode(
        {"sub": str(user["user_id"]), "guest": user["guest"], "iat": int(time.time())},
        JWT_SECRET, algorithm="HS256")
    return {"token": token}


def _verify(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Нет токена")
    try:
        jwt.decode(auth[7:], JWT_SECRET, algorithms=["HS256"])
    except Exception:
        raise HTTPException(401, "Токен недействителен")


@app.post("/api/reconcile")
async def reconcile(request: Request, file: UploadFile = File(...)):
    _verify(request)
    name = file.filename or "invoice.pdf"
    if not name.lower().endswith((".pdf", ".xlsx", ".xls")):
        raise HTTPException(400, "Нужен файл PDF или Excel")
    job_id = uuid.uuid4().hex[:12]
    path = FILES_DIR / f"{job_id}_{name}"
    with open(path, "wb") as f:
        f.write(await file.read())
    JOBS[job_id] = {"state": "running", "progress": "Счёт принят, разбираем…"}
    UPLOADS[job_id] = path
    # Фоновая обработка: сверка с сайтом занимает время
    import threading
    threading.Thread(target=_run_job, args=(job_id, path), daemon=True).start()
    return {"id": job_id}


def _run_job(job_id: str, path: Path):
    try:
        JOBS[job_id]["progress"] = "Читаем счёт…"
        report = reconcile_invoice(path, progress=lambda p: JOBS[job_id].__setitem__("progress", p))
        JOBS[job_id] = {"state": "done", "report": report}
    except Exception as e:  # noqa
        JOBS[job_id] = {"state": "error", "error": str(e)[:300]}


@app.get("/api/status/{job_id}")
async def status(job_id: str, request: Request):
    _verify(request)
    return JOBS.get(job_id, {"state": "error", "error": "Задача не найдена"})


@app.get("/files/{fname}")
async def files(fname: str, request: Request):
    p = FILES_DIR / fname
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, filename=fname)

# Фронтенд: index.html, app.js, styles.css из той же папки
app.mount("/", StaticFiles(directory=".", html=True), name="static")
