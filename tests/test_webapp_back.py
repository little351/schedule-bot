"""Системный жест «назад» в мини-аппе ведёт на шаг назад, а не сворачивает его (кнопка «Назад» Telegram)."""
import os
import re

PAGE = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webapp", "index.html"),
            encoding="utf-8").read()


def _func(name):
    m = re.search(r"function " + name + r"\([^)]*\) \{.*?\n\}", PAGE, re.S)
    assert m, name
    return m.group(0)


def test_back_button_wired():
    assert "tg.BackButton.onClick(" in PAGE
    assert "bb.show()" in PAGE and "bb.hide()" in PAGE


def test_every_screen_switch_updates_back_button():
    # если переключатель экрана забудет обновить кнопку, жест опять свернёт мини-апп или поведёт не туда
    for name in ("showTab", "showAbout", "showOther"):
        assert "updateBackButton()" in _func(name), name


def test_every_other_screen_has_back_button():
    # шаг назад с экрана «Другого» нажимает его кнопку «‹»: без неё жест увёл бы сразу на «Расписание»
    screens = re.findall(r'<div id="(\w+)" class="other-screen"(.*?)</h1>', PAGE, re.S)
    assert len(screens) >= 8
    for sid, head in screens:
        assert 'class="back-btn' in head, sid
