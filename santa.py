"""«Тайный Санта» для групп: игра на группу за сезон, карточки участников, жеребьёвка по кругу.

Как бережём Neon (база спит, пока к ней не обращаются):
- всё текущего сезона читается один раз за запуск сервера (load() из warm_cache), дальше только память;
- создание игры, жеребьёвка, отмена, напоминание и закрытие пишутся в базу сразу (редкие и важные);
- вступление, выход, удаление, карточки, настройки копятся в памяти и уходят пачкой flush() раз в час
  вместе с остальными накопленными записями и при остановке сервера.

Кто кому дарит, хранится в строке дарящего (target_id) и наружу отдаётся только ему самому.
Функции, которые что-то меняют, возвращают список уведомлений [(telegram_id, текст), ...]: отправляет их бот.
"""
import logging
import secrets
import threading
import time
from datetime import date, datetime, timedelta

from database import PG_DSN, GroupRef, now_local, pg_cursor, pg_session

logger = logging.getLogger(__name__)

NAME_MAX = 40
WISHES_MAX = 500
STOPLIST_MAX = 300
BUDGET_MAX = 40
MIN_PLAYERS = 3
CLOSE_AFTER_DAYS = 14  # после даты обмена игра ещё видна две недели, потом закрывается
MAX_AHEAD_DAYS = 90  # дата обмена не дальше этого
RETRY_SECONDS = 60  # база была недоступна при загрузке: следующая попытка не раньше чем через минуту

GAME_COLUMNS = ["game_key", "season", "program", "course", "group_name", "organizer_id", "budget", "exchange_date",
                "status", "joins_open", "reminded", "created_at", "drawn_at"]
MEMBER_COLUMNS = ["game_key", "telegram_id", "seq", "name", "wishes", "stoplist", "target_id", "active",
                  "joined_at", "updated_at", "username"]
LIVE_STATUSES = ("open", "drawn")

_random = secrets.SystemRandom()


