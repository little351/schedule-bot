import asyncio
import hashlib
import hmac
import os
from contextlib import asynccontextmanager

import exams
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from telegram import Update

from bot import (build_application, post_init, conn, load_schedules, auto_scheduler, run_due_jobs, send_campus_map, TOKEN,
                 users_flusher, users_flush_now, send_santa, send_review)
from database import db_session, warm_cache
from routes import add_common_middleware, build_router

PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "hook")
WEBHOOK_PATH = f"/telegram/{WEBHOOK_SECRET}"
# Telegram присылает этот токен в заголовке каждого обновления: без него запрос не от Telegram.
# Выводится из токена бота, поэтому одинаков при каждом запуске и не угадывается снаружи
TELEGRAM_SECRET_TOKEN = hashlib.sha256(f"webhook:{TOKEN}".encode()).hexdigest()

application = build_application()


@asynccontextmanager
async def lifespan(app):
    # при каждом старте перезаливаем расписание из data/ (.xlsx и .xls, включая подпапки data/1k ... data/5k): файлы - источник истины,
    # так новый файл подхватывается простым перезапуском (таблица users не трогается)
    # группы пользователей и состояние автозадач - в память; дальше /week, кнопки и мини-апп к базе не
    # обращаются, и она спит (Neon считает время работы). Весь старт - одним соединением с базой
    with db_session():
        load_schedules()
        warm_cache(conn)
        exams.load(conn)  # зачёты и экзамены: exam_files/ и готовый разбор из базы, одним запросом

    await application.initialize()
    await post_init(application)
    await application.bot.set_webhook(url=f"{PUBLIC_URL}{WEBHOOK_PATH}", secret_token=TELEGRAM_SECRET_TOKEN)
    # автозадачи, пока сервер не спит: еженедельная копия владельцу (нужен OWNER_ID) и подгрузка расписания
    # с сайта вуза (нужны LMS_LOGIN и LMS_PASSWORD); раз в сутки их же будит /cron из GitHub Actions
    # время обращений пользователей копится в памяти и раз в час уходит в базу одной пачкой
    tasks = [asyncio.create_task(auto_scheduler(application)), asyncio.create_task(users_flusher())]
    yield
    for task in tasks:
        task.cancel()
    await users_flush_now()  # Render останавливает сервер (сон, деплой): накопленное не теряется
    await application.shutdown()


app = FastAPI(lifespan=lifespan)

add_common_middleware(app)


@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(received, TELEGRAM_SECRET_TOKEN):
        raise HTTPException(status_code=403)
    data = await request.json()
    update = Update.de_json(data, application.bot)
    await application.process_update(update)
    return {"ok": True}


# Раз в сутки GitHub Actions (.github/workflows/daily-jobs.yml) будит сервер и запускает автозадачи:
# бесплатный Render спит без запросов, и таймер внутри процесса тогда не идёт. Секрет передаётся заголовком
# (не в адресе, чтобы не попадал в логи); без CRON_SECRET адрес не работает вовсе.
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()
_cron_tasks = set()


@app.post("/cron")
async def cron(request: Request):
    received = request.headers.get("X-Cron-Secret", "")
    if not CRON_SECRET or not hmac.compare_digest(received, CRON_SECRET):
        raise HTTPException(status_code=404)
    # отвечаем сразу, задачи идут в фоне: после запроса Render ещё 15 минут не усыпляет сервер
    task = asyncio.create_task(run_due_jobs(application.bot, "вызов из GitHub"))
    _cron_tasks.add(task)
    task.add_done_callback(_cron_tasks.discard)
    return {"ok": True}


app.include_router(build_router(conn, TOKEN, send_campus_map=lambda chat_id: send_campus_map(application.bot, chat_id),
                               notify=lambda chat_id, text: send_santa(application.bot, chat_id, text),
                               bot_username=lambda: application.bot.username,
                               moderate=lambda review: send_review(application.bot, review)))


app.mount("/", StaticFiles(directory="webapp", html=True), name="webapp")