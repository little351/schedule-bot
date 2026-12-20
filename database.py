import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Europe/Moscow")
except Exception:  # нет базы часовых поясов в системе: Москва - это UTC+3 без перехода на летнее время
    LOCAL_TZ = timezone(timedelta(hours=3))


def now_local():
    """Текущее время по Москве (сервер живёт в UTC, а «сегодня» для студентов - московское)."""
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)

# колонки таблицы users, добавленные после первой версии (миграция идёт при старте)
USER_EXTRA_COLUMNS = [
    ("username", "TEXT"), ("first_name", "TEXT"), ("first_seen", "TEXT"), ("last_seen", "TEXT"),
    ("program", "TEXT"), ("course", "INTEGER"),  # направление и курс выбранной группы
]
# до появления направлений все группы были с 1 курса направления 49.03.04
LEGACY_PROGRAM = "49.03.04"
LEGACY_COURSE = 1

SYNCED_PARSED_COLUMNS = [("parsed", "BYTEA"), ("parsed_version", "TEXT")]

PG_DSN = os.environ.get("DATABASE_URL")
# таблицы рекордов прежних мини-игр («Сессия», «Блоки» и её сложный режим). Самих игр больше нет, таблицы
# (и кошельки blocks_wallet) создаются, чтобы резервная копия и восстановление работали как раньше; код их не читает
GAME_TABLES = {"session": "game_scores", "tetris": "tetris_scores", "tetris_hard": "tetris_hard_scores"}
# «Тайный Санта» (santa.py): строка на игру группы за сезон и строка на участника. Удалённые из игры
# не стираются, а помечаются active = 0 (вернувшись, человек получает свою карточку обратно)
SANTA_GAMES_SQL = """
    CREATE TABLE IF NOT EXISTS santa_games (
        game_key TEXT PRIMARY KEY, season INTEGER, program TEXT, course INTEGER, group_name TEXT,
        organizer_id ID_TYPE, budget TEXT, exchange_date TEXT, status TEXT, joins_open INTEGER,
        reminded TEXT, created_at TEXT, drawn_at TEXT
    )
"""
SANTA_MEMBERS_SQL = """
    CREATE TABLE IF NOT EXISTS santa_members (
        game_key TEXT NOT NULL, telegram_id ID_TYPE NOT NULL, seq INTEGER, name TEXT, wishes TEXT, stoplist TEXT,
        target_id ID_TYPE, active INTEGER, joined_at TEXT, updated_at TEXT,
        PRIMARY KEY (game_key, telegram_id)
    )
"""
# расписание сессии (exams.py): файл и готовый разбор (сжатый JSON). При старте читается только разбор,
# сам файл лежит на случай, если разбор придётся повторить
EXAM_FILES_SQL = """
    CREATE TABLE IF NOT EXISTS exam_files (
        key TEXT PRIMARY KEY, file_name TEXT, content BLOB_TYPE, sha256 TEXT, fetched_at TEXT, parsed BLOB_TYPE
    )
"""
# отзывы о преподавателях (reviews.py): строка на пару преподаватель + человек; принятый вариант в public_*
REVIEWS_SQL = """
    CREATE TABLE IF NOT EXISTS teacher_reviews (
        seq INTEGER NOT NULL, teacher_id TEXT NOT NULL, teacher_name TEXT, telegram_id ID_TYPE NOT NULL,
        stars INTEGER, text TEXT, status TEXT, version INTEGER, public_stars INTEGER, public_text TEXT,
        public_at TEXT, created_at TEXT, updated_at TEXT, moderated_at TEXT, username TEXT, first_name TEXT,
        group_label TEXT,
        PRIMARY KEY (teacher_id, telegram_id)
    )
"""
# колонки участников Санты, добавленные позже (миграция при старте): @username из Telegram
SANTA_MEMBER_EXTRA_COLUMNS = [("username", "TEXT")]
logger = logging.getLogger(__name__)
_pg_local = threading.local()  # соединение, открытое pg_session() в этом потоке
_pg_schema_ready = False
_pg_schema_lock = threading.Lock()
PG_CONNECT_TIMEOUT = 10


# Neon считает время работы базы (CU-часы), пока к ней обращаются; через ~5 минут тишины она засыпает.
# Поэтому соединение не держится открытым: оно открывается на запрос (или на пачку запросов в pg_session)
# и сразу закрывается, без пингов и keepalive. Частые чтения берутся из памяти, частые записи копятся (см. ниже).
def _pg_open():
    import psycopg2
    connection = psycopg2.connect(PG_DSN, connect_timeout=PG_CONNECT_TIMEOUT)
    connection.autocommit = True
    return connection


@contextmanager
def pg_session():
    """Одно соединение на несколько запросов подряд (резервная копия, восстановление, сброс записей).
    Вложенные pg_cursor() в этом потоке идут через него; закрывается в конце блока."""
    if getattr(_pg_local, "conn", None) is not None:
        yield
        return
    _ensure_pg_schema()
    _pg_local.conn = _pg_open()
    try:
        yield
    finally:
        connection, _pg_local.conn = _pg_local.conn, None
        connection.close()


@contextmanager
def db_session():
    """Несколько запросов подряд (действие в мини-аппе, старт сервера) одним соединением, а не соединением
    на каждый запрос. Без Postgres ничего не делает. Если база не открылась, блок всё равно выполняется:
    каждый запрос внутри попробует сам и сам сообщит об ошибке, как без этой обёртки."""
    if not PG_DSN or getattr(_pg_local, "conn", None) is not None:
        yield
        return
    connection = None
    try:
        _ensure_pg_schema()
        connection = _pg_open()
    except Exception:
        logger.exception("не удалось открыть соединение с базой, запросы пойдут по одному")
    if connection is None:
        yield
        return
    _pg_local.conn = connection
    try:
        yield
    finally:
        _pg_local.conn = None
        connection.close()


@contextmanager
def pg_cursor():
    shared = getattr(_pg_local, "conn", None)
    if shared is not None:
        cur = shared.cursor()
        try:
            yield cur
        finally:
            cur.close()
        return
    _ensure_pg_schema()
    connection = _pg_open()
    try:
        cur = connection.cursor()
        try:
            yield cur
        finally:
            cur.close()
    finally:
        connection.close()


def _ensure_pg_schema():
    """Таблицы создаются один раз за процесс. Если база недоступна при старте, бот всё равно запускается
    (расписание у него своё), а создание таблиц повторится при первом обращении к базе."""
    global _pg_schema_ready
    if _pg_schema_ready:
        return
    with _pg_schema_lock:
        if _pg_schema_ready:
            return
        connection = _pg_open()
        try:
            cur = connection.cursor()
            _create_pg_schema(cur)
            cur.close()
        finally:
            connection.close()
        _pg_schema_ready = True


