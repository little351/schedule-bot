"""«Тайный Санта»: правила игры, анонимность пар, починка круга и экономия обращений к базе."""
import os
import sys
import time
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import santa  # noqa: E402
from database import GroupRef, init_db, set_user_group  # noqa: E402
from routes import build_router  # noqa: E402
from tests.test_notes import TOKEN, init_data  # noqa: E402

GROUP = GroupRef("49.03.04", 1, "Т1-01-25")
OTHER = GroupRef("49.03.04", 1, "Т1-02-25")


def soon(days=10):
    return (santa._today() + timedelta(days=days)).isoformat()


class Env:
    def __init__(self, tmp_path, name="santa.db"):
        self.path = str(tmp_path / name)
        self.conn = init_db(self.path)
        self.sent = []

        async def notify(chat_id, text):
            self.sent.append((chat_id, text))

        app = FastAPI()
        app.include_router(build_router(self.conn, TOKEN, notify=notify, bot_username=lambda: "test_bot"))
        self.client = TestClient(app)
        self.client.__enter__()  # один цикл событий на все запросы: уведомления уходят в фоне

    def close(self):
        self.client.__exit__(None, None, None)

    def post(self, user, path, **body):
        return self.client.post(f"/api/santa{path}", json=body, headers={"X-Init-Data": init_data(user)})

    def view(self, user):
        r = self.client.get("/api/santa", headers={"X-Init-Data": init_data(user)})
        assert r.status_code == 200, r.text
        return r.json()

    def wait_sent(self, count):
        for _ in range(100):
            if len(self.sent) >= count:
                return
            time.sleep(0.02)
        raise AssertionError(f"ждали {count} уведомлений, пришло {len(self.sent)}: {self.sent}")


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    for user in range(1, 7):
        set_user_group(e.conn, user, GROUP)
    set_user_group(e.conn, 99, OTHER)
    yield e
    e.close()


def ring_of(conn, key):
    members = santa._state(conn).members[key]
    return {tid: m["target_id"] for tid, m in members.items() if m["active"]}


def assert_single_ring(ring):
    assert ring and all(giver != target for giver, target in ring.items())
    assert set(ring.values()) == set(ring)  # каждый получает ровно один подарок
    seen, current = set(), next(iter(ring))
    while current not in seen:
        seen.add(current)
        current = ring[current]
    assert seen == set(ring)  # один общий круг, без отдельных кружков
    if len(ring) >= 3:
        assert all(ring[ring[g]] != g for g in ring)  # нет пар «ты мне - я тебе»


def start_game(env, players=3):
    assert env.post(1, "/create", name="Артём", budget="до 500 ₽", exchange_date=soon()).status_code == 200
    for user in range(2, players + 1):
        assert env.post(user, "/join", name=f"Игрок {user}").status_code == 200
    return santa.game_key(GROUP, santa.season_of(santa._today()))


def test_ring_never_self_and_single_cycle():
    for n in range(3, 30):
        assert_single_ring(santa.make_ring(range(n)))


def test_create_join_and_what_others_see(env):
    assert env.view(1) == {"game": None, "can_create": True, "group": GROUP.name, "invite": "https://t.me/test_bot?start=santa"}
    start_game(env, players=2)
    game = env.view(3)["game"]  # из группы, но ещё не вступил: видит игру и число участников, но не карточки
    assert game["can_join"] and game["count"] == 2 and game["members"] is None and game["target"] is None
    assert env.view(99)["game"] is None and env.view(99)["can_create"]  # другая группа игры не видит
    r = env.post(99, "/join", name="Чужой")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "no_game"
    mine = env.view(2)["game"]
    assert mine["member"] and not mine["organizer"]
    assert [m["name"] for m in mine["members"]] == ["Артём", "Игрок 2"]
    # во второй раз игру для той же группы не создать
    assert env.post(3, "/create", name="Ещё", exchange_date=soon()).json()["detail"]["code"] == "exists"


