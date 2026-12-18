"""Новости владельца для ленты «Что нового» в мини-аппе (команда /news в боте).

Хранятся одной строкой JSON в sync_state под ключом news: читаются из памяти (sync_state загружается при старте
в warm_cache), в базу пишется только добавление или удаление новости. Новости, которые пишутся вместе с кодом,
лежат прямо в webapp/index.html (NEWS), мини-апп показывает оба списка вместе.
"""
import json
import re
from datetime import datetime

from database import get_sync_state, set_sync_state

NEWS_KEY = "news"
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


def delete(conn, numbers):
    """Убрать новости с номерами из списка /news (с 1). Возвращает число убранных."""
    items = load(conn)
    left = [n for i, n in enumerate(items, 1) if i not in numbers]
    if len(left) != len(items):
        set_sync_state(conn, NEWS_KEY, json.dumps(left, ensure_ascii=False))
    return len(items) - len(left)