def _create_pg_schema(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY,
            group_name TEXT
        )
    """)
    # учёт пользователей: колонки добавляются к уже существующей таблице без потери данных
    for column, column_type in USER_EXTRA_COLUMNS:
        cur.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {column} {column_type}")
    # у пользователей с направлением курс по умолчанию первый
    cur.execute("UPDATE users SET course = 1 WHERE program IS NOT NULL AND course IS NULL")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS synced_files (
            key TEXT PRIMARY KEY, file_name TEXT, content BYTEA, sha256 TEXT,
            fetched_at TEXT, group_counts TEXT, records INTEGER
        )
    """)
    # готовое расписание файла (сжатый JSON): при старте читается оно, а не сам файл, чтобы не тратить трафик базы
    for column, column_type in SYNCED_PARSED_COLUMNS:
        cur.execute(f"ALTER TABLE synced_files ADD COLUMN IF NOT EXISTS {column} {column_type}")
    cur.execute("CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute(EXAM_FILES_SQL.replace("BLOB_TYPE", "BYTEA"))
    cur.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id BIGSERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, subject TEXT, text TEXT,
            due_date TEXT, done INTEGER NOT NULL DEFAULT 0, created_at TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS notes_user ON notes (telegram_id)")
    for table in GAME_TABLES.values():
        cur.execute(f"CREATE TABLE IF NOT EXISTS {table} "
                    "(telegram_id BIGINT PRIMARY KEY, name TEXT, best INTEGER NOT NULL, updated_at TEXT)")
    cur.execute("CREATE TABLE IF NOT EXISTS blocks_wallet (telegram_id BIGINT PRIMARY KEY, "
                "earned BIGINT NOT NULL DEFAULT 0, spent BIGINT NOT NULL DEFAULT 0, skins TEXT NOT NULL DEFAULT '', "
                "updated_at TEXT)")
    # таблицы статистики действий (stats_daily, stats_seen) больше не создаются и не трогаются; старые данные в базе остаются
    # «Тайный Санта»: игры групп и участники (кому дарит - в строке участника), см. santa.py
    cur.execute(SANTA_GAMES_SQL.replace("ID_TYPE", "BIGINT"))
    cur.execute(SANTA_MEMBERS_SQL.replace("ID_TYPE", "BIGINT"))
    for column, column_type in SANTA_MEMBER_EXTRA_COLUMNS:
        cur.execute(f"ALTER TABLE santa_members ADD COLUMN IF NOT EXISTS {column} {column_type}")
    cur.execute(REVIEWS_SQL.replace("ID_TYPE", "BIGINT"))


if PG_DSN:
    try:
        _ensure_pg_schema()
    except Exception:
        logger.exception("база недоступна при старте: бот работает, таблицы проверятся при первом обращении")


def storage_name():
    """Где лежат пользователи: Postgres (переживает деплой) или локальная SQLite (стирается при деплое)."""
    return "Postgres" if PG_DSN else "локальная SQLite (данные стираются при деплое)"


DAYS_ORDER = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота"]
# 7-я пара бывает у вечерних групп (очно-заочная форма, например Сестринское дело)
TIME_SLOTS = ["8.50-10.20", "10.40-12.10", "13.00-14.30", "14.50-16.20", "16.40-18.10", "18.30-20.00", "20.20-21.50"]
PRACTICE_SLOT = "Практика"  # запись на весь день вместо пары

WEEKDAY_MAP = {
    0: "Понедельник", 1: "Вторник", 2: "Среда",
    3: "Четверг", 4: "Пятница", 5: "Суббота", 6: "Воскресенье",
}


class GroupRef(NamedTuple):
    """Группа однозначно определяется направлением, курсом и названием:
    номера групп могут повторяться на разных направлениях и курсах."""
    program: str   # код направления, например "49.03.04"
    course: int
    name: str      # как в файле: "13 группа", "Т2-09-26"

    @property
    def title(self):
        return f"{self.name} ({self.program}, {self.course} курс)"

    @property
    def short_name(self):
        """'10 группа' -> '10' (то, что пользователь пишет боту)."""
        return re.sub(r"\s*группа\s*$", "", self.name, flags=re.IGNORECASE).strip()


class _Result:
    """Результат запроса, уже прочитанный целиком: его можно перебирать после того, как соединение освободилось."""

    def __init__(self, rows, rowcount, lastrowid):
        self._rows, self.rowcount, self.lastrowid = rows, rowcount, lastrowid

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class LockedConnection:
    """Соединение SQLite для нескольких потоков: API мини-аппа обрабатывает запросы параллельно, а одно
    соединение sqlite3 одновременных запросов не выдерживает (пустые ответы и ошибки). Каждый запрос
    выполняется под замком и читается целиком; `with conn.lock:` держит замок на несколько запросов подряд."""

    def __init__(self, raw):
        self.raw = raw
        self.lock = threading.RLock()

    def execute(self, sql, params=()):
        with self.lock:
            cur = self.raw.execute(sql, params)
            return _Result(cur.fetchall() if cur.description else [], cur.rowcount, cur.lastrowid)

    def executemany(self, sql, seq):
        with self.lock:
            cur = self.raw.executemany(sql, seq)
            return _Result([], cur.rowcount, cur.lastrowid)

    def commit(self):
        with self.lock:
            self.raw.commit()

    def close(self):
        with self.lock:
            self.raw.close()


def init_db(path="schedule.db"):
    conn = LockedConnection(sqlite3.connect(path, check_same_thread=False))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lessons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_sheet TEXT, day TEXT, date TEXT,
            time TEXT, group_name TEXT, subject TEXT,
            program TEXT, course INTEGER
        )
    """)
    conn.execute("CREATE TABLE IF NOT EXISTS programs (code TEXT PRIMARY KEY, name TEXT)")
    _add_missing_columns(conn, "lessons", [("program", "TEXT"), ("course", "INTEGER")])
    # каждый запрос расписания ищет занятия одной группы: без индекса перебираются все ~20 тыс. строк
    conn.execute("CREATE INDEX IF NOT EXISTS lessons_group ON lessons (program, course, group_name, week_sheet)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id INTEGER PRIMARY KEY,
            group_name TEXT
        )
    """)
    _add_missing_columns(conn, "users", USER_EXTRA_COLUMNS)
    conn.execute("UPDATE users SET course = 1 WHERE program IS NOT NULL AND course IS NULL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS synced_files (
            key TEXT PRIMARY KEY, file_name TEXT, content BLOB, sha256 TEXT,
            fetched_at TEXT, group_counts TEXT, records INTEGER
        )
    """)
    _add_missing_columns(conn, "synced_files", [("parsed", "BLOB"), ("parsed_version", "TEXT")])
    conn.execute("CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(EXAM_FILES_SQL.replace("BLOB_TYPE", "BLOB"))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL, subject TEXT, text TEXT,
            due_date TEXT, done INTEGER NOT NULL DEFAULT 0, created_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS notes_user ON notes (telegram_id)")
    for table in GAME_TABLES.values():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} "
                     "(telegram_id INTEGER PRIMARY KEY, name TEXT, best INTEGER NOT NULL, updated_at TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS blocks_wallet (telegram_id INTEGER PRIMARY KEY, "
                 "earned INTEGER NOT NULL DEFAULT 0, spent INTEGER NOT NULL DEFAULT 0, skins TEXT NOT NULL DEFAULT '', "
                 "updated_at TEXT)")
    conn.execute(SANTA_GAMES_SQL.replace("ID_TYPE", "INTEGER"))
    conn.execute(SANTA_MEMBERS_SQL.replace("ID_TYPE", "INTEGER"))
    _add_missing_columns(conn, "santa_members", SANTA_MEMBER_EXTRA_COLUMNS)
    conn.execute(REVIEWS_SQL.replace("ID_TYPE", "INTEGER"))
    conn.commit()
    return conn


def _add_missing_columns(conn, table, columns):
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, column_type in columns:
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


def schedule_version(conn):
    """Растёт при каждой перезаписи расписания: по нему сбрасываются кеши, собранные из таблицы занятий."""
    return getattr(conn, "_schedule_version", 0)


def save_schedule(conn, records):
    # под одним замком до commit: параллельный запрос не должен увидеть таблицу пустой или наполовину заполненной
    with conn.lock:
        _replace_schedule(conn, records)


def _replace_schedule(conn, records):
    conn.execute("DELETE FROM lessons")
    conn.execute("DELETE FROM programs")
    conn.executemany(
        "INSERT INTO lessons (week_sheet, day, date, time, group_name, subject, program, course) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(r["week_sheet"], r["day"], str(r["date"]), r["time"], r["group"], r["subject"],
          r["program"], r["course"]) for r in records]
    )
    programs = {r["program"]: r.get("program_name") or r["program"] for r in records}
    conn.executemany("INSERT INTO programs (code, name) VALUES (?, ?)", sorted(programs.items()))
    conn.commit()
    conn._schedule_version = schedule_version(conn) + 1


# --- Память вместо частых обращений к базе ---
# Группы всех пользователей и sync_state читаются из базы один раз (при старте или первом обращении) и дальше
# берутся из памяти: /week, кнопки и мини-апп к базе не обращаются. Время последнего обращения (touch_user)
# копится в памяти и уходит в базу одной пачкой раз в USERS_FLUSH_EVERY и при остановке сервера (flush_users).
# Смена группы пишется в базу сразу (это редко), а если база недоступна, ждёт в памяти до следующего сброса.
USERS_FLUSH_EVERY = 3600  # секунд между сбросами накопленного в базу
CACHE_RETRY_SECONDS = 60  # не чаще так повторять загрузку в память, если база недоступна


class _LegacyGroup(NamedTuple):
    """Группа, выбранная до появления направлений: известно только название."""
    name: str


class _MemoryState:
    def __init__(self):
        self.lock = threading.RLock()
        self.groups = {}  # telegram_id -> GroupRef | _LegacyGroup | None
        self.groups_loaded = False
        self.groups_tried = 0.0
        self.sync = None  # key -> value, None: ещё не загружено
        self.touches = {}  # telegram_id -> (username, first_name, first_seen, last_seen)
        self.group_writes = {}  # telegram_id -> GroupRef: не записалось в базу, повторить при сбросе


_memory_guard = threading.Lock()


def _memory(conn):
    """Память привязана к соединению conn: у каждого init_db (и у каждого теста) своя."""
    state = getattr(conn, "_memory", None)
    if state is None:
        with _memory_guard:
            state = getattr(conn, "_memory", None)
            if state is None:
                state = _MemoryState()
                conn._memory = state
    return state


def _user_group_rows(conn):
    query = "SELECT telegram_id, group_name, program, course FROM users"
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(query)
            return cur.fetchall()
    return conn.execute(query).fetchall()


def _group_from_row(name, program, course):
    if not name:
        return None
    if program and course:
        return GroupRef(program, int(course), name)
    return _LegacyGroup(name)


def load_user_groups(conn):
    """Группы всех пользователей в память одним запросом. Ошибка базы пробрасывается."""
    state = _memory(conn)
    rows = _user_group_rows(conn)
    with state.lock:
        loaded = {row[0]: _group_from_row(*row[1:]) for row in rows}
        loaded.update(state.group_writes)  # то, что ещё не дошло до базы, свежее
        state.groups = loaded
        state.groups_loaded = True
    return len(loaded)


def warm_cache(conn):
    """При старте: группы пользователей и sync_state в память за одно соединение. База недоступна - не страшно,
    загрузка повторится при первом обращении, а расписание бот показывает из своих файлов."""
    try:
        with (pg_session() if PG_DSN else _nothing()):
            load_user_groups(conn)
            with _memory(conn).lock:
                sync_loaded = _memory(conn).sync is not None
            if not sync_loaded:  # при старте его уже прочитала загрузка расписания (load_schedules)
                _load_sync_state(conn)
            # «Тайный Санта» текущего сезона (несколько КБ) - тем же заходом: плашка об игре на экране расписания
            # и сам экран берут данные из памяти
            import santa
            santa.load(conn)
            # отзывы о преподавателях (сотни строк): экран преподавателя и средние в списке - из памяти
            import reviews
            reviews.load(conn)
    except Exception:
        logger.exception("не удалось загрузить пользователей и состояние в память, повторю при обращении")


@contextmanager
def _nothing():
    yield


def forget_cache(conn):
    """После восстановления из копии данные в базе поменялись в обход памяти: перечитать при обращении."""
    state = _memory(conn)
    with state.lock:
        state.groups, state.groups_loaded, state.groups_tried, state.sync = {}, False, 0.0, None
    import santa
    santa.forget(conn)
    import reviews
    reviews.forget(conn)


def _write_user_group(conn, telegram_id, group):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(
                "INSERT INTO users (telegram_id, group_name, program, course) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (telegram_id) DO UPDATE SET group_name = EXCLUDED.group_name, "
                "program = EXCLUDED.program, course = EXCLUDED.course",
                (telegram_id, group.name, group.program, group.course)
            )
        return
    conn.execute(
        "INSERT INTO users (telegram_id, group_name, program, course) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (telegram_id) DO UPDATE SET group_name = excluded.group_name, "
        "program = excluded.program, course = excluded.course",
        (telegram_id, group.name, group.program, group.course)
    )
    conn.commit()


def set_user_group(conn, telegram_id, group: GroupRef):
    """Группа сразу в памяти и в базе. База недоступна - пользователь этого не замечает, запись повторится
    при следующем сбросе (flush_users)."""
    state = _memory(conn)
    with state.lock:
        state.groups[telegram_id] = group
        state.group_writes.pop(telegram_id, None)
    try:
        _write_user_group(conn, telegram_id, group)
    except Exception:
        logger.exception("группа пользователя %s не записалась в базу, повторю позже", telegram_id)
        with state.lock:
            state.group_writes[telegram_id] = group


def get_user_group(conn, telegram_id):
    """Выбранная группа пользователя (GroupRef) или None, из памяти.

    Пользователи, выбравшие группу до появления направлений, хранятся только с названием группы:
    для них направление и курс находятся по загруженному расписанию и записываются в базу."""
    state = _memory(conn)
    with state.lock:
        known, value = telegram_id in state.groups, state.groups.get(telegram_id)
        loaded = state.groups_loaded
        retry = not loaded and time.monotonic() - state.groups_tried >= CACHE_RETRY_SECONDS
        if retry:
            state.groups_tried = time.monotonic()
    if not known and retry:
        try:
            load_user_groups(conn)
            loaded = True
            with state.lock:
                known, value = telegram_id in state.groups, state.groups.get(telegram_id)
        except Exception:
            logger.exception("не удалось загрузить группы пользователей в память")
    if not known and not loaded:
        # всех загрузить не вышло: спрашиваем одного (ошибка базы здесь уже пробрасывается)
        if PG_DSN:
            with pg_cursor() as cur:
                cur.execute("SELECT group_name, program, course FROM users WHERE telegram_id=%s", (telegram_id,))
                row = cur.fetchone()
        else:
            row = conn.execute("SELECT group_name, program, course FROM users WHERE telegram_id = ?",
                               (telegram_id,)).fetchone()
        value = _group_from_row(*row) if row else None
        with state.lock:
            state.groups.setdefault(telegram_id, value)
    if isinstance(value, _LegacyGroup):
        group, found = _resolve_legacy_group(conn, value.name)
        if found:
            set_user_group(conn, telegram_id, group)
        return group
    return value


def peek_user_group(conn, telegram_id):
    """Группа пользователя только из памяти (без обращения к базе) или None: для клавиатуры бота."""
    state = _memory(conn)
    with state.lock:
        value = state.groups.get(telegram_id)
    return value if isinstance(value, GroupRef) else None


def _resolve_legacy_group(conn, name):
    """(GroupRef, найдена ли группа в расписании) для группы, выбранной до появления направлений."""
    rows = conn.execute(
        "SELECT DISTINCT program, course FROM lessons WHERE group_name = ? ORDER BY course, program",
        (name,)
    ).fetchall()
    rows = [r for r in rows if r[0]]
    if not rows:
        return GroupRef(LEGACY_PROGRAM, LEGACY_COURSE, name), False
    preferred = next((r for r in rows if r == (LEGACY_PROGRAM, LEGACY_COURSE)), rows[0])
    return GroupRef(preferred[0], int(preferred[1]), name), True


TOUCH_UPSERT = ("INSERT INTO users (telegram_id, username, first_name, first_seen, last_seen) VALUES {values} "
                "ON CONFLICT (telegram_id) DO UPDATE SET username = excluded.username, "
                "first_name = excluded.first_name, last_seen = excluded.last_seen, "
                "first_seen = COALESCE(users.first_seen, excluded.first_seen)")


def touch_user(conn, telegram_id, username, first_name):
    """Запоминает пользователя при любом обращении: username (может быть пустым),
    имя, время первого и последнего обращения. Группу не трогает. Только в памяти: в базу уходит flush_users()."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state = _memory(conn)
    with state.lock:
        first = state.touches.get(telegram_id, (None, None, now))[2]
        state.touches[telegram_id] = (username, first_name, first, now)