def test_only_organizer_manages_and_draw_needs_three(env):
    start_game(env, players=2)
    assert env.post(2, "/draw").json()["detail"]["code"] == "not_organizer"
    assert env.post(2, "/remove", member=1).json()["detail"]["code"] == "not_organizer"
    assert env.post(1, "/draw").json()["detail"]["code"] == "too_few"
    env.post(3, "/join", name="Игрок 3")
    assert env.post(1, "/draw").status_code == 200
    env.wait_sent(3)
    assert sorted(chat for chat, _ in env.sent) == [1, 2, 3]
    assert all("Ты даришь:" in text for _, text in env.sent)


def test_pairs_stay_secret(env):
    key = start_game(env, players=5)
    env.post(1, "/draw")
    ring = ring_of(env.conn, key)
    assert_single_ring(ring)
    names = {1: "Артём", 2: "Игрок 2", 3: "Игрок 3", 4: "Игрок 4", 5: "Игрок 5"}
    for user in names:
        response = env.client.get("/api/santa", headers={"X-Init-Data": init_data(user)})
        data = response.json()["game"]
        assert data["target"]["name"] == names[ring[user]]
        # в ответе нет ни telegram_id, ни чужих пар: только своя карточка и подопечный
        assert "target_id" not in response.text and "telegram_id" not in response.text
        assert all(set(m) == {"id", "name", "username", "me", "organizer", "filled"} for m in data["members"])
    assert env.post(1, "/draw").json()["detail"]["code"] == "already_drawn"


def test_remove_after_draw_changes_only_one_pair(env):
    key = start_game(env, players=5)
    env.post(1, "/draw")
    env.wait_sent(5)
    env.sent.clear()
    before = ring_of(env.conn, key)
    victim = 4
    giver = next(g for g, t in before.items() if t == victim)
    seq = next(m["id"] for m in env.view(1)["game"]["members"] if m["name"] == "Игрок 4")
    assert env.post(1, "/remove", member=seq).status_code == 200
    after = ring_of(env.conn, key)
    assert_single_ring(after)
    assert victim not in after and after[giver] == before[victim]
    assert {g: t for g, t in after.items() if g != giver} == {g: t for g, t in before.items() if g not in (giver, victim)}
    env.wait_sent(2)
    assert {chat for chat, _ in env.sent} == {victim, giver}
    assert env.view(victim)["game"]["can_join"] is True  # вернуться может, если набор открыт


def test_late_join_after_draw_and_closing_joins(env):
    key = start_game(env, players=3)
    env.post(1, "/draw")
    env.wait_sent(3)
    env.sent.clear()
    assert env.post(4, "/join", name="Опоздавший").status_code == 200
    ring = ring_of(env.conn, key)
    assert_single_ring(ring) and len(ring) == 4
    env.wait_sent(2)  # новичку - его подопечный, одному Санте - смена подопечного
    assert 4 in {chat for chat, _ in env.sent}
    env.post(1, "/settings", joins_open=False)
    assert env.post(5, "/join", name="Поздно").json()["detail"]["code"] == "closed"


def test_cannot_shrink_below_three_after_draw(env):
    start_game(env, players=3)
    env.post(1, "/draw")
    assert env.post(2, "/leave").json()["detail"]["code"] == "too_few"


def test_organizer_rules(env):
    start_game(env, players=3)
    assert env.post(1, "/leave").json()["detail"]["code"] == "organizer_leave"
    seq = next(m["id"] for m in env.view(1)["game"]["members"] if m["name"] == "Игрок 2")
    assert env.post(1, "/organizer", member=seq).status_code == 200
    assert env.view(2)["game"]["organizer"] and not env.view(1)["game"]["organizer"]
    assert env.post(1, "/leave").status_code == 200
    assert env.view(1)["game"]["can_join"]


