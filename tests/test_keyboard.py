"""Постоянная клавиатура под полем ввода: кнопки делают то же, что команды, и не мешают вводу группы и даты."""
import asyncio
import os
import sys
from datetime import datetime as datetime_
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOT_TOKEN", "123:abc")


@pytest.fixture
def b(monkeypatch):
    import bot
    monkeypatch.setattr(bot, "OWNER_ID", "42")
    calls = []
    for name in ("week", "week_button", "nweek", "weekdate", "group_command", "app_command", "stats_command", "mark_command",
                 "health_command"):
        async def fake(update, context, name=name):
            calls.append((name, list(context.args or [])))
        monkeypatch.setattr(bot, name, fake)
    monkeypatch.setattr(bot, "find_groups", lambda conn, text: [])
    return bot, calls


def make(user_id, text, chat_type="private"):
    sent = []

    async def reply_text(t, **kw):
        sent.append((t, kw.get("reply_markup")))

    message = SimpleNamespace(text=text, chat=SimpleNamespace(type=chat_type), reply_text=reply_text)
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=user_id),
                             effective_chat=message.chat)
    context = SimpleNamespace(args=None, user_data={}, bot_data={})
    return update, context, sent


def labels(markup):
    return [btn.text for row in markup.keyboard for btn in row]


def test_buttons_run_the_same_handlers(b):
    bot, calls = b
    # KB_NWEEK, KB_GROUP, KB_APP из старой клавиатуры: в новой их нет, но нажатия работают
    for text, name in [(bot.KB_WEEK, "week_button"), (bot.KB_NWEEK, "nweek"), (bot.KB_GROUP, "group_command"),
                       (bot.KB_APP, "app_command")]:
        update, context, _ = make(7, text)
        asyncio.run(bot.handle_message(update, context))
        assert calls[-1] == (name, [])


def test_date_button_then_date_shows_that_week(b):
    bot, calls = b
    update, context, sent = make(7, bot.KB_DATE)
    asyncio.run(bot.handle_message(update, context))
    assert sent[-1][0] == bot.DATE_PROMPT and context.user_data["await_date"]
    update.message.text = "05.10"
    asyncio.run(bot.handle_message(update, context))
    assert calls[-1] == ("weekdate", ["05.10"])


def test_other_button_after_date_button_cancels_waiting(b):
    bot, calls = b
    update, context, _ = make(7, bot.KB_DATE)
    asyncio.run(bot.handle_message(update, context))
    update.message.text = bot.KB_WEEK
    asyncio.run(bot.handle_message(update, context))
    assert calls[-1][0] == "week_button" and "await_date" not in context.user_data


def test_owner_buttons_only_for_owner(b):
    bot, calls = b
    update, context, sent = make(7, bot.KB_STATS)
    asyncio.run(bot.handle_message(update, context))
    assert not calls and sent[-1][0].startswith("Не понял")  # чужому - как обычный текст
    assert bot.KB_STATS not in labels(sent[-1][1])
    for text, name in [(bot.KB_STATS, "stats_command"), (bot.KB_MARK, "mark_command"), (bot.KB_HEALTH, "health_command")]:
        update, context, _ = make(42, text)
        asyncio.run(bot.handle_message(update, context))
        assert calls[-1] == (name, [])


def test_start_shows_keyboard_in_private_chat_only(b):
    bot, _ = b
    update, context, sent = make(7, "/start")
    asyncio.run(bot.start(update, context))
    kb = sent[0][1]
    assert kb.is_persistent and kb.resize_keyboard and bot.KB_WEEK in labels(kb)
    update, context, sent = make(42, "/start")
    asyncio.run(bot.start(update, context))
    assert bot.KB_MARK in labels(sent[0][1])
    update, context, sent = make(7, "/start", chat_type="group")
    asyncio.run(bot.start(update, context))
    assert sent[0][1] is None


def test_group_number_text_still_works(b, monkeypatch):
    bot, _ = b
    group = bot.GroupRef("49.03.01", 1, "Т2-09-26")
    monkeypatch.setattr(bot, "find_groups", lambda conn, text: [group] if text == "Т2-09-26" else [])
    saved = []
    monkeypatch.setattr(bot, "set_user_group", lambda conn, uid, g: saved.append(g))
    update, context, sent = make(7, "Т2-09-26")
    asyncio.run(bot.handle_message(update, context))
    assert saved == [group] and sent[-1][0].startswith("Готово")


def test_owner_button_is_not_taken_as_teacher_password(b):
    bot, calls = b
    update, context, _ = make(42, bot.KB_STATS)
    context.bot_data["mark_password"] = "tok"
    asyncio.run(bot.handle_message(update, context))
    assert calls[-1][0] == "stats_command" and context.bot_data["mark_password"] == "tok"


def test_group_chats_get_no_mini_app_buttons(monkeypatch):
    """В групповом чате Telegram не принимает кнопку мини-аппа: сообщение с ней не отправлялось вовсе (5-8)."""
    import bot
    from database import GroupRef
    group = GroupRef("49.03.04", 1, "10 группа")
    monkeypatch.setattr(bot, "find_groups", lambda conn, text: [group])
    monkeypatch.setattr(bot, "set_user_group", lambda *a: None)

    def has_web_app(markup):
        return any(btn.web_app for row in markup.inline_keyboard for btn in row)

    assert has_web_app(bot.actions_markup()) and not has_web_app(bot.actions_markup(False))
    update, context, sent = make(7, "10", chat_type="group")
    asyncio.run(bot.handle_message(update, context))
    assert "Готово" in sent[-1][0] and not has_web_app(sent[-1][1])
    update, context, sent = make(7, "10")
    asyncio.run(bot.handle_message(update, context))
    assert has_web_app(sent[-1][1])
    update, context, sent = make(7, "/app", chat_type="group")
    asyncio.run(bot.app_command(update, context))
    assert "личке" in sent[-1][0] and sent[-1][1] is None