def pending_writes(conn):
    state = _memory(conn)
    with state.lock:
        return len(state.touches) + len(state.group_writes)


def flush_users(conn):
    """Накопленное в памяти (обращения, несохранённые группы) - в базу одним заходом.
    Пусто - к базе не обращается. Ошибка - всё возвращается в память и уйдёт со следующим сбросом."""
    state = _memory(conn)
    with state.lock:
        touches, groups = state.touches, state.group_writes
        state.touches, state.group_writes = {}, {}
    if not touches and not groups:
        return 0
    rows = [(tid, u, f, first, last) for tid, (u, f, first, last) in touches.items()]
    try:
        if PG_DSN:
            from psycopg2.extras import execute_values
            with pg_session(), pg_cursor() as cur:
                if rows:
                    execute_values(cur, TOUCH_UPSERT.format(values="%s"), rows, page_size=1000)
                for tid, group in groups.items():
                    _write_user_group(conn, tid, group)
        else:
            with conn.lock:
                if rows:
                    conn.executemany(TOUCH_UPSERT.format(values="(?, ?, ?, ?, ?)"), rows)
                for tid, group in groups.items():
                    _write_user_group(conn, tid, group)
                conn.commit()
    except Exception:
        with state.lock:
            for tid, (u, f, first, last) in touches.items():
                newer = state.touches.get(tid)
                state.touches[tid] = (newer[0], newer[1], first, newer[3]) if newer else (u, f, first, last)
            for tid, group in groups.items():
                state.group_writes.setdefault(tid, group)
        raise
    return len(rows) + len(groups)


