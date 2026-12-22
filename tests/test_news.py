"""«Что нового» в мини-аппе: новости владельца из бота (/news), лента и красные точки «новое»."""
import asyncio
import os
import re
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("BOT_TOKEN", "123:abc")

import news  # noqa: E402
from database import init_db  # noqa: E402

PAGE = open(os.path.join(ROOT, "webapp", "index.html"), encoding="utf-8").read()


def test_parse_title_and_text():
    assert news.parse("Новая кнопка\nТеперь можно X.\nИ ещё Y.") == ("Новая кнопка", "Теперь можно X.\nИ ещё Y.")
    assert news.parse("Новая кнопка | Теперь можно X") == ("Новая кнопка", "Теперь можно X")
    assert news.parse("Только заголовок") == ("Только заголовок", "")
    assert news.parse("   ") is None
    assert len(news.parse("а" * 300)[0]) == news.MAX_TITLE


def test_add_load_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(news, "_built_in", [])
    conn = init_db(str(tmp_path / "n.db"))
    news.add(conn, "Первая", "раз", datetime(2026, 12, 18, 20, 30))
    news.add(conn, "Вторая", "два", datetime(2026, 12, 19, 9, 0))
    items = news.load(conn)
    assert [n["title"] for n in items] == ["Вторая", "Первая"]  # свежие первыми
    assert items[0]["at"] == "2026-12-19T09:00" and items[0]["id"] != items[1]["id"]
    assert [n["title"] for n in news.delete(conn, {2})] == ["Первая"]
    assert [n["title"] for n in news.load(conn)] == ["Вторая"]
    assert news.delete(conn, {5}) == []


def test_same_second_gets_unique_id(tmp_path):
    conn = init_db(str(tmp_path / "n.db"))
    at = datetime(2026, 12, 18, 20, 30)
    news.add(conn, "А", "", at)
    news.add(conn, "Б", "", at)
    ids = [n["id"] for n in news.load(conn)]
    assert len(set(ids)) == 2


def test_old_news_trimmed(tmp_path):
    conn = init_db(str(tmp_path / "n.db"))
    for i in range(news.MAX_NEWS + 5):
        news.add(conn, f"№{i}", "", datetime(2026, 12, 1, 10, i))
    assert len(news.load(conn)) == news.MAX_NEWS


def test_api_news_from_memory(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import build_router
    conn = init_db(str(tmp_path / "n.db"))
    news.add(conn, "Из бота", "текст", datetime(2026, 12, 18, 20, 30))
    app = FastAPI()
    app.include_router(build_router(conn, None))
    items = TestClient(app).get("/api/news").json()["items"]
    assert [n["title"] for n in items] == ["Из бота"]


@pytest.fixture
def owner(tmp_path, monkeypatch):
    import bot
    monkeypatch.setattr(bot, "conn", init_db(str(tmp_path / "a.db")))
    monkeypatch.setattr(bot, "OWNER_ID", "42")
    sent = []

    async def reply_text(text, **kw):
        sent.append(text)

    def call(text):
        message = SimpleNamespace(reply_text=reply_text, text=text, chat=SimpleNamespace(id=42))
        update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=42))
        asyncio.run(bot.news_command(update, SimpleNamespace(args=text.split()[1:])))
        return sent[-1]
    return SimpleNamespace(bot=bot, call=call)


def test_news_command_add_list_del(owner, monkeypatch):
    monkeypatch.setattr(news, "_built_in", [])
    reply = owner.call("/news Новая функция\nКороткое описание.")
    assert "Новая функция" in reply and "/news del 1" in reply
    assert [n["title"] for n in news.load(owner.bot.conn)] == ["Новая функция"]
    assert news.load(owner.bot.conn)[0]["text"] == "Короткое описание."
    assert "1. " in owner.call("/news") and "Новая функция" in owner.call("/news")
    assert "Убрано новостей: 1" in owner.call("/news del 1")
    assert news.load(owner.bot.conn) == []
    assert "пока нет" in owner.call("/news")


def test_built_in_matches_page():
    block = PAGE.split("const NEWS = [")[1].split("\n];")[0]
    assert [n["id"] for n in news.built_in()] == re.findall(r'\bid: "([^"]+)"', block)


