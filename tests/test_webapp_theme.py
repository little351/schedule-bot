"""Выбор темы в мини-аппе: как в Telegram (по умолчанию), светлая или тёмная."""
import os
import re

PAGE = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webapp", "index.html"),
            encoding="utf-8").read()


def _block(selector):
    m = re.search(re.escape(selector) + r" \{(.*?)\n  \}", PAGE, re.S)
    assert m, selector
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", m.group(1)))


def test_light_theme_overrides_every_color():
    # переменная без светлого значения осталась бы тёмной на белом фоне
    dark, light = _block(":root"), _block(':root[data-theme="light"]')
    assert set(dark) == set(light)
    for name in ("--bg", "--card", "--text"):
        assert dark[name] != light[name], name


def test_text_colors_follow_theme():
    # красный/зелёный/оранжевый текст берётся из переменных, иначе в светлой теме он плохо читается
    css = PAGE.split("</style>")[0]
    css = re.sub(r":root \{.*?\n  \}", "", css, count=1, flags=re.S)
    for color in ("#ff453a", "#34c759", "#30d158", "#ff9f0a", "#ff6961", "#4da3ff", "#4cd964"):
        assert not re.search(r"(?<![-\w])color:\s*" + color, css), color


def test_theme_applied_before_first_paint():
    # тема ставится в <head>, до разметки, чтобы при открытии не мигала тёмная
    head = PAGE.split("<body>")[0]
    assert "document.documentElement.dataset.theme = themeResolved(themeChoice())" in head
    assert 'return "auto";' in head  # по умолчанию как в Telegram (решение Артёма)


def test_theme_switch_wired():
    assert 'id="themeSeg"' in PAGE
    for t in ("dark", "light", "auto"):
        assert f'data-theme="{t}"' in PAGE
    assert 'localStorage.setItem("theme"' in PAGE
    assert 'tg.onEvent("themeChanged"' in PAGE


def test_theme_card_first_in_other():
    # решение Артёма: выбор темы в самом верху «Другого»
    menu = PAGE.split('<div id="otherMenu">')[1].split('class="menu-card')
    assert 'theme-card' in menu[1].split('"')[0] or menu[1].startswith(' theme-card')


def test_rate_fab_replaces_santa_fab():
    # решение Артёма: на «Расписании» вместо кнопки Санты кнопка «Оценить преподавателя», в цветах темы, иконка Lucide
    assert "santa-fab" not in PAGE and "santaFab" not in PAGE
    fab = re.search(r'<button class="rate-fab".*?</button>', PAGE, re.S).group(0)
    assert "<svg" in fab and "Оценить преподавателя" in fab
    css = re.search(r"\.rate-fab \{(.*?)\}", PAGE, re.S).group(1)
    assert "var(--card)" in css and "var(--text)" in css
    assert 'openNewsTarget("paneTeachers")' in PAGE
    assert 'id="santaMenu"' in PAGE  # Санта остался в «Другом»


def test_santa_target_card_follows_theme():
    # «Ты даришь» в светлой теме была грязно-розовой из-за полупрозрачного градиента поверх белого фона
    css = re.search(r"\.santa-target \{(.*?)\}", PAGE, re.S).group(1)
    assert "gradient" not in css and "rgba" not in css and "var(--santa-hl)" in css
    # условия игры строками, а не одной фразой, которая рвалась посреди «От 500 / рублей»
    terms = re.search(r"function santaTerms\(g\) \{(.*?)\n\}", PAGE, re.S).group(1)
    assert 'join("")' in terms and 'join(", ")' not in terms
    # «Принимать опоздавших»: label.santa-row не должен перебиваться display: block у .santa-card label
    assert re.search(r"\.santa-card label\.santa-row \{[^}]*display: flex", PAGE)


def test_teacher_row_uses_lucide_icon():
    # иконки только Lucide: эмодзи 👤 на iPhone и Android рисуется по-разному
    assert "<span>👤</span>" not in PAGE and 'class="lt-icon"' in PAGE


def test_teachers_above_notes_in_other():
    # решение Артёма: «Преподаватели» в «Другом» выше «Заметок»
    menu = PAGE.split('<div id="otherMenu">')[1]
    assert menu.index('data-screen="paneTeachers"') < menu.index('data-screen="paneNotes"')


def test_teachers_sort_by_rating():
    # Артём: сортировка по оценкам в «Преподавателях»; выбор только на телефоне, база не трогается
    assert 'id="teachersSort"' in PAGE and 'data-sort="rating"' in PAGE and 'data-sort="dept"' in PAGE
    assert 'lsSet("teachersSort"' in PAGE