def users_without_profile(conn, limit=50):
    """ID пользователей, о которых бот ещё не знает имени (записи до появления учёта)."""
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("SELECT telegram_id FROM users WHERE first_name IS NULL LIMIT %s", (limit,))
            return [r[0] for r in cur.fetchall()]
    rows = conn.execute("SELECT telegram_id FROM users WHERE first_name IS NULL LIMIT ?", (limit,)).fetchall()
    return [r[0] for r in rows]


def set_user_profile(conn, telegram_id, username, first_name):
    """Обновляет только username и имя, не трогая время обращений и группу."""
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(
                "UPDATE users SET username = %s, first_name = %s WHERE telegram_id = %s",
                (username, first_name, telegram_id)
            )
        return
    conn.execute(
        "UPDATE users SET username = ?, first_name = ? WHERE telegram_id = ?",
        (username, first_name, telegram_id)
    )
    conn.commit()


def restore_users(conn, rows):
    """Добавляет пользователей из резервной копии: [(telegram_id, username, first_name, group_name,
    first_seen, last_seen, program, course), ...]. Уже существующие записи не трогает (они свежее копии).
    Возвращает, сколько пользователей добавлено."""
    added = 0
    with (pg_session() if PG_DSN else _nothing()):
        added = _restore_users(conn, rows)
    forget_cache(conn)
    return added


