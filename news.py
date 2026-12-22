"""Новости владельца для ленты «Что нового» в мини-аппе (команда /news в боте).

Хранятся одной строкой JSON в sync_state под ключом news: читаются из памяти (sync_state загружается при старте
в warm_cache), в базу пишется только добавление или удаление новости. Новости, которые пишутся вместе с кодом,
лежат прямо в webapp/index.html (NEWS), мини-апп показывает оба списка вместе. Убранные владельцем новости из кода
помнит ключ news_hidden (список id), мини-апп получает его вместе с новостями из бота.
"""
import json
import os
import re
from datetime import datetime

from database import get_sync_state, set_sync_state

NEWS_KEY = "news"
HIDDEN_KEY = "news_hidden"
PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp", "index.html")
BUILT_IN_RE = re.compile(r'\{ id: "([^"]+)", at: "([^"]+)", title: "([^"]+)"')
_built_in = None
MAX_NEWS = 30        # старые новости сверх этого числа уходят из ленты сами
MAX_TITLE = 80
MAX_TEXT = 500


def load(conn):
    """Новости из памяти, свежие первыми."""
    try:
        items = json.loads(get_sync_state(conn, NEWS_KEY) or "[]")
    except ValueError:
        return []
    return [n for n in items if isinstance(n, dict) and n.get("id") and n.get("title")]


def parse(text):
    """Текст после /news: первая строка - заголовок, остальное - описание. Без переноса строки можно
    разделить чертой: «Заголовок | текст». Возвращает (заголовок, текст) или None."""
    text = (text or "").strip()
    if not text:
        return None
    if "\n" in text:
        title, _, body = text.partition("\n")
    else:
        title, _, body = text.partition("|")
    title, body = title.strip(), re.sub(r"\n{3,}", "\n\n", body.strip())
    if not title:
        return None
    return title[:MAX_TITLE], body[:MAX_TEXT]


def add(conn, title, text, now=None):
    """Новая новость сверху ленты. id от времени, поэтому новые новости мини-апп всегда считает непрочитанными."""
    now = now or datetime.now()
    items = load(conn)
    new_id = f"tg-{int(now.timestamp())}"
    while any(n["id"] == new_id for n in items):  # две новости в одну секунду
        new_id += "x"
    entry = {"id": new_id, "at": now.strftime("%Y-%m-%dT%H:%M"), "title": title, "text": text}
    items = [entry] + items
    set_sync_state(conn, NEWS_KEY, json.dumps(items[:MAX_NEWS], ensure_ascii=False))
    return entry


def built_in():
    """Новости из кода (NEWS в webapp/index.html): id, дата, заголовок. Файл читается один раз за процесс."""
    global _built_in
    if _built_in is None:
        try:
            with open(PAGE_PATH, encoding="utf-8") as f:
                block = f.read().split("const NEWS = [", 1)[1].split("\n];", 1)[0]
        except (OSError, IndexError):
            block = ""
        _built_in = [{"id": i, "at": at, "title": title} for i, at, title in BUILT_IN_RE.findall(block)]
    return _built_in


def hidden(conn):
    """id новостей из кода, которые владелец убрал: мини-апп их не показывает."""
    try:
        ids = json.loads(get_sync_state(conn, HIDDEN_KEY) or "[]")
    except ValueError:
        return []
    return [i for i in ids if isinstance(i, str)]


def feed(conn):
    """Вся лента, как в мини-аппе: новости из бота и из кода без убранных, свежие первыми."""
    gone = set(hidden(conn))
    items = load(conn) + [n for n in built_in() if n["id"] not in gone]
    return sorted(items, key=lambda n: n["at"], reverse=True)


def delete(conn, numbers):
    """Убрать новости с номерами из списка /news (с 1). Новость из бота удаляется, новость из кода скрывается
    (её можно вернуть: restore). Возвращает убранные новости."""
    removed = [n for i, n in enumerate(feed(conn), 1) if i in numbers]
    ids = {n["id"] for n in removed}
    items = load(conn)
    left = [n for n in items if n["id"] not in ids]
    if len(left) != len(items):
        set_sync_state(conn, NEWS_KEY, json.dumps(left, ensure_ascii=False))
    from_code = [n["id"] for n in built_in() if n["id"] in ids]
    if from_code:
        set_sync_state(conn, HIDDEN_KEY, json.dumps(hidden(conn) + from_code))
    return removed


def restore(conn):
    """Вернуть в ленту все убранные новости из кода. Возвращает их число."""
    gone = set(hidden(conn))
    if gone:
        set_sync_state(conn, HIDDEN_KEY, "[]")
    return sum(n["id"] in gone for n in built_in())
