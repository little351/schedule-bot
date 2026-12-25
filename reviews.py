"""Отзывы и оценки преподавателей (1–5 звёзд) с модерацией владельцем.

Как это устроено:
- у человека один отзыв на преподавателя (строка teacher_id + telegram_id), его можно изменить или убрать;
- новый или изменённый отзыв с текстом уходит владельцу в бота с кнопками ✅ / ❌ и до решения другим не виден;
  оценка без текста (только звёзды) публикуется сразу, владельцу не приходит;
- принятый вариант хранится отдельно (public_stars, public_text): если человек правит уже принятый отзыв,
  остаётся виден прежний, пока владелец не примет новый; отклонённая правка прежний не трогает;
- публично отзывы анонимные: автор (имя, @username, группа) есть только в сообщении владельцу и в базе.

Как бережём Neon: все отзывы читаются один раз за запуск (load() из warm_cache), дальше только память.
В базу пишется только отправка отзыва и решение владельца (редкие действия), сразу, одним запросом.
Привязка к id преподавателя из data/teachers.json: id не меняются, даже когда правится ФИО.
"""
import logging
import re
import threading
import time

from database import PG_DSN, now_local, pg_cursor

logger = logging.getLogger(__name__)

TEXT_MAX = 500
RETRY_SECONDS = 60  # база была недоступна при загрузке: следующая попытка не раньше чем через минуту
SUBMIT_EVERY = 15  # секунд между отправками одного человека (защита от случайных повторов и спама)

COLUMNS = ["seq", "teacher_id", "teacher_name", "telegram_id", "stars", "text", "status", "version",
           "public_stars", "public_text", "public_at", "created_at", "updated_at", "moderated_at",
           "username", "first_name", "group_label"]
UPSERT = (f"INSERT INTO teacher_reviews ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))}) "
          f"ON CONFLICT (teacher_id, telegram_id) DO UPDATE SET "
          + ", ".join(f"{c} = excluded.{c}" for c in COLUMNS if c not in ("teacher_id", "telegram_id")))

PENDING, APPROVED, REJECTED, WITHDRAWN = "pending", "approved", "rejected", "withdrawn"
# владелец снял уже опубликованное: отзыв целиком или только текст (звёзды остаются в средней). Сам текст
# и звёзды в строке остаются (данные не удаляются), убирается только публичный вариант
REMOVED, TEXT_REMOVED = "removed", "text_removed"


class ReviewError(Exception):
    """Действие невозможно; code уходит в мини-апп, текст - человеку."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


class ReviewsUnavailable(Exception):
    """База недоступна: отзывы не загружены или запись не прошла."""


class _State:
    def __init__(self):
        self.lock = threading.RLock()
        self.loaded = False
        self.tried = None
        self.rows = {}  # (teacher_id, telegram_id) -> dict (колонки COLUMNS)
        self.by_seq = {}  # seq -> ключ строки: кнопки модерации ссылаются на короткий номер
        self.summary = None  # teacher_id -> {"avg", "count"}; None - пересчитать
        self.last_submit = {}  # telegram_id -> time.monotonic() последней отправки


_guard = threading.Lock()


def _state(conn):
    state = getattr(conn, "_reviews", None)
    if state is None:
        with _guard:
            state = getattr(conn, "_reviews", None)
            if state is None:
                state = _State()
                conn._reviews = state
    return state


def _now():
    return now_local().strftime("%Y-%m-%dT%H:%M:%S")


# --- база ---

def _query(conn, sql, params=()):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
            return cur.fetchall() if cur.description else []
    with conn.lock:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
    return rows


def load(conn):
    """Все отзывы в память одним запросом (их сотни, несколько десятков КБ)."""
    state = _state(conn)
    rows = _query(conn, f"SELECT {', '.join(COLUMNS)} FROM teacher_reviews")
    with state.lock:
        state.rows = {}
        state.by_seq = {}
        for row in rows:
            review = dict(zip(COLUMNS, row))
            key = (review["teacher_id"], review["telegram_id"])
            state.rows[key] = review
            state.by_seq[review["seq"]] = key
        state.summary = None
        state.loaded = True
    return len(rows)


def _ensure_loaded(conn):
    state = _state(conn)
    if state.loaded:
        return state
    with state.lock:
        if state.loaded:
            return state
        if state.tried is not None and time.monotonic() - state.tried < RETRY_SECONDS:
            raise ReviewsUnavailable()
        state.tried = time.monotonic()
        try:
            load(conn)
            state.tried = None
        except Exception:
            logger.exception("не удалось загрузить отзывы о преподавателях из базы")
            raise ReviewsUnavailable()
    return state


def forget(conn):
    """После восстановления из копии: перечитать из базы при следующем обращении (несохранённого в памяти нет)."""
    state = _state(conn)
    with state.lock:
        state.loaded, state.tried, state.rows, state.by_seq, state.summary = False, None, {}, {}, None


def _write(conn, review):
    _query(conn, UPSERT, [review.get(c) for c in COLUMNS])


def _save(conn, state, key, new):
    """Строку - в базу сразу, потом в память. Не записалось - память не меняется, человек видит «попробуй позже»
    (вызывается под state.lock)."""
    try:
        _write(conn, new)
    except Exception:
        logger.exception("отзыв о преподавателе не записался в базу")
        raise ReviewsUnavailable()
    state.rows[key] = new
    state.by_seq[new["seq"]] = key
    state.summary = None


# --- чтение (только память) ---

def clean_text(text):
    """Текст отзыва: без пробелов по краям и лишних пустых строк, не длиннее TEXT_MAX."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(" ".join(line.split()) for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:TEXT_MAX]