def _restore_users(conn, rows):
    added = 0
    for telegram_id, username, first_name, group_name, first_seen, last_seen, program, course in rows:
        params = (telegram_id, group_name, username, first_name, first_seen, last_seen, program, course)
        if PG_DSN:
            with pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO users (telegram_id, group_name, username, first_name, first_seen, last_seen, program, course) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (telegram_id) DO NOTHING", params)
                added += cur.rowcount
        else:
            cur = conn.execute(
                "INSERT INTO users (telegram_id, group_name, username, first_name, first_seen, last_seen, program, course) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (telegram_id) DO NOTHING", params)
            added += cur.rowcount
    if not PG_DSN:
        conn.commit()
    return added


def list_users(conn):
    """Все пользователи, сначала те, кто обращался недавно:
    [(telegram_id, username, first_name, group_name, first_seen, last_seen, program, course), ...]"""
    _flush_quietly(conn)
    query = (
        "SELECT telegram_id, username, first_name, group_name, first_seen, last_seen, program, course "
        "FROM users ORDER BY last_seen IS NULL, last_seen DESC, telegram_id"
    )
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(query.replace("last_seen IS NULL, last_seen DESC", "last_seen DESC NULLS LAST"))
            return cur.fetchall()
    return conn.execute(query).fetchall()


# --- полная резервная копия: всё, что нельзя получить заново (подгруженные файлы восстановит /sync) ---

BACKUP_TABLES = {
    "users": ["telegram_id", "group_name"] + [column for column, _ in USER_EXTRA_COLUMNS],
    "notes": ["telegram_id", "subject", "text", "due_date", "done", "created_at"],
    "game_scores": ["telegram_id", "name", "best", "updated_at"],
    "tetris_scores": ["telegram_id", "name", "best", "updated_at"],
    "tetris_hard_scores": ["telegram_id", "name", "best", "updated_at"],
    "blocks_wallet": ["telegram_id", "earned", "spent", "skins", "updated_at"],
    "sync_state": ["key", "value"],
    "santa_games": ["game_key", "season", "program", "course", "group_name", "organizer_id", "budget",
                    "exchange_date", "status", "joins_open", "reminded", "created_at", "drawn_at"],
    "santa_members": ["game_key", "telegram_id", "seq", "name", "wishes", "stoplist", "target_id", "active",
                      "joined_at", "updated_at", "username"],
    "teacher_reviews": ["seq", "teacher_id", "teacher_name", "telegram_id", "stars", "text", "status", "version",
                        "public_stars", "public_text", "public_at", "created_at", "updated_at", "moderated_at",
                        "username", "first_name", "group_label"],
}
# по каким колонкам запись из копии считается уже существующей (её не трогаем: в базе она свежее)
BACKUP_KEYS = {
    "users": ["telegram_id"],
    "notes": ["telegram_id", "created_at", "text"],
    "game_scores": ["telegram_id"],
    "tetris_scores": ["telegram_id"],
    "tetris_hard_scores": ["telegram_id"],
    "blocks_wallet": ["telegram_id"],
    "sync_state": ["key"],
    "santa_games": ["game_key"],
    "santa_members": ["game_key", "telegram_id"],
    "teacher_reviews": ["teacher_id", "telegram_id"],
}


def _flush_quietly(conn):
    """Перед чтением списка пользователей - сбросить накопленное, чтобы список был свежим."""
    try:
        flush_users(conn)
    except Exception:
        logger.exception("не удалось сбросить накопленное перед чтением пользователей")
    try:
        import santa
        santa.flush(conn)
    except Exception:
        logger.exception("не удалось сбросить правки «Тайного Санты»")


def export_backup(conn):
    """{"tables": {таблица: [{колонка: значение}, ...]}} для всех таблиц из BACKUP_TABLES."""
    _flush_quietly(conn)
    with (pg_session() if PG_DSN else _nothing()):
        return _export_backup(conn)


def _export_backup(conn):
    tables = {}
    for table, columns in BACKUP_TABLES.items():
        query = f"SELECT {', '.join(columns)} FROM {table}"
        if PG_DSN:
            with pg_cursor() as cur:
                cur.execute(query)
                rows = cur.fetchall()
        else:
            rows = conn.execute(query).fetchall()
        tables[table] = [dict(zip(columns, row)) for row in rows]
    return {"tables": tables}


def import_backup(conn, data):
    """Добавляет из копии записи, которых в базе нет; существующие не трогает.
    Колонки берутся только из BACKUP_TABLES (файл мог прийти откуда угодно). Возвращает {таблица: добавлено}."""
    try:
        with (pg_session() if PG_DSN else _nothing()):
            return _import_backup(conn, data)
    finally:
        forget_cache(conn)


def _import_backup(conn, data):
    added = {}
    for table, columns in BACKUP_TABLES.items():
        keys = BACKUP_KEYS[table]
        count = 0
        for record in (data.get("tables") or {}).get(table) or []:
            if not isinstance(record, dict) or any(record.get(k) is None for k in keys[:1]):
                continue
            values = [record.get(c) for c in columns]
            key_values = [record.get(k) for k in keys]
            # сначала проверка, потом обычный INSERT ... VALUES: в Postgres у пустых значений в INSERT ... SELECT
            # не выводится тип колонки
            if PG_DSN:
                where = " AND ".join(f"{k} IS NOT DISTINCT FROM %s" for k in keys)
                with pg_cursor() as cur:
                    cur.execute(f"SELECT 1 FROM {table} WHERE {where}", key_values)
                    if cur.fetchone():
                        continue
                    cur.execute(f"INSERT INTO {table} ({', '.join(columns)}) "
                                f"VALUES ({', '.join(['%s'] * len(columns))})", values)
            else:
                where = " AND ".join(f"{k} IS ?" for k in keys)
                with conn.lock:
                    if conn.execute(f"SELECT 1 FROM {table} WHERE {where}", key_values).fetchone():
                        continue
                    conn.execute(f"INSERT INTO {table} ({', '.join(columns)}) "
                                 f"VALUES ({', '.join(['?'] * len(columns))})", values)
            count += 1
        added[table] = count
    if not PG_DSN:
        conn.commit()
    return added