def test_lonely_organizer_cancels_and_group_can_start_again(env):
    start_game(env, players=1)
    assert env.post(1, "/leave").status_code == 200
    assert env.view(2)["game"] is None and env.view(2)["can_create"]
    assert env.post(2, "/create", name="Новый", exchange_date=soon()).status_code == 200
    game = env.view(2)["game"]
    assert game["organizer"] and game["count"] == 1


def test_card_is_cleaned_and_limited(env):
    start_game(env, players=1)
    env.post(1, "/card", name="  Артём   К.  ", wishes="книги\n\n\n\nноски" + "х" * 1000, stoplist="  сладкое  ")
    my = env.view(1)["game"]["my"]
    assert my["name"] == "Артём К." and my["stoplist"] == "сладкое"
    assert my["wishes"].startswith("книги\n\nноски") and len(my["wishes"]) == santa.WISHES_MAX
    assert env.post(1, "/card", name=" ").json()["detail"]["code"] == "no_name"


def test_bad_dates_are_rejected(env):
    past = (santa._today() - timedelta(days=1)).isoformat()
    for value in ("", "завтра", past, soon(santa.MAX_AHEAD_DAYS + 1)):
        assert env.post(1, "/create", name="А", exchange_date=value).json()["detail"]["code"] == "bad_date"


def test_needs_signed_data(env):
    assert env.client.get("/api/santa").status_code == 403
    assert env.client.post("/api/santa/join", json={"name": "x"}).status_code == 403


def test_database_is_touched_rarely(env, monkeypatch):
    """Чтения - только при загрузке; создание и жеребьёвка пишут сразу, остальное - одной пачкой."""
    reads, writes = [], []
    real_query, real_write = santa._query, santa._write
    monkeypatch.setattr(santa, "_query", lambda *a: reads.append(1) or real_query(*a))
    monkeypatch.setattr(santa, "_write", lambda *a: writes.append(1) or real_write(*a))
    key = start_game(env, players=4)
    for user in range(1, 5):
        env.post(user, "/card", name=f"Имя {user}", wishes="что угодно", stoplist="")
        env.view(user)
    env.post(1, "/settings", budget="до 700 ₽")
    assert len(reads) == 2  # один раз загрузили (две таблицы), дальше всё из памяти
    assert len(writes) == 1  # только создание игры
    assert santa.pending(env.conn) > 0
    assert santa.flush(env.conn) > 0 and len(writes) == 2
    assert santa.flush(env.conn) == 0 and len(writes) == 2  # пусто - к базе не идём
    env.post(1, "/draw")
    assert len(writes) == 3

    # после перезапуска сервера всё на месте
    restarted = init_db(env.path)
    santa.load(restarted)
    assert ring_of(restarted, key) == ring_of(env.conn, key)
    assert santa._state(restarted).games[key]["budget"] == "до 700 ₽"
    assert santa._state(restarted).members[key][3]["name"] == "Имя 3"


def test_database_down_gives_503_and_retries_later(env, monkeypatch):
    def broken(*args):
        raise RuntimeError("Neon спит")
    monkeypatch.setattr(santa, "_query", broken)
    r = env.client.get("/api/santa", headers={"X-Init-Data": init_data(1)})
    assert r.status_code == 503
    # повторная попытка не раньше чем через минуту: база не дёргается на каждом открытии
    calls = []
    monkeypatch.setattr(santa, "_query", lambda *a: calls.append(1) or broken())
    assert env.client.get("/api/santa", headers={"X-Init-Data": init_data(1)}).status_code == 503
    assert calls == []


def test_daily_reminder_once_and_closing(env, monkeypatch):
    key = start_game(env, players=3)
    env.post(1, "/draw")
    exchange = santa._state(env.conn).games[key]["exchange_date"]
    day_before = santa.date.fromisoformat(exchange) - timedelta(days=1)
    assert santa.daily(env.conn, today=day_before - timedelta(days=1)) == []
    notices = santa.daily(env.conn, today=day_before)
    assert sorted(chat for chat, _ in notices) == [1, 2, 3] and all("Завтра" in t for _, t in notices)
    assert santa.daily(env.conn, today=day_before) == []  # второй вызов в тот же день не дублирует
    after = santa.date.fromisoformat(exchange) + timedelta(days=santa.CLOSE_AFTER_DAYS + 1)
    santa.daily(env.conn, today=after)
    assert key not in santa._state(env.conn).games
    restarted = init_db(env.path)
    santa.load(restarted)
    assert key not in santa._state(restarted).games  # закрытая игра больше не читается из базы