class SantaError(Exception):
    """Действие невозможно; code уходит в мини-апп, текст - человеку."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


class SantaUnavailable(Exception):
    """База недоступна, а игры ещё не загружены в память."""


class _State:
    def __init__(self):
        self.lock = threading.RLock()
        self.loaded = False
        self.tried = None  # когда последний раз не удалось загрузить (None - ещё не пробовали)
        self.games = {}  # game_key -> dict (колонки GAME_COLUMNS)
        self.members = {}  # game_key -> {telegram_id: dict (колонки MEMBER_COLUMNS)}
        self.dirty_games = set()
        self.dirty_members = set()  # (game_key, telegram_id)


_guard = threading.Lock()


def _state(conn):
    state = getattr(conn, "_santa", None)
    if state is None:
        with _guard:
            state = getattr(conn, "_santa", None)
            if state is None:
                state = _State()
                conn._santa = state
    return state


def season_of(day):
    """Сезон - учебный год: декабрь 2026 и январь 2027 - это сезон 2026."""
    return day.year if day.month >= 7 else day.year - 1


def game_key(group: GroupRef, season):
    return f"{season}|{group.program}|{group.course}|{group.name}"


def _now():
    return now_local().strftime("%Y-%m-%dT%H:%M:%S")


def _today():
    return now_local().date()


# --- база ---

def _query(conn, sql, params=()):
    if PG_DSN:
        with pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
            return cur.fetchall() if cur.description else []
    return conn.execute(sql, params).fetchall()


def load(conn):
    """Игры текущего сезона (открытые и после жеребьёвки) и их участники - в память, двумя запросами."""
    state = _state(conn)
    season = season_of(_today())
    statuses = ", ".join(f"'{s}'" for s in LIVE_STATUSES)
    games = _query(conn, f"SELECT {', '.join(GAME_COLUMNS)} FROM santa_games "
                         f"WHERE season = ? AND status IN ({statuses})", (season,))
    members = _query(conn, f"SELECT {', '.join('m.' + c for c in MEMBER_COLUMNS)} FROM santa_members m "
                           f"JOIN santa_games g ON g.game_key = m.game_key "
                           f"WHERE g.season = ? AND g.status IN ({statuses})", (season,))
    with state.lock:
        loaded_games = {row[0]: dict(zip(GAME_COLUMNS, row)) for row in games}
        loaded_members = {key: {} for key in loaded_games}
        for row in members:
            member = dict(zip(MEMBER_COLUMNS, row))
            loaded_members.setdefault(member["game_key"], {})[member["telegram_id"]] = member
        # правки, которые ещё не дошли до базы, свежее прочитанного
        for key in state.dirty_games:
            if key in state.games:
                loaded_games[key] = state.games[key]
        for key, tid in state.dirty_members:
            member = state.members.get(key, {}).get(tid)
            if member:
                loaded_members.setdefault(key, {})[tid] = member
        state.games, state.members = loaded_games, loaded_members
        state.loaded = True
    return len(loaded_games)


def _ensure_loaded(conn):
    state = _state(conn)
    if state.loaded:
        return state
    with state.lock:
        if state.loaded:
            return state
        # time.monotonic() на только что запущенной машине бывает меньше минуты: без None первая загрузка не шла бы
        if state.tried is not None and time.monotonic() - state.tried < RETRY_SECONDS:
            raise SantaUnavailable()
        state.tried = time.monotonic()
    try:
        load(conn)
        state.tried = None
    except Exception:
        logger.exception("не удалось загрузить «Тайного Санту» из базы")
        raise SantaUnavailable()
    return state


def forget(conn):
    """После восстановления из копии: перечитать из базы при следующем обращении (накопленное сначала уходит в базу)."""
    try:
        flush(conn)
    except Exception:
        logger.exception("не удалось сбросить правки «Тайного Санты» перед перечитыванием")
    state = _state(conn)
    with state.lock:
        if not state.dirty_games and not state.dirty_members:
            state.loaded, state.tried, state.games, state.members = False, None, {}, {}


GAME_UPSERT = (f"INSERT INTO santa_games ({', '.join(GAME_COLUMNS)}) VALUES ({', '.join('?' * len(GAME_COLUMNS))}) "
               f"ON CONFLICT (game_key) DO UPDATE SET "
               + ", ".join(f"{c} = excluded.{c}" for c in GAME_COLUMNS[1:]))
MEMBER_UPSERT = (f"INSERT INTO santa_members ({', '.join(MEMBER_COLUMNS)}) "
                 f"VALUES ({', '.join('?' * len(MEMBER_COLUMNS))}) ON CONFLICT (game_key, telegram_id) DO UPDATE SET "
                 + ", ".join(f"{c} = excluded.{c}" for c in MEMBER_COLUMNS[2:]))


def _write(conn, games, members):
    """Строки игр и участников (словари) - в базу одним заходом."""
    if not games and not members:
        return
    game_rows = [[g[c] for c in GAME_COLUMNS] for g in games]
    member_rows = [[m.get(c) for c in MEMBER_COLUMNS] for m in members]
    if PG_DSN:
        with pg_session(), pg_cursor() as cur:
            for row in game_rows:
                cur.execute(GAME_UPSERT.replace("?", "%s"), row)
            for row in member_rows:
                cur.execute(MEMBER_UPSERT.replace("?", "%s"), row)
        return
    with conn.lock:
        for row in game_rows:
            conn.execute(GAME_UPSERT, row)
        for row in member_rows:
            conn.execute(MEMBER_UPSERT, row)
        conn.commit()


def pending(conn):
    state = _state(conn)
    with state.lock:
        return len(state.dirty_games) + len(state.dirty_members)


def flush(conn):
    """Накопленные правки - в базу. Пусто - без обращения к базе. Ошибка - правки остаются и уйдут в следующий раз."""
    state = _state(conn)
    with state.lock:
        dirty_games, dirty_members = state.dirty_games, state.dirty_members
        state.dirty_games, state.dirty_members = set(), set()
        games = [dict(state.games[k]) for k in dirty_games if k in state.games]
        members = [dict(state.members[k][t]) for k, t in dirty_members if t in state.members.get(k, {})]
    if not games and not members:
        return 0
    try:
        _write(conn, games, members)
    except Exception:
        with state.lock:
            state.dirty_games |= dirty_games
            state.dirty_members |= dirty_members
        raise
    return len(games) + len(members)


def _write_now(conn, state, key):
    """Игру и всех её участников - в базу сразу (вызывается под state.lock). Ошибка пробрасывается."""
    game = state.games[key]
    members = list(state.members.get(key, {}).values())
    _write(conn, [game], members)
    state.dirty_games.discard(key)
    state.dirty_members -= {(key, m["telegram_id"]) for m in members}


def _save_ring_now(conn, state, key, old_members):
    """После жеребьёвки любая смена круга (вступил, вышел, удалён) пишется в базу сразу: люди тут же получают
    сообщение «теперь ты даришь …», и перезапуск сервера не должен вернуть старый круг. Не записалось -
    круг в памяти откатывается, сообщения не уходят, человек видит «попробуй позже» (вызывается под state.lock)."""
    try:
        _write_now(conn, state, key)
    except Exception:
        logger.exception("смена круга «Тайного Санты» не записалась в базу, откатываю")
        state.members[key] = old_members
        raise SantaUnavailable()


# --- правила ---

def _clean(text, limit):
    """Одна строка без лишних пробелов (имя, бюджет)."""
    return " ".join(str(text or "").split())[:limit]


def _clean_text(text, limit):
    """Текст карточки: переносы строк остаются, пустые строки подряд схлопываются."""
    lines = [" ".join(line.split()) for line in str(text or "").splitlines()]
    out = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()[:limit]


def _parse_exchange_date(value):
    try:
        day = datetime.strptime(str(value or ""), "%Y-%m-%d").date()
    except ValueError:
        raise SantaError("bad_date", "Укажи дату обмена подарками.")
    today = _today()
    if day < today or day > today + timedelta(days=MAX_AHEAD_DAYS):
        raise SantaError("bad_date", "Дата обмена должна быть не раньше сегодняшней и не дальше чем через 3 месяца.")
    return day.isoformat()


def _expired(game, today=None):
    today = today or _today()
    try:
        exchange = date.fromisoformat(game["exchange_date"])
    except (TypeError, ValueError):
        return False
    return today > exchange + timedelta(days=CLOSE_AFTER_DAYS)


def _live(game):
    return game and game["status"] in LIVE_STATUSES and not _expired(game)


def _active(state, key):
    return {tid: m for tid, m in state.members.get(key, {}).items() if m["active"]}


def _my_game(state, telegram_id, group):
    """Игра, в которой человек участвует (даже если он потом сменил группу), иначе игра его группы."""
    for key, members in state.members.items():
        member = members.get(telegram_id)
        if member and member["active"] and _live(state.games.get(key)):
            return state.games[key]
    if group:
        game = state.games.get(game_key(group, season_of(_today())))
        if _live(game):
            return game
    return None


def _group_label(game):
    return game["group_name"]


def _date_ru(iso):
    try:
        return date.fromisoformat(iso).strftime("%d.%m")
    except (TypeError, ValueError):
        return ""


def _terms(game):
    parts = []
    if game.get("budget"):
        parts.append(f"Бюджет: {game['budget']}.")
    if game.get("exchange_date"):
        parts.append(f"Обмен подарками {_date_ru(game['exchange_date'])}.")
    return " ".join(parts)


def _card(member):
    return {"name": member["name"] or "", "username": member.get("username") or None,
            "wishes": member["wishes"] or "", "stoplist": member["stoplist"] or "", "updated_at": member["updated_at"]}


def _who(member):
    """«Аня Смирнова (@anya)» для сообщений бота: по @username подопечного легко найти в Telegram."""
    username = member.get("username")
    return f"{member['name']} (@{username})" if username else member["name"]


def _clean_username(username):
    username = str(username or "").strip().lstrip("@")
    return username[:32] if username and all(c.isalnum() or c == "_" for c in username) else None


def remember_username(conn, telegram_id, username):
    """@username из подписанных данных Telegram - в строки участника; изменился - уйдёт в базу с пачкой.
    Без обращения к базе: только память."""
    username = _clean_username(username)
    state = _state(conn)
    if not state.loaded:
        return
    with state.lock:
        for key, members in state.members.items():
            member = members.get(telegram_id)
            if member and member.get("username") != username:
                members[telegram_id] = dict(member, username=username)
                state.dirty_members.add((key, telegram_id))


def view(conn, telegram_id, group):
    """Что видит человек на экране «Тайный Санта» (и для плашки на расписании)."""
    state = _ensure_loaded(conn)
    with state.lock:
        game = _my_game(state, telegram_id, group)
        if not game:
            return {"game": None, "can_create": bool(group),
                    "group": group.name if group else None}
        key = game["game_key"]
        active = _active(state, key)
        me = active.get(telegram_id)
        mine = state.members.get(key, {}).get(telegram_id)  # и прежняя карточка, если человек выходил
        same_group = bool(group) and game_key(group, game["season"]) == key
        can_join = not me and same_group and (game["status"] == "open" or bool(game["joins_open"]))
        out = {
            "key": key, "group": game["group_name"], "budget": game["budget"] or "",
            "exchange_date": game["exchange_date"], "status": game["status"], "joins_open": bool(game["joins_open"]),
            "count": len(active), "member": bool(me), "organizer": game["organizer_id"] == telegram_id,
            "can_join": can_join, "min_players": MIN_PLAYERS,
            "my": _card(mine) if mine else None,
            "members": None, "target": None,
        }
        if me:
            out["members"] = [{"id": m["seq"], "name": m["name"] or "Без имени", "username": m.get("username") or None,
                               "me": tid == telegram_id,
                               "organizer": tid == game["organizer_id"],
                               "filled": bool((m["wishes"] or "").strip() or (m["stoplist"] or "").strip())}
                              for tid, m in sorted(active.items(), key=lambda kv: kv[1]["seq"] or 0)]
            target = active.get(me["target_id"]) if me["target_id"] else None
            out["target"] = _card(target) if target else None
        return {"game": out, "can_create": False, "group": group.name if group else None}


def _member_by_seq(state, key, seq):
    for tid, m in _active(state, key).items():
        if m["seq"] == seq:
            return tid, m
    raise SantaError("no_member", "Такого участника уже нет в игре.")


def _game_of(state, telegram_id, group, organizer=False):
    game = _my_game(state, telegram_id, group)
    if not game or not state.members.get(game["game_key"], {}).get(telegram_id, {}).get("active"):
        raise SantaError("not_member", "Ты не участвуешь в игре.")
    if organizer and game["organizer_id"] != telegram_id:
        raise SantaError("not_organizer", "Это может только организатор.")
    return game


def _dirty(state, key, *tids):
    state.dirty_games.add(key)
    state.dirty_members.update((key, tid) for tid in tids)


def create(conn, telegram_id, group, name, budget, exchange_date, username=None):
    if not group:
        raise SantaError("no_group", "Сначала выбери свою группу.")
    name = _clean(name, NAME_MAX)
    if not name:
        raise SantaError("no_name", "Напиши, как тебя зовут в группе.")
    exchange = _parse_exchange_date(exchange_date)
    state = _ensure_loaded(conn)
    with state.lock:
        if _my_game(state, telegram_id, group):
            raise SantaError("exists", "В твоей группе игра уже идёт.")
        season = season_of(_today())
        key = game_key(group, season)
        now = _now()
        members = dict(state.members.get(key, {}))
        for tid, m in members.items():  # отменённая раньше игра группы начинается заново
            members[tid] = dict(m, active=0, target_id=None)
        game = {"game_key": key, "season": season, "program": group.program, "course": group.course,
                "group_name": group.name, "organizer_id": telegram_id, "budget": _clean(budget, BUDGET_MAX),
                "exchange_date": exchange, "status": "open", "joins_open": 1, "reminded": None,
                "created_at": now, "drawn_at": None}
        mine = members.get(telegram_id) or {"game_key": key, "telegram_id": telegram_id, "wishes": "", "stoplist": "",
                                            "joined_at": now, "seq": max((m["seq"] or 0 for m in members.values()), default=0) + 1}
        members[telegram_id] = dict(mine, name=name, active=1, target_id=None, updated_at=now,
                                    username=_clean_username(username))
        # создание пишется сразу: игра группы не должна пропасть при перезапуске сервера
        _write(conn, [game], list(members.values()))
        state.games[key], state.members[key] = game, members
        state.dirty_games.discard(key)
        state.dirty_members -= {(key, tid) for tid in members}
    return []


def join(conn, telegram_id, group, name, username=None):
    name = _clean(name, NAME_MAX)
    if not name:
        raise SantaError("no_name", "Напиши, как тебя зовут в группе.")
    state = _ensure_loaded(conn)
    notices = []
    with state.lock:
        game = _my_game(state, telegram_id, group)
        if not game or not group or game_key(group, game["season"]) != game["game_key"]:
            raise SantaError("no_game", "В твоей группе нет игры.")
        key = game["game_key"]
        members = state.members.setdefault(key, {})
        if members.get(telegram_id, {}).get("active"):
            return notices
        if game["status"] != "open" and not game["joins_open"]:
            raise SantaError("closed", "Организатор закрыл набор.")
        now = _now()
        member = members.get(telegram_id) or {
            "game_key": key, "telegram_id": telegram_id, "wishes": "", "stoplist": "", "joined_at": now,
            "seq": max((m["seq"] or 0 for m in members.values()), default=0) + 1}
        member = dict(member, name=name, active=1, target_id=None, updated_at=now, username=_clean_username(username))
        changed = [telegram_id]
        old_members = dict(members)
        if game["status"] == "drawn":
            # встраиваем в круг: случайный дарящий теперь дарит новичку, а новичок - его прежнему подопечному
            givers = [tid for tid, m in _active(state, key).items() if m["target_id"]]
            giver = _random.choice(givers)
            target = members[giver]["target_id"]
            members[giver] = dict(members[giver], target_id=telegram_id)
            member["target_id"] = target
            changed.append(giver)
            notices.append((giver, f"🎅 Твой подопечный в Тайном Санте поменялся: в игру вступил новый человек. "
                                   f"Теперь ты даришь: {_who(member)}."))
            notices.append((telegram_id, f"🎅 Ты в игре! Ты даришь: {_who(members[target])}. {_terms(game)}"))
        members[telegram_id] = member
        _dirty(state, key, *changed)
        if game["status"] == "drawn":
            _save_ring_now(conn, state, key, old_members)
    return notices


def _drop(conn, state, game, telegram_id, now):
    """Убирает участника; после жеребьёвки его дарящий получает его подопечного. Возвращает уведомления."""
    key = game["game_key"]
    members = state.members[key]
    member = members[telegram_id]
    old_members = dict(members)
    notices = []
    changed = [telegram_id]
    if game["status"] == "drawn":
        if len(_active(state, key)) <= MIN_PLAYERS:
            raise SantaError("too_few", f"После жеребьёвки в игре должно остаться хотя бы {MIN_PLAYERS} человека.")
        giver = next((tid for tid, m in _active(state, key).items() if m["target_id"] == telegram_id), None)
        if giver is not None:
            new_target = member["target_id"]
            members[giver] = dict(members[giver], target_id=new_target)
            changed.append(giver)
            notices.append((giver, f"🎅 Твой подопечный в Тайном Санте поменялся: один участник вышел из игры. "
                                   f"Теперь ты даришь: {_who(members[new_target])}."))
    members[telegram_id] = dict(member, active=0, target_id=None, updated_at=now)
    _dirty(state, key, *changed)
    if game["status"] == "drawn":
        _save_ring_now(conn, state, key, old_members)
    return notices


def leave(conn, telegram_id, group):
    state = _ensure_loaded(conn)
    with state.lock:
        game = _game_of(state, telegram_id, group)
        key = game["game_key"]
        if game["organizer_id"] == telegram_id:
            if len(_active(state, key)) > 1:
                raise SantaError("organizer_leave", "Сначала передай роль организатора другому участнику.")
            # организатор один: игра отменяется, группа может начать новую
            state.members[key][telegram_id] = dict(state.members[key][telegram_id], active=0, updated_at=_now())
            state.games[key] = dict(game, status="cancelled")
            _write_now(conn, state, key)
            del state.games[key]
            state.members.pop(key, None)
            return []
        return _drop(conn, state, game, telegram_id, _now())


def remove(conn, telegram_id, group, member_seq):
    state = _ensure_loaded(conn)
    with state.lock:
        game = _game_of(state, telegram_id, group, organizer=True)
        tid, member = _member_by_seq(state, game["game_key"], member_seq)
        if tid == telegram_id:
            raise SantaError("self", "Себя удалить нельзя: можно выйти из игры, передав роль организатора.")
        notices = _drop(conn, state, game, tid, _now())
    return [(tid, f"Организатор убрал тебя из Тайного Санты группы {_group_label(game)}.")] + notices


def set_organizer(conn, telegram_id, group, member_seq):
    state = _ensure_loaded(conn)
    with state.lock:
        game = _game_of(state, telegram_id, group, organizer=True)
        tid, _ = _member_by_seq(state, game["game_key"], member_seq)
        if tid == telegram_id:
            return []
        state.games[game["game_key"]] = dict(game, organizer_id=tid)
        _dirty(state, game["game_key"])
    return [(tid, f"🎅 Теперь ты организатор Тайного Санты группы {_group_label(game)}.")]


def save_card(conn, telegram_id, group, name, wishes, stoplist):
    name = _clean(name, NAME_MAX)
    if not name:
        raise SantaError("no_name", "Имя не может быть пустым.")
    state = _ensure_loaded(conn)
    with state.lock:
        game = _game_of(state, telegram_id, group)
        key = game["game_key"]
        member = state.members[key][telegram_id]
        state.members[key][telegram_id] = dict(member, name=name, wishes=_clean_text(wishes, WISHES_MAX),
                                               stoplist=_clean_text(stoplist, STOPLIST_MAX), updated_at=_now())
        state.dirty_members.add((key, telegram_id))
    return []


def settings(conn, telegram_id, group, budget=None, exchange_date=None, joins_open=None):
    state = _ensure_loaded(conn)
    with state.lock:
        game = dict(_game_of(state, telegram_id, group, organizer=True))
        if budget is not None:
            game["budget"] = _clean(budget, BUDGET_MAX)
        if exchange_date is not None and exchange_date != game["exchange_date"]:
            game["exchange_date"] = _parse_exchange_date(exchange_date)
            game["reminded"] = None
        if joins_open is not None:
            game["joins_open"] = 1 if joins_open else 0
        state.games[game["game_key"]] = game
        _dirty(state, game["game_key"])
    return []


def make_ring(ids, rng=_random):
    """Круг: перемешать и каждому - следующего. Никто не тянет себя, и нет пар «ты мне - я тебе» (при 3+)."""
    order = list(ids)
    rng.shuffle(order)
    return {giver: order[(i + 1) % len(order)] for i, giver in enumerate(order)}


def draw(conn, telegram_id, group):
    state = _ensure_loaded(conn)
    with state.lock:
        game = _game_of(state, telegram_id, group, organizer=True)
        if game["status"] != "open":
            raise SantaError("already_drawn", "Жеребьёвка уже прошла.")
        key = game["game_key"]
        active = _active(state, key)
        if len(active) < MIN_PLAYERS:
            raise SantaError("too_few", f"Для жеребьёвки нужно хотя бы {MIN_PLAYERS} участника.")
        ring = make_ring(active)
        old_game, old_members = game, dict(state.members[key])
        state.games[key] = dict(game, status="drawn", drawn_at=_now())
        for giver, target in ring.items():
            state.members[key][giver] = dict(state.members[key][giver], target_id=target)
        try:
            _write_now(conn, state, key)  # без записи в базу жеребьёвку не объявляем: перезапуск её бы потерял
        except Exception:
            state.games[key], state.members[key] = old_game, old_members
            raise
        game = state.games[key]
        members = state.members[key]
        return [(giver, f"🎅 Жеребьёвка Тайного Санты в группе {_group_label(game)} прошла!\n\n"
                        f"Ты даришь: {_who(members[target])}.\n{_terms(game)}\n\n"
                        "Пожелания и стоп-лист подопечного - в приложении: «Другое» → «Тайный Санта».")
                for giver, target in ring.items()]


def daily(conn, today=None):
    """Раз в сутки: напоминание за день до обмена и закрытие старых игр. Только из памяти; в базу - если есть что."""
    today = today or _today()
    try:
        state = _ensure_loaded(conn)
    except SantaUnavailable:
        return []
    notices = []
    with state.lock:
        for key, game in list(state.games.items()):
            if _expired(game, today):
                state.games[key] = dict(game, status="closed")
                try:
                    _write_now(conn, state, key)
                except Exception:  # закроется при следующем запуске, остальные игры это не задерживает
                    logger.exception("игра «Тайного Санты» %s не закрылась в базе", key)
                    state.games[key] = game
                    continue
                del state.games[key]
                state.members.pop(key, None)
                continue
            if game["status"] != "drawn" or game["reminded"] == game["exchange_date"]:
                continue
            if game["exchange_date"] != (today + timedelta(days=1)).isoformat():
                continue
            state.games[key] = dict(game, reminded=game["exchange_date"])
            try:
                _write_now(conn, state, key)
            except Exception:
                # отметка «напомнили» не записалась: не напоминаем сейчас, а повторим при следующем запуске,
                # иначе после перезапуска напоминание ушло бы второй раз (или пропало вместе с остальными)
                logger.exception("напоминание «Тайного Санты» %s не записалось в базу, повторю", key)
                state.games[key] = game
                continue
            active = _active(state, key)
            for tid, m in active.items():
                target = active.get(m["target_id"])
                if target:
                    notices.append((tid, f"🎅 Завтра обмен подарками Тайного Санты! Ты даришь: {_who(target)}."))
    return notices


# --- для владельца (/santa): без пар ---

def owner_games(conn):
    state = _ensure_loaded(conn)
    with state.lock:
        out = []
        for key, game in sorted(state.games.items(), key=lambda kv: kv[1]["created_at"] or ""):
            active = _active(state, key)
            organizer = active.get(game["organizer_id"]) or {}
            out.append({"key": key, "group": game["group_name"], "program": game["program"], "course": game["course"],
                        "status": game["status"], "count": len(active), "organizer": organizer.get("name") or "?",
                        "exchange_date": game["exchange_date"],
                        "members": [(m["seq"], m["name"]) for m in sorted(active.values(), key=lambda m: m["seq"] or 0)]})
        return out


def owner_set_organizer(conn, key, member_seq):
    state = _ensure_loaded(conn)
    with state.lock:
        game = state.games.get(key)
        if not game:
            raise SantaError("no_game", "Игры нет.")
        tid, member = _member_by_seq(state, key, member_seq)
        state.games[key] = dict(game, organizer_id=tid)
        _dirty(state, key)
    return [(tid, f"🎅 Теперь ты организатор Тайного Санты группы {_group_label(game)}.")], member["name"]