def program_level(code):
    """Уровень по коду направления: 38.04.02 - магистратура ("m"), остальные (38.03.02, 51.03.05) - бакалавриат ("b")."""
    parts = str(code or "").split(".")
    return "m" if len(parts) == 3 and parts[1] == "04" else "b"


def user_stats(rows, now=None, top=10):
    """Счётчики по пользователям из list_users(): без имён и ID. now - aware datetime (по умолчанию сейчас, UTC).
    Даты first_seen/last_seen хранятся в UTC ISO; у записей до появления учёта и из резервной копии их может не быть."""
    now = now or datetime.now(timezone.utc)

    def parse(value):
        try:
            d = datetime.fromisoformat(value) if value else None
        except ValueError:
            return None
        return d.replace(tzinfo=timezone.utc) if d and d.tzinfo is None else d

    stats = {"total": len(rows), "no_group": 0, "no_first_seen": 0, "no_last_seen": 0,
             "new": {1: 0, 7: 0, 30: 0}, "active": {1: 0, 7: 0, 30: 0},
             "courses": {}, "level_courses": {}, "programs": {}, "groups": {}}
    for _, _, _, group_name, first_seen, last_seen, program, course in rows:
        if not group_name:
            stats["no_group"] += 1
        else:
            stats["courses"][course] = stats["courses"].get(course, 0) + 1
            key = (program_level(program), course)  # 1 курс бакалавриата и 1 курс магистратуры - разные
            stats["level_courses"][key] = stats["level_courses"].get(key, 0) + 1
            stats["programs"][program] = stats["programs"].get(program, 0) + 1
            key = (program, course, group_name)
            stats["groups"][key] = stats["groups"].get(key, 0) + 1
        first, last = parse(first_seen), parse(last_seen)
        stats["no_first_seen"] += first is None
        stats["no_last_seen"] += last is None
        for days in (1, 7, 30):
            limit = now - timedelta(days=days)
            stats["new"][days] += bool(first and first >= limit)
            stats["active"][days] += bool(last and last >= limit)
    stats["top_groups"] = sorted(stats["groups"].items(), key=lambda kv: (-kv[1], kv[0][0] or "", kv[0][2]))[:top]
    return stats


# --- файлы расписания, подгруженные с сайта вуза (lms_sync): последняя хорошая версия каждого файла ---

def save_synced_file(conn, key, file_name, content, sha256, fetched_at, group_counts, records):
    """Сохраняет (заменяет) файл с ключом key. group_counts - JSON {"программа|курс|группа": число занятий}."""
    if PG_DSN:
        import psycopg2
        with pg_cursor() as cur:
            cur.execute(
                "INSERT INTO synced_files (key, file_name, content, sha256, fetched_at, group_counts, records) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (key) DO UPDATE SET file_name = EXCLUDED.file_name, "
                "content = EXCLUDED.content, sha256 = EXCLUDED.sha256, fetched_at = EXCLUDED.fetched_at, "
                "group_counts = EXCLUDED.group_counts, records = EXCLUDED.records, parsed = NULL, parsed_version = NULL",
                (key, file_name, psycopg2.Binary(content), sha256, fetched_at, group_counts, records))
        return
    conn.execute(
        "INSERT INTO synced_files (key, file_name, content, sha256, fetched_at, group_counts, records) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET file_name = excluded.file_name, "
        "content = excluded.content, sha256 = excluded.sha256, fetched_at = excluded.fetched_at, "
        "group_counts = excluded.group_counts, records = excluded.records, parsed = NULL, parsed_version = NULL",
        (key, file_name, content, sha256, fetched_at, group_counts, records))
    conn.commit()


def list_synced_files(conn, with_content=False):
    """[{key, file_name, sha256, fetched_at, groups, records[, content]}, ...] от старых к новым."""
    columns = "key, file_name, sha256, fetched_at, group_counts, records" + (", content" if with_content else "")
    query = f"SELECT {columns} FROM synced_files ORDER BY fetched_at, key"
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
    else:
        rows = conn.execute(query).fetchall()
    names = ["key", "file_name", "sha256", "fetched_at", "group_counts", "records"] + (["content"] if with_content else [])
    result = []
    for row in rows:
        item = dict(zip(names, row))
        if with_content:
            item["content"] = bytes(item["content"])
        result.append(item)
    return result


def list_synced_parsed(conn, keys=None):
    """[{key, file_name, parsed, parsed_version}, ...] без содержимого файлов: для старта бота.
    keys - только эти файлы (готовое расписание остальных не качается из базы зря)."""
    where, params = "", []
    if keys is not None:
        keys = sorted(keys)
        if not keys:
            return []
        where = f" WHERE key IN ({', '.join(['?'] * len(keys))})"
        params = keys
    query = f"SELECT key, file_name, parsed, parsed_version FROM synced_files{where} ORDER BY fetched_at, key"
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(query.replace("?", "%s"), params)
            rows = cur.fetchall()
    else:
        rows = conn.execute(query, params).fetchall()
    return [{"key": key, "file_name": file_name, "parsed": bytes(parsed) if parsed is not None else None,
             "parsed_version": version} for key, file_name, parsed, version in rows]


def get_synced_content(conn, key):
    """Содержимое одного файла (или None)."""
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("SELECT content FROM synced_files WHERE key = %s", (key,))
            row = cur.fetchone()
    else:
        row = conn.execute("SELECT content FROM synced_files WHERE key = ?", (key,)).fetchone()
    return bytes(row[0]) if row and row[0] is not None else None


def get_synced_parsed(conn, key):
    """{key, file_name, parsed, parsed_version} одного файла без содержимого (или None)."""
    query = "SELECT key, file_name, parsed, parsed_version FROM synced_files WHERE key = "
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(query + "%s", (key,))
            row = cur.fetchone()
    else:
        row = conn.execute(query + "?", (key,)).fetchone()
    if not row:
        return None
    key, file_name, parsed, version = row
    return {"key": key, "file_name": file_name, "parsed": bytes(parsed) if parsed is not None else None,
            "parsed_version": version}


def set_synced_parsed(conn, key, parsed, version):
    if PG_DSN:
        import psycopg2
        with pg_cursor() as cur:
            cur.execute("UPDATE synced_files SET parsed = %s, parsed_version = %s WHERE key = %s",
                        (psycopg2.Binary(parsed), version, key))
        return
    conn.execute("UPDATE synced_files SET parsed = ?, parsed_version = ? WHERE key = ?", (parsed, version, key))
    conn.commit()