def test_backup_keeps_santa(env):
    import bot
    from database import export_backup, import_backup
    start_game(env, players=3)
    env.post(2, "/card", name="Игрок 2", wishes="чай", stoplist="")
    data = export_backup(env.conn)  # перед копией накопленное уходит в базу
    assert len(data["tables"]["santa_games"]) == 1 and len(data["tables"]["santa_members"]) == 3
    assert any(m["wishes"] == "чай" for m in data["tables"]["santa_members"])
    target = init_db(env.path.replace(".db", "-copy.db"))
    assert import_backup(target, data)["santa_members"] == 3
    assert "Тайного Санты" in bot.BACKUP_TITLES["santa_members"]


def test_member_moves_to_other_group_but_stays_in_game(env):
    start_game(env, players=3)
    set_user_group(env.conn, 2, OTHER)
    game = env.view(2)["game"]
    assert game["member"] and game["group"] == GROUP.name


def test_bot_button_opens_santa_screen():
    os.environ.setdefault("BOT_TOKEN", "123:abc")
    import bot
    url = bot.santa_markup().inline_keyboard[0][0].web_app.url
    assert "screen=santa" in url and "src=santa" in url


def test_first_load_works_right_after_machine_start(env, monkeypatch):
    """Ошибка из CI: на свежей машине time.monotonic() меньше минуты, и первая загрузка считалась «повтором»."""
    monkeypatch.setattr(santa.time, "monotonic", lambda: 5.0)
    assert env.view(1)["can_create"] is True