def summary(conn):
    """{teacher_id: {"avg": 4.6, "count": 12}} по принятым оценкам, для меток в списке преподавателей."""
    state = _ensure_loaded(conn)
    with state.lock:
        if state.summary is None:
            totals = {}
            for review in state.rows.values():
                if review.get("public_stars"):
                    total = totals.setdefault(review["teacher_id"], [0, 0])
                    total[0] += review["public_stars"]
                    total[1] += 1
            state.summary = {tid: {"avg": round(s / n, 1), "count": n} for tid, (s, n) in totals.items()}
        return dict(state.summary)


def _mine(review):
    if not review or review["status"] == WITHDRAWN:
        return None
    return {"stars": review["stars"], "text": review["text"] or "", "status": review["status"],
            "at": (review["updated_at"] or "")[:10],
            # правка принятого отзыва ждёт решения: другим пока виден прежний вариант
            "public_stars": review.get("public_stars")}


def teacher_view(conn, teacher_id, telegram_id=0, owner=False):
    """Экран преподавателя: средняя по принятым, все принятые оценки (с текстом первыми, свежие первыми, без авторов)
    и свой отзыв человека со статусом."""
    state = _ensure_loaded(conn)
    with state.lock:
        public = [r for r in state.rows.values() if r["teacher_id"] == teacher_id and r.get("public_stars")]
        mine = state.rows.get((teacher_id, telegram_id)) if telegram_id else None
        mine = _mine(mine)
    public.sort(key=lambda r: (r.get("public_at") or "", r["seq"]), reverse=True)
    count = len(public)
    avg = round(sum(r["public_stars"] for r in public) / count, 1) if count else None
    # все принятые оценки: сначала с текстом, потом только звёзды (мини-апп показывает первые и раскрывает остальные)
    items = [{"stars": r["public_stars"], "text": r.get("public_text") or "", "at": (r.get("public_at") or "")[:10],
              "own": bool(telegram_id) and r["telegram_id"] == telegram_id}
             for r in public]
    if owner:  # владельцу номера отзывов: по ним мини-апп снимает отзыв или его текст
        for item, r in zip(items, public):
            item["seq"] = r["seq"]
    items.sort(key=lambda item: not item["text"])  # сортировка устойчивая: внутри групп свежие первыми
    out = {"avg": avg, "count": count, "reviews": items, "mine": mine}
    if owner:
        out["owner"] = True
    return out