def save_exam_file(conn, key, file_name, content, sha256, fetched_at, parsed):
    """Файл сессии (exams.py): заменяет файл с тем же ключом."""
    sql = ("INSERT INTO exam_files (key, file_name, content, sha256, fetched_at, parsed) VALUES (?, ?, ?, ?, ?, ?) "
           "ON CONFLICT (key) DO UPDATE SET file_name = excluded.file_name, content = excluded.content, "
           "sha256 = excluded.sha256, fetched_at = excluded.fetched_at, parsed = excluded.parsed")
    if PG_DSN:
        import psycopg2
        with pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s").replace("excluded.", "EXCLUDED."),
                        (key, file_name, psycopg2.Binary(content), sha256, fetched_at, psycopg2.Binary(parsed)))
        return
    conn.execute(sql, (key, file_name, content, sha256, fetched_at, parsed))
    conn.commit()


def list_exam_parsed(conn):
    """[{key, file_name, fetched_at, parsed, sha256}, ...] без самих файлов: один запрос при старте."""
    query = "SELECT key, file_name, fetched_at, parsed, sha256 FROM exam_files WHERE parsed IS NOT NULL ORDER BY key"
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
    else:
        rows = conn.execute(query).fetchall()
    return [{"key": k, "file_name": n, "fetched_at": f, "parsed": bytes(p), "sha256": h} for k, n, f, p, h in rows]


def delete_synced_file(conn, key):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("DELETE FROM synced_files WHERE key = %s", (key,))
        return
    conn.execute("DELETE FROM synced_files WHERE key = ?", (key,))
    conn.commit()


def _load_sync_state(conn):
    """Весь sync_state (десятки коротких строк) в память одним запросом."""
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("SELECT key, value FROM sync_state")
            rows = cur.fetchall()
    else:
        rows = conn.execute("SELECT key, value FROM sync_state").fetchall()
    state = _memory(conn)
    with state.lock:
        state.sync = dict(rows)
    return state.sync


def get_sync_state(conn, key, default=None):
    """Из памяти; база читается один раз за процесс (автозадачи проверяют состояние каждые полчаса)."""
    state = _memory(conn)
    with state.lock:
        values = state.sync
    if values is None:
        values = _load_sync_state(conn)
    value = values.get(key)
    return default if value is None else value