def signed(user_id, username):
    """initData с @username, как его выдаёт Telegram."""
    import hashlib, hmac, json
    from urllib.parse import urlencode
    params = {"auth_date": str(int(time.time())),
              "user": json.dumps({"id": user_id, "first_name": "Т", "username": username})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return {"X-Init-Data": urlencode(params)}


def test_usernames_in_list_target_card_and_bot_messages(env):
    names = {1: "artem_k", 2: "anya_s", 3: None}
    def post(user, path, **body):
        headers = signed(user, names[user]) if names[user] else {"X-Init-Data": init_data(user)}
        return env.client.post(f"/api/santa{path}", json=body, headers=headers)
    key = santa.game_key(GROUP, santa.season_of(santa._today()))
    assert post(1, "/create", name="Артём", exchange_date=soon()).status_code == 200
    post(2, "/join", name="Аня")
    post(3, "/join", name="Илья")  # у кого нет @username, показывается только имя
    members = {m["name"]: m["username"] for m in env.view(3)["game"]["members"]}
    assert members == {"Артём": "artem_k", "Аня": "anya_s", "Илья": None}
    post(1, "/draw")
    env.wait_sent(3)
    ring = ring_of(env.conn, key)
    by_id = {1: ("Артём", "artem_k"), 2: ("Аня", "anya_s"), 3: ("Илья", None)}
    for chat, text in env.sent:
        name, username = by_id[ring[chat]]
        assert f"Ты даришь: {name}" + (f" (@{username})" if username else ".") in text
    giver = next(g for g, t in ring.items() if t == 2)
    assert env.view(giver)["game"]["target"]["username"] == "anya_s"


def test_username_change_is_remembered_without_database(env, monkeypatch):
    start_game(env, players=3)
    writes = []
    real_write = santa._write
    monkeypatch.setattr(santa, "_write", lambda *a: writes.append(1) or real_write(*a))
    env.client.get("/api/santa", headers=signed(2, "new_name"))
    env.client.get("/api/santa", headers=signed(2, "new_name"))
    assert writes == []  # только память, в базу уйдёт с пачкой
    assert {m["username"] for m in env.view(1)["game"]["members"]} >= {"new_name"}
    santa.flush(env.conn)
    restarted = init_db(env.path)
    santa.load(restarted)
    key = santa.game_key(GROUP, santa.season_of(santa._today()))
    assert santa._state(restarted).members[key][2]["username"] == "new_name"
    # пришёл кто-то с мусором вместо username - не сохраняем
    assert santa._clean_username("@bad name!") is None and santa._clean_username("@ok_name") == "ok_name"


def test_old_database_gets_username_column(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE santa_members (game_key TEXT NOT NULL, telegram_id INTEGER NOT NULL, seq INTEGER, "
                "name TEXT, wishes TEXT, stoplist TEXT, target_id INTEGER, active INTEGER, joined_at TEXT, "
                "updated_at TEXT, PRIMARY KEY (game_key, telegram_id))")
    raw.commit()
    raw.close()
    conn = init_db(path)
    assert "username" in {row[1] for row in conn.execute("PRAGMA table_info(santa_members)")}


def test_ring_changes_after_draw_are_saved_at_once(env):
    """Вступление, выход и удаление после жеребьёвки сразу в базе: перезапуск сервера (даже аварийный, без пачки)
    не возвращает старый круг, о котором люди уже получили сообщения."""
    key = start_game(env, players=4)
    env.post(1, "/draw")
    assert env.post(5, "/join", name="Опоздавший").status_code == 200
    restarted = init_db(env.path)
    santa.load(restarted)
    assert ring_of(restarted, key) == ring_of(env.conn, key) and 5 in ring_of(restarted, key)

    assert env.post(2, "/leave").status_code == 200
    seq = santa._state(env.conn).members[key][3]["seq"]
    assert env.post(1, "/remove", member=seq).status_code == 200
    restarted = init_db(env.path)
    santa.load(restarted)
    ring = ring_of(restarted, key)
    assert ring == ring_of(env.conn, key) and set(ring) == {1, 4, 5}
    assert_single_ring(ring)


def test_ring_change_rolls_back_when_database_is_down(env, monkeypatch):
    """База не записала смену круга: круг в памяти прежний, сообщения не уходят, человек видит «позже»."""
    key = start_game(env, players=4)
    env.post(1, "/draw")
    env.wait_sent(4)
    before, sent = ring_of(env.conn, key), len(env.sent)

    def broken(*args):
        raise RuntimeError("Neon недоступен")
    monkeypatch.setattr(santa, "_write", broken)
    assert env.post(5, "/join", name="Опоздавший").status_code == 503
    assert env.post(2, "/leave").status_code == 503
    assert ring_of(env.conn, key) == before
    time.sleep(0.1)
    assert len(env.sent) == sent  # никому не написали о подопечном, которого нет


def test_daily_reminder_is_retried_when_database_is_down(env, monkeypatch):
    """Напоминание, отметка о котором не записалась, не теряется: при следующем запуске оно уходит."""
    key = start_game(env, players=3)
    env.post(1, "/draw")
    exchange = santa._state(env.conn).games[key]["exchange_date"]
    day_before = santa.date.fromisoformat(exchange) - timedelta(days=1)
    real_write = santa._write

    def broken(*args):
        raise RuntimeError("Neon недоступен")
    monkeypatch.setattr(santa, "_write", broken)
    assert santa.daily(env.conn, today=day_before) == []
    after = santa.date.fromisoformat(exchange) + timedelta(days=santa.CLOSE_AFTER_DAYS + 1)
    assert santa.daily(env.conn, today=after) == [] and key in santa._state(env.conn).games  # закрытие тоже подождёт
    monkeypatch.setattr(santa, "_write", real_write)
    assert sorted(chat for chat, _ in santa.daily(env.conn, today=day_before)) == [1, 2, 3]
    assert santa.daily(env.conn, today=day_before) == []