def pending(conn):
    """Отзывы, ждущие решения владельца, старые первыми."""
    state = _ensure_loaded(conn)
    with state.lock:
        items = [dict(r) for r in state.rows.values() if r["status"] == PENDING]
    return sorted(items, key=lambda r: r.get("updated_at") or "")


# --- изменения (сразу в базу) ---

def submit(conn, telegram_id, teacher_id, teacher_name, stars, text, username=None, first_name=None,
           group_label=None):
    """Новый или изменённый отзыв. С текстом - на модерацию: возвращает копию строки для сообщения владельцу.
    Только звёзды (без текста) публикуются сразу, без сообщения владельцу (решение Артёма). None - сообщать
    не о чем: оценка без текста или ничего не поменялось (повторное нажатие не шлёт второе сообщение)."""
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        stars = 0
    if not 1 <= stars <= 5:
        raise ReviewError("bad_stars", "Поставь оценку от 1 до 5 звёзд.")
    text = clean_text(text)
    state = _ensure_loaded(conn)
    with state.lock:
        key = (teacher_id, telegram_id)
        old = state.rows.get(key)
        if old and old["stars"] == stars and (old["text"] or "") == text and old["status"] in (PENDING, APPROVED):
            return None
        last = state.last_submit.get(telegram_id)
        if last is not None and time.monotonic() - last < SUBMIT_EVERY:
            raise ReviewError("too_often", "Слишком часто. Подожди несколько секунд и отправь ещё раз.")
        now = _now()
        new = dict(old) if old else {
            "seq": max(state.by_seq, default=0) + 1, "teacher_id": teacher_id, "telegram_id": telegram_id,
            "version": 0, "public_stars": None, "public_text": None, "public_at": None, "created_at": now,
            "moderated_at": None}
        new.update({"teacher_name": teacher_name, "stars": stars, "text": text, "status": PENDING,
                    "version": (new.get("version") or 0) + 1, "updated_at": now,
                    "username": username or new.get("username"), "first_name": first_name or new.get("first_name"),
                    "group_label": group_label or new.get("group_label")})
        if not text:  # оценка без текста: проверять нечего, видна сразу и сразу входит в среднюю
            new.update(status=APPROVED, moderated_at=now, public_stars=stars, public_text="", public_at=now)
        _save(conn, state, key, new)
        state.last_submit[telegram_id] = time.monotonic()
        return dict(new) if text else None


def withdraw(conn, telegram_id, teacher_id):
    """Человек убирает свой отзыв: он пропадает у всех и из средней. Строка остаётся в базе со статусом withdrawn."""
    state = _ensure_loaded(conn)
    with state.lock:
        key = (teacher_id, telegram_id)
        old = state.rows.get(key)
        if not old or old["status"] == WITHDRAWN:
            return False
        new = dict(old, status=WITHDRAWN, public_stars=None, public_text=None, public_at=None,
                   version=(old.get("version") or 0) + 1, updated_at=_now())
        _save(conn, state, key, new)
        return True


def moderate(conn, seq, version, approve):
    """Решение владельца по кнопке. Возвращает (итог, строка): "ok"; "done" - уже решено; "stale" - человек
    успел изменить или убрать отзыв (новый вариант придёт отдельным сообщением); "missing" - отзыва нет."""
    state = _ensure_loaded(conn)
    with state.lock:
        key = state.by_seq.get(seq)
        old = state.rows.get(key) if key else None
        if not old:
            return "missing", None
        if old.get("version") != version:
            return "stale", dict(old)
        if old["status"] != PENDING:
            return "done", dict(old)
        now = _now()
        new = dict(old, status=APPROVED if approve else REJECTED, moderated_at=now)
        if approve:
            new.update(public_stars=old["stars"], public_text=old["text"], public_at=now)
        _save(conn, state, key, new)
        return "ok", dict(new)