def set_sync_state(conn, key, value):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("INSERT INTO sync_state (key, value) VALUES (%s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))
    else:
        conn.execute("INSERT INTO sync_state (key, value) VALUES (?, ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))
        conn.commit()
    state = _memory(conn)
    with state.lock:
        if state.sync is not None:
            state.sync[key] = value


def get_week_schedule_grid(conn, group: GroupRef, week_sheet):
    rows = conn.execute(
        "SELECT day, time, subject FROM lessons "
        "WHERE program=? AND course=? AND group_name=? AND week_sheet=?",
        (*group, week_sheet)
    ).fetchall()
    grid = {day: {t: None for t in TIME_SLOTS + [PRACTICE_SLOT]} for day in DAYS_ORDER}
    for day, time, subject in rows:
        if day in grid and (time in TIME_SLOTS or time == PRACTICE_SLOT):
            grid[day][time] = subject
    return grid


def get_current_week_sheet(conn, group: GroupRef):
    return get_week_sheet_for_date(conn, group, now_local())


def get_day_lessons(conn, group: GroupRef, target_date):
    week_sheet = get_week_sheet_for_date(conn, group, target_date)
    if not week_sheet:
        return None, []

    weekday = target_date.weekday()
    day_name = WEEKDAY_MAP.get(weekday)
    if day_name not in DAYS_ORDER:
        return week_sheet, []  # воскресенье - пар не бывает

    grid = get_week_schedule_grid(conn, group, week_sheet)
    lessons = []
    for t in TIME_SLOTS:
        subj = grid[day_name][t]
        if subj:
            start, end = t.split("-")
            lessons.append({
                "time_start": start.replace(".", ":"),
                "time_end": end.replace(".", ":"),
                "subject": subj,
            })
    if grid[day_name][PRACTICE_SLOT]:
        lessons.append({"time_start": PRACTICE_SLOT, "time_end": "", "subject": grid[day_name][PRACTICE_SLOT]})
    return week_sheet, lessons


def get_all_week_sheets_sorted(conn, group: GroupRef):
    # у разных групп (из разных файлов) набор недель может отличаться
    rows = conn.execute(
        "SELECT week_sheet, MIN(date) FROM lessons "
        "WHERE program=? AND course=? AND group_name=? GROUP BY week_sheet",
        tuple(group)
    ).fetchall()
    candidates = []
    for week_sheet, min_date in rows:
        if not min_date or min_date == "None":
            continue
        first_lesson = datetime.fromisoformat(min_date)
        # неделя начинается в понедельник, даже если у группы в этот день нет пар
        week_start = first_lesson - timedelta(days=first_lesson.weekday())
        candidates.append((week_start, week_sheet))
    candidates.sort()
    return candidates


def get_week_sheet_for_date(conn, group: GroupRef, target_date):
    """Лист недели, в которую попадает дата (понедельник-воскресенье), или None, если в таблицах
    этой недели нет: раньше такая дата получала ближайшую прошлую неделю и показывала чужие пары."""
    for week_start, week_sheet in get_all_week_sheets_sorted(conn, group):
        if week_start <= target_date < week_start + timedelta(days=7):
            return week_sheet
    return None


def get_lessons_on_date(conn, target_date):
    """Пары всех групп в этот день: [(GroupRef, слот времени, текст пары)]. Неделя каждой группы выбирается так же,
    как в get_day_lessons (по понедельнику её первой пары), поэтому совпадает с тем, что видит сама группа.
    Читается только локальная SQLite с расписанием, Neon не трогается."""
    day_name = WEEKDAY_MAP.get(target_date.weekday())
    if day_name not in DAYS_ORDER:
        return []
    day = datetime(target_date.year, target_date.month, target_date.day)
    sheets = set()
    rows = conn.execute(
        "SELECT program, course, group_name, week_sheet, MIN(date) FROM lessons "
        "GROUP BY program, course, group_name, week_sheet").fetchall()
    for program, course, name, week_sheet, min_date in rows:
        if not min_date or min_date == "None":
            continue
        first_lesson = datetime.fromisoformat(min_date)
        week_start = first_lesson - timedelta(days=first_lesson.weekday())
        if week_start <= day < week_start + timedelta(days=7):
            sheets.add((program, course, name, week_sheet))
    out = []
    for program, course, name, week_sheet, time_slot, subject in conn.execute(
            "SELECT program, course, group_name, week_sheet, time, subject FROM lessons WHERE day=?", (day_name,)):
        if subject and (program, course, name, week_sheet) in sheets and (time_slot in TIME_SLOTS
                                                                          or time_slot == PRACTICE_SLOT):
            out.append((GroupRef(program, int(course), name), time_slot, subject))
    return out


def get_relative_week_sheet(conn, group: GroupRef, offset):
    return get_week_sheet_for_date(conn, group, now_local() + timedelta(days=7 * offset))


def _group_sort_key(group: GroupRef):
    m = re.match(r"\d+", group.name)
    return (group.program, group.course, int(m.group()) if m else float("inf"), group.name)


def get_groups(conn, program=None, course=None):
    """Группы, для которых загружено расписание, как список GroupRef (можно сузить по направлению и курсу)."""
    query = "SELECT DISTINCT program, course, group_name FROM lessons WHERE program IS NOT NULL"
    params = []
    if program is not None:
        query += " AND program = ?"
        params.append(program)
    if course is not None:
        query += " AND course = ?"
        params.append(course)
    return sorted((GroupRef(p, int(c), n) for p, c, n in conn.execute(query, params)), key=_group_sort_key)


def get_catalog(conn):
    """Направления -> курсы -> группы:
    [{"code", "name", "courses": [{"course": 1, "groups": ["1 группа", ...]}]}, ...]"""
    names = dict(conn.execute("SELECT code, name FROM programs"))
    catalog = {}
    for g in get_groups(conn):
        program = catalog.setdefault(g.program, {"code": g.program, "name": names.get(g.program, g.program), "courses": {}})
        program["courses"].setdefault(g.course, []).append(g.name)
    return [
        {"code": p["code"], "name": p["name"],
         "courses": [{"course": c, "groups": groups} for c, groups in sorted(p["courses"].items())]}
        for p in sorted(catalog.values(), key=lambda p: p["code"])
    ]


def find_groups(conn, text, program=None, course=None):
    """Группы по вводу пользователя ('10', '10 группа', 'Т2-09-26'); может быть несколько,
    если номер совпадает на разных направлениях или курсах."""
    needle = re.sub(r"\s+", " ", text).strip().lower()
    return [
        g for g in get_groups(conn, program, course)
        if needle in (g.name.lower(), g.short_name.lower())
    ]


def get_program_name(conn, code):
    row = conn.execute("SELECT name FROM programs WHERE code = ?", (code,)).fetchone()
    return row[0] if row else code


# ---------- заметки и дедлайны по предметам (хранятся по id пользователя) ----------

NOTES_LIMIT = 300  # заметок на одного пользователя
NOTE_FIELDS = "id, subject, text, due_date, done, created_at"


def _note_dict(row):
    return {"id": row[0], "subject": row[1] or "", "text": row[2] or "", "due_date": row[3] or None,
            "done": bool(row[4]), "created_at": row[5]}


def list_notes(conn, telegram_id):
    """Заметки пользователя: сначала несделанные, по дате дедлайна (без даты в конце), потом сделанные."""
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(f"SELECT {NOTE_FIELDS} FROM notes WHERE telegram_id = %s", (telegram_id,))
            rows = cur.fetchall()
    else:
        rows = conn.execute(f"SELECT {NOTE_FIELDS} FROM notes WHERE telegram_id = ?", (telegram_id,)).fetchall()
    notes = [_note_dict(r) for r in rows]
    notes.sort(key=lambda n: (n["done"], n["due_date"] is None, n["due_date"] or "", n["id"]))
    return notes


def count_notes(conn, telegram_id):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM notes WHERE telegram_id = %s", (telegram_id,))
            return cur.fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM notes WHERE telegram_id = ?", (telegram_id,)).fetchone()[0]


def add_note(conn, telegram_id, subject, text, due_date=None):
    created = now_local().strftime("%Y-%m-%dT%H:%M:%S")
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("INSERT INTO notes (telegram_id, subject, text, due_date, done, created_at) "
                        "VALUES (%s, %s, %s, %s, 0, %s) RETURNING id", (telegram_id, subject, text, due_date, created))
            return cur.fetchone()[0]
    cur = conn.execute("INSERT INTO notes (telegram_id, subject, text, due_date, done, created_at) "
                       "VALUES (?, ?, ?, ?, 0, ?)", (telegram_id, subject, text, due_date, created))
    conn.commit()
    return cur.lastrowid


def update_note(conn, telegram_id, note_id, **fields):
    """Меняет поля заметки пользователя (subject, text, due_date, done). Возвращает False, если заметки нет."""
    allowed = {"subject", "text", "due_date", "done"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return True
    names = list(fields)
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(f"UPDATE notes SET {', '.join(n + ' = %s' for n in names)} "
                        "WHERE id = %s AND telegram_id = %s", [fields[n] for n in names] + [note_id, telegram_id])
            return cur.rowcount > 0
    cur = conn.execute(f"UPDATE notes SET {', '.join(n + ' = ?' for n in names)} "
                       "WHERE id = ? AND telegram_id = ?", [fields[n] for n in names] + [note_id, telegram_id])
    conn.commit()
    return cur.rowcount > 0


def delete_note(conn, telegram_id, note_id):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute("DELETE FROM notes WHERE id = %s AND telegram_id = %s", (note_id, telegram_id))
            return cur.rowcount > 0
    cur = conn.execute("DELETE FROM notes WHERE id = ? AND telegram_id = ?", (note_id, telegram_id))
    conn.commit()
    return cur.rowcount > 0


_LESSON_KIND = re.compile(r"^(?:(?:Л|Пр|Лаб)\.?\s+)+")
# Где кончается название предмета: преподаватель («Иванов И.»), «Прил.», аудитория, «(для …», «вт - …», цифры.
_SUBJECT_TAIL = re.compile(r"(?:\s+|(?<=[а-яё]))(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.|Прил\.|ауд\.|"
                           r"\(для\s|(?:пн|вт|ср|чт|пт|сб)\s+-\s|\(?\d).*$")


def subject_names(lesson: str):
    """Названия предметов из текста пары: без «Л./Пр.», преподавателя и аудитории.
    «Пр. Философия Баранов В.А. 161мбк» -> ["Философия"]; несколько пар через «;» дают несколько названий."""
    names = []
    for part in (lesson or "").strip().split("\n")[0].split(";"):
        name = _SUBJECT_TAIL.sub("", _LESSON_KIND.sub("", part.strip())).strip(" ,.:-")
        if 3 <= len(name) <= 80 and name[0].isupper():
            names.append(name)
    return names


def get_group_subjects(conn, group: GroupRef, limit=60):
    """Названия предметов из расписания группы (для подсказок в заметках), без повторов."""
    rows = conn.execute(
        "SELECT DISTINCT subject FROM lessons WHERE group_name = ? AND program = ? AND course = ?",
        (group.name, group.program, group.course)).fetchall()
    names = {name for (subject,) in rows for name in subject_names(subject)}
    return sorted(names)[:limit]