def test_document_without_file_name_does_not_crash(monkeypatch):
    """Документ без имени от владельца ронял обработчик (5-12): теперь короткий ответ."""
    import bot
    monkeypatch.setattr(bot, "OWNER_ID", "7")
    update, context, sent = make(7, None)
    update.message.document = SimpleNamespace(file_name=None, file_id="x")
    asyncio.run(bot.handle_document(update, context))
    assert "нет имени" in sent[-1][0]


def test_teacher_search_ignores_yo():
    """Поиск преподавателей: «семенов» находит «Семёнова» (3-4)."""
    page = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webapp", "index.html"),
                encoding="utf-8").read()
    assert 'replace(/ё/g, "е")' in page and "nameMatches(t.name, q)" in page


def test_teacher_search_by_words_and_initials():
    """Поиск преподавателей находил только кусок ФИО подряд: «Громов В.А.» и «Василий Громов» не находились."""
    import re
    import shutil
    import subprocess
    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("нет node")
    page = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webapp", "index.html"),
                encoding="utf-8").read()
    code = re.search(r"const searchText = .*?\n}\n", page, re.S).group(0)
    name = "Громов Василий Александрович"
    cases = {"громов в.а.": True, "Громов В.А.": True, "василий громов": True, "громов ва": True,
             "ром": True, "гром вас": True, "громов в.б.": False, "петров": False, "вас вас": False}
    script = code + "".join(
        f"console.log(nameMatches({name!r}, searchText({q!r}.trim())));" for q in cases)
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout.split()
    assert out == ["true" if v else "false" for v in cases.values()], dict(zip(cases, out))


def test_slow_database_does_not_freeze_other_users(monkeypatch):
    """Пока Neon просыпается (секунды), бот отвечает остальным: запрос к базе идёт в отдельном потоке,
    а не останавливает весь бот (выбор группы номером, /week при незагруженном кеше)."""
    import time
    import bot
    from database import GroupRef
    group = GroupRef("49.03.04", 1, "10 группа")

    def slow_set(conn, telegram_id, g):
        time.sleep(0.5)

    def slow_get(conn, telegram_id):
        time.sleep(0.5)
        return None

    monkeypatch.setattr(bot, "find_groups", lambda conn, text: [group])
    monkeypatch.setattr(bot, "set_user_group", slow_set)
    monkeypatch.setattr(bot, "get_user_group", slow_get)

    async def scenario():
        ticks = []

        async def other_users():
            for _ in range(10):
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        update, context, sent = make(7, "10")
        week_update, week_context, week_sent = make(8, "/week")
        started = time.monotonic()
        await asyncio.gather(bot.handle_message(update, context), bot.week(week_update, week_context), other_users())
        assert sent and "Готово" in sent[-1][0] and week_sent[-1][0] == bot.NO_GROUP_MSG
        assert len(ticks) == 10 and ticks[-1] - started < 0.45  # остальные обслуживались, пока база «думала»
    asyncio.run(scenario())


def test_keyboard_has_only_this_week_and_owner_buttons():
    """С 01.01.2027 в клавиатуре одна кнопка «Эта неделя», у владельца ещё его ряд."""
    import bot
    assert labels(bot.main_keyboard()) == [bot.KB_WEEK]
    assert labels(bot.main_keyboard(owner=True)) == [bot.KB_WEEK, bot.KB_STATS, bot.KB_MARK, bot.KB_HEALTH]


def test_old_keyboard_is_replaced_once_after_restart(monkeypatch):
    """Старая клавиатура у людей меняется на новую с первым ответом после перезапуска, дальше не шлётся."""
    import bot
    monkeypatch.setattr(bot, "_keyboard_sent", set())
    update, _, _ = make(7, bot.KB_NWEEK)
    assert labels(bot.keyboard_update_for(update)) == [bot.KB_WEEK]
    assert bot.keyboard_update_for(update) is None
    group_update, _, _ = make(8, bot.KB_WEEK, chat_type="group")
    assert bot.keyboard_update_for(group_update) is None


@pytest.mark.parametrize("day, expected", [(datetime_(2027, 1, 3, 12), "next"), (datetime_(2027, 1, 4, 9), "week"),
                                           (datetime_(2027, 1, 2, 23, 59), "week")])
def test_this_week_button_on_sunday_shows_next_week(monkeypatch, day, expected):
    """В воскресенье по Москве «Эта неделя» показывает следующую неделю, в остальные дни - текущую."""
    import bot
    group = bot.GroupRef("49.03.01", 1, "Т2-09-26")
    calls = []

    async def fake_week(update, context):
        calls.append("week")

    async def fake_send(update, g, sheet, msg, d=None):
        calls.append(("send", sheet, d))

    monkeypatch.setattr(bot, "now_local", lambda: day)
    monkeypatch.setattr(bot, "week", fake_week)
    monkeypatch.setattr(bot, "_send_week", fake_send)
    monkeypatch.setattr(bot, "get_user_group", lambda conn, uid: group)
    monkeypatch.setattr(bot, "get_relative_week_sheet", lambda conn, g, offset: f"sheet+{offset}")
    update, context, _ = make(7, bot.KB_WEEK)
    asyncio.run(bot.week_button(update, context))
    if expected == "week":
        assert calls == ["week"]
    else:
        assert calls == [("send", "sheet+1", datetime_(2027, 1, 4, 12))]