def owner_hide(conn, seq, text_only):
    """Владелец снимает уже опубликованное (по кнопке в боте, команде или в мини-аппе): text_only - только текст,
    звёзды остаются видны и в средней; иначе отзыв целиком пропадает у всех и из средней. Возвращает (итог, строка):
    "ok"; "nothing" - публиковать уже нечего (не опубликован или текст уже снят); "missing" - нет такого номера."""
    state = _ensure_loaded(conn)
    with state.lock:
        key = state.by_seq.get(seq)
        old = state.rows.get(key) if key else None
        if not old:
            return "missing", None
        if not old.get("public_stars") or (text_only and not old.get("public_text")):
            return "nothing", dict(old)
        now = _now()
        if text_only:
            new = dict(old, public_text="", status=TEXT_REMOVED, moderated_at=now)
        else:
            new = dict(old, public_stars=None, public_text=None, public_at=None, status=REMOVED, moderated_at=now)
        if old["status"] == PENDING:  # снят опубликованный вариант, а свежая правка всё ещё ждёт решения
            new["status"] = PENDING
        _save(conn, state, key, new)
        return "ok", dict(new)


def published(conn, query=""):
    """Опубликованные отзывы с текстом, свежие первыми; query - кусок ФИО преподавателя или текста (для /reviews pub)."""
    state = _ensure_loaded(conn)
    q = (query or "").strip().lower().replace("ё", "е")
    with state.lock:
        items = [dict(r) for r in state.rows.values() if r.get("public_stars") and r.get("public_text")]
    if q:
        items = [r for r in items if q in ((r.get("teacher_name") or "") + " " + r["public_text"]).lower().replace("ё", "е")]
    return sorted(items, key=lambda r: (r.get("public_at") or "", r["seq"]), reverse=True)


def published_text(review):
    """Опубликованный отзыв для владельца: номер, преподаватель, звёзды, автор и текст."""
    author = " ".join(p for p in [review.get("first_name") or "",
                                  f"@{review['username']}" if review.get("username") else "",
                                  f"(id {review['telegram_id']})"] if p)
    return "\n".join([f"Отзыв №{review['seq']} · {review.get('teacher_name') or review['teacher_id']}",
                      f"Оценка: {stars_line(review['public_stars'])}", f"Автор: {author}", "",
                      review.get("public_text") or "(без текста)"])


# --- сообщение владельцу ---

def stars_line(stars):
    stars = int(stars or 0)
    return "★" * stars + "☆" * (5 - stars) + f" {stars}/5"


def owner_text(review):
    """Текст сообщения на модерацию (без разметки: в отзыве может быть что угодно)."""
    author = " ".join(p for p in [review.get("first_name") or "",
                                  f"@{review['username']}" if review.get("username") else "",
                                  f"(id {review['telegram_id']})"] if p)
    lines = [f"📝 Отзыв №{review['seq']} о преподавателе" + (" (изменён)" if (review.get("version") or 1) > 1 else ""),
             f"Преподаватель: {review.get('teacher_name') or review['teacher_id']}",
             f"Оценка: {stars_line(review['stars'])}",
             f"Автор: {author}"]
    if review.get("group_label"):
        lines.append(f"Группа: {review['group_label']}")
    lines.append("")
    lines.append(review.get("text") or "(без текста, только оценка)")
    if review.get("public_stars"):
        lines += ["", f"Сейчас виден прежний: {stars_line(review['public_stars'])}"
                      + (f" «{review['public_text']}»" if review.get("public_text") else "")]
    return "\n".join(lines)


def callback_data(review, approve):
    """Короткая строка для кнопки (у Telegram предел 64 байта): номер отзыва и его версия."""
    return f"rv:{'y' if approve else 'n'}:{review['seq']}:{review['version']}"


def hide_callback_data(review, text_only):
    """Кнопка «убрать опубликованное»: t - только текст, h - отзыв целиком."""
    return f"rv:{'t' if text_only else 'h'}:{review['seq']}:{review['version']}"


def parse_callback(data):
    """("y"|"n"|"t"|"h", номер, версия) или None."""
    m = re.fullmatch(r"rv:([ynth]):(\d+):(\d+)", data or "")
    if not m:
        return None
    return m.group(1), int(m.group(2)), int(m.group(3))