def test_del_hides_built_in_news(owner, monkeypatch):
    """Артём: /news del не видел новости, которые идут вместе с приложением."""
    monkeypatch.setattr(news, "_built_in", [{"id": "b", "at": "2026-12-20", "title": "Свежая из кода"},
                                            {"id": "a", "at": "2026-12-05", "title": "Старая из кода"}])
    conn = owner.bot.conn
    news.add(conn, "Из бота", "", datetime(2026, 12, 10, 9, 0))
    listed = owner.call("/news")
    assert "1. 20.12 Свежая из кода\n2. 10.12 Из бота\n3. 05.12 Старая из кода" in listed
    reply = owner.call("/news del 1 2")
    assert "Убрано новостей: 2" in reply and "Свежая из кода" in reply and "Из бота" in reply
    assert news.load(conn) == [] and news.hidden(conn) == ["b"]
    assert [n["id"] for n in news.feed(conn)] == ["a"]
    assert "Вернул новостей: 1" in owner.call("/news back")
    assert [n["id"] for n in news.feed(conn)] == ["b", "a"]


def test_api_news_returns_hidden(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import build_router
    monkeypatch.setattr(news, "_built_in", [{"id": "b", "at": "2026-12-20", "title": "Из кода"}])
    conn = init_db(str(tmp_path / "n.db"))
    news.delete(conn, {1})
    app = FastAPI()
    app.include_router(build_router(conn, None))
    assert TestClient(app).get("/api/news").json() == {"items": [], "hidden": ["b"]}


def test_news_command_owner_only():
    import bot
    src = open(os.path.join(ROOT, "bot.py"), encoding="utf-8").read()
    owner_block = src.split("owner = filters.User")[1].split("application.add_handler(MessageHandler")[0]
    assert '("news", news_command)' in owner_block


def test_static_news_ids_unique_and_dated():
    block = PAGE.split("const NEWS = [")[1].split("];")[0]
    ids = re.findall(r'id: "([^"]+)"', block)
    assert ids and len(ids) == len(set(ids))
    assert len(re.findall(r'at: "\d{4}-\d{2}-\d{2}"', block)) == len(ids)


def test_important_tab_layout():
    main = PAGE.split('<div id="importantMain">')[1].split('<div id="newsList">')[0]
    for pane in ("paneAboutApp", "paneSupport", "aboutPane"):
        assert f'data-pane="{pane}"' in main
        head = re.search(rf'<div id="{pane}" class="imp-screen"(.*?)</h1>', PAGE, re.S)
        assert head and 'class="back-btn about-back' in head.group(1), pane
    # номер для доната и «Скопировать» остались
    assert 'id="copyBtn"' in PAGE and "+7 999 556 75 97" in PAGE


def test_dots_wired():
    assert 'id="importantDot"' in PAGE
    assert 'fetch("/api/news")' in PAGE
    assert "NEWS_FRESH_DAYS" in PAGE and "localStorage" in PAGE
    # жест «назад» с экранов «Важного» ведёт к плиткам
    assert '.querySelectorAll(".imp-screen")].some(isShown)) return () => showAbout(null)' in PAGE


def test_tile_labels_never_wrap():
    # на скриншоте Артёма «О приложении» переносилось на две строки: подпись в одну строку, шрифт подгоняет fitTileLabels
    css = re.search(r"\.imp-label \{(.*?)\}", PAGE, re.S).group(1)
    assert "white-space: nowrap" in css
    assert "repeat(3, minmax(0, 1fr))" in PAGE  # иначе nowrap растягивает плитки за край экрана
    assert PAGE.count('class="imp-label"') == 3
    assert "function fitTileLabels()" in PAGE and 'addEventListener("resize", fitTileLabels)' in PAGE


def test_about_text_bright_and_large():
    css = re.search(r"#paneAboutApp \.info-card p \{(.*?)\}", PAGE, re.S).group(1)
    assert "color: var(--text)" in css and "font-size: 16px" in css


def test_other_tab_has_dot_for_cards_inside():
    # Артём: точка должна быть и на кнопке «Другое», иначе точки на карточках внутри никто не увидит
    tab = re.search(r'<button class="tab-btn" id="tabOther">(.*?)</button>', PAGE, re.S).group(1)
    assert 'id="otherDot"' in tab
    assert 'getElementById("otherDot").hidden' in PAGE


def test_donate_number_looks_the_same_everywhere():
    """Номер для перевода был записан по-разному: «8 999 556 75 97» в «Поддержать» и «+79995567597» под расписанием."""
    assert PAGE.count("+7 999 556 75 97") >= 3  # «Поддержать», под расписанием и после «скопировано»
    assert "8 999 556 75 97" not in PAGE and ">+79995567597<" not in PAGE
