"""Расписание зачётов и экзаменов (сессия).

Файлы сессии устроены иначе, чем обычное расписание, поэтому разбираются здесь, а не в schedule_parsers:
правка парсеров обычного расписания меняет parsed_version, и бот заново качает из Neon все подгруженные файлы.

Два вида файлов (оба «Расписание зачетов/экзаменов ...»):
- тренерский факультет: строка с настоящими датами по колонке на день, строка на группу, группа - номер
  («10» -> «10 группа») или код («Т1-04-26»), в одном файле бывает два направления;
- остальные факультеты и магистратура: даты текстом «22.12.2026 вторник» над несколькими колонками,
  группа одна и записана в шапке («группы СГ2-1-25»), в колонке группы стоит «1».
В ячейке дня: «10.40 З», «13.00 Э», «З 10.40», «14.50 К/р». У одного предмета бывает несколько событий
(консультация и экзамен).

Источники, от младшего к старшему: файлы репозитория (exam_files/), файлы в базе (таблица exam_files:
загруженные владельцем, позже подгрузка с сайта вуза). Из базы при старте читается только готовый разбор
(несколько КБ на файл), дальше всё из памяти.
"""
import datetime as dt
import gzip
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from urllib.parse import parse_qs, urlparse

from database import GroupRef, get_groups, get_sync_state, now_local, list_exam_parsed, save_exam_file, set_sync_state
from schedule_parsers.common import GROUP_CODE_RE, extract_meta, master_codes
from schedule_parsers.sheets import SPREADSHEET_EXTENSIONS, open_workbook

logger = logging.getLogger(__name__)

EXAMS_DIR = "exam_files"

# тип события: (код, как писать в плашке, как писать в списке, красный ли)
KINDS = {
    "zachet": ("ЗАЧЁТ", "Зачёт"),
    "difzachet": ("ДИФ. ЗАЧЁТ", "Диф. зачёт"),
    "exam": ("ЭКЗАМЕН", "Экзамен"),
    "coursework": ("ЗАЩИТА КУРСОВОЙ", "Защита курсовой"),
    "consult": ("КОНСУЛЬТАЦИЯ", "Консультация"),
}
# консультация - не испытание: она серая, и по ней не решается, идёт ли у группы сессия
TEST_KINDS = {"zachet", "difzachet", "exam", "coursework"}

_KIND_CODES = {"з": "zachet", "дз": "difzachet", "э": "exam", "к": "consult", "кр": "coursework", "кп": "coursework"}
_TIME_RE = re.compile(r"(?<!\d)(\d{1,2})[.:,](\d{2})(?!\d)")
_TEXT_DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
_COURSE_WORDS = {"перв": 1, "втор": 2, "трет": 3, "четв": 4, "пят": 5, "шест": 6}
_COURSE_WORD_RE = re.compile(r"курс\s*:?\s*(перв|втор|трет|четв|пят|шест)\w*", re.IGNORECASE)
_PROGRAM_CODE_RE = re.compile(r"\b\d{2}\.0[345]\.\d{2}\b")
_TITLE_RE = re.compile(r"расписани\w*\s+(зач[её]т|экзамен|сесси)", re.IGNORECASE)
_LATIN_TO_CYRILLIC = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


def _kind_from_code(text):
    key = re.sub(r"[\s./\\]", "", text.lower())
    return _KIND_CODES.get(key)


def _kind_from_column(text):
    """Тип по колонке «Отчетность»: «Зачет», «экзамен», «Диф. зачет», «зачет, курсовая работа»."""
    t = text.lower()
    if "диф" in t:
        return "difzachet"
    if "экзам" in t:
        return "exam"
    if "зач" in t:
        return "zachet"
    if "курсов" in t:
        return "coursework"
    return None


def parse_event(text, fallback_kind=None):
    """«10.40 З» / «З 10.40» / «13.00  Д.з» -> ("10:40", "zachet"); None, если в ячейке нет времени."""
    m = _TIME_RE.search(text)
    if not m:
        return None
    hours, minutes = int(m.group(1)), int(m.group(2))
    if hours > 23 or minutes > 59:
        return None
    rest = (text[:m.start()] + " " + text[m.end():]).strip()
    kind = _kind_from_code(rest) if rest else None
    return f"{hours:02d}:{minutes:02d}", kind or fallback_kind or "zachet"


def _norm(name):
    """Название группы для сравнения: латиница -> кириллица, без пробелов, заглавными."""
    return re.sub(r"\s+", "", str(name)).upper().translate(_LATIN_TO_CYRILLIC)


def _header(sheet):
    """Строка шапки таблицы (с «Отчетность») и номера нужных колонок, или None."""
    for r, c, text in sheet.cells(30):
        if text.lower().startswith("отчетност") or text.lower().startswith("отчётност"):
            row = r
            break
    else:
        return None
    cols = {"rooms": []}
    for c in range(1, sheet.max_col + 1):
        t = sheet.text(row, c).lower()
        if not t:
            continue
        if t.startswith("наименование"):
            cols["subject"] = c
        elif t.startswith("отч"):
            cols["kind"] = c
        elif t.startswith("аудитор"):
            cols["rooms"].append(c)
        elif t.startswith("ф.и.о") or "преподават" in t:
            cols["teacher"] = c
        elif "групп" in t:
            cols["group"] = c
        elif t.startswith("календар"):
            cols["dates_from"] = c
    if "subject" not in cols or "dates_from" not in cols:
        return None
    return row, cols


def _date_columns(sheet, header_row, first_col):
    """{колонка: дата} из 1-3 строк под шапкой: настоящие даты или текст «22.12.2026 вторник»."""
    for r in range(header_row, header_row + 4):
        found = {}
        for c in range(first_col, sheet.max_col + 1):
            d = sheet.as_datetime(r, c)
            if d is None:
                m = _TEXT_DATE_RE.search(sheet.text(r, c))
                if m:
                    try:
                        d = dt.datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)))
                    except ValueError:
                        d = None
            if d is not None and d.year > 2000:
                found[c] = d.date()
        if found:
            return r, found
    return None, {}


def _course(sheet, meta_course, max_rows):
    if meta_course:
        return meta_course
    for _, _, text in sheet.cells(max_rows):
        m = _COURSE_WORD_RE.search(text)
        if m:
            return _COURSE_WORDS[m.group(1).lower()]
    return None


def _header_groups(sheet, max_rows):
    """Коды групп из шапки, в том числе «С3-11А-26» и магистратура «МП-17-26»."""
    codes = []
    for _, _, text in sheet.cells(max_rows):
        if "групп" not in text.lower():
            continue
        tail = text[text.lower().rfind("групп"):]
        for code in GROUP_CODE_RE.findall(tail.upper()) + master_codes(tail.upper()):
            if code not in codes:
                codes.append(code)
    return codes


def is_exam_title(text):
    return bool(_TITLE_RE.search(text or ""))


def parse_sheet(sheet):
    found = _header(sheet)
    if not found:
        return []
    header_row, cols = found
    date_row, dates = _date_columns(sheet, header_row, cols["dates_from"])
    if not dates:
        return []
    meta = extract_meta(sheet, max_rows=header_row)
    programs = []
    for _, _, text in sheet.cells(header_row):
        programs.extend(code for code in _PROGRAM_CODE_RE.findall(text) if code not in programs)
    course = _course(sheet, meta.course, header_row)
    header_groups = _header_groups(sheet, header_row)
    date_cols = sorted(dates)

    def date_of(col):
        # событие пишут в любую колонку под датой (дата объединена над несколькими колонками)
        best = None
        for c in date_cols:
            if c <= col:
                best = c
        return dates[best] if best is not None else None

    records = []
    subject = kind_text = ""
    for r in range(date_row + 1, sheet.max_row + 1):
        first = " ".join(sheet.text(r, c) for c in range(1, 3)).lower()
        if "условные обозначения" in first or first.startswith("составитель"):
            break
        if sheet.text(r, cols["subject"]):
            subject = sheet.text(r, cols["subject"])
            kind_text = sheet.text(r, cols["kind"]) if "kind" in cols else ""
        events = []
        for c in range(cols["dates_from"], sheet.max_col + 1):
            text = sheet.text(r, c)
            if not text:
                continue
            day = date_of(c)
            for line in re.split(r"[\n;]+", text):
                event = parse_event(line, _kind_from_column(kind_text))
                if event and day:
                    events.append((day, *event))
        if not events or not subject:
            continue
        rooms = ", ".join(sheet.text(r, c) for c in cols["rooms"] if sheet.text(r, c))
        teacher = re.sub(r"\s+", " ", sheet.text(r, cols["teacher"])) if "teacher" in cols else ""
        token = sheet.text(r, cols["group"]) if "group" in cols else ""
        for day, time, kind in events:
            records.append({
                "programs": programs, "course": course, "header_groups": header_groups, "token": token,
                "date": day.isoformat(), "time": time, "kind": kind, "subject": re.sub(r"\s+", " ", subject),
                "room": rooms, "teacher": teacher.strip(),
            })
    return records


def parse_path(path):
    """Все события файла; пустой список, если это не расписание сессии."""
    wb = open_workbook(path)
    records = []
    for sheet in wb.sheets:
        records.extend(parse_sheet(sheet))
    return records


def parse_bytes(content, file_name):
    ext = os.path.splitext(file_name)[1].lower()
    if ext not in SPREADSHEET_EXTENSIONS:
        raise ValueError("нужен файл .xlsx или .xls")
    fd, path = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        return parse_path(path)
    finally:
        os.remove(path)


def looks_like_exams(path):
    """Файл - расписание сессии: в шапке какого-нибудь листа «Расписание зачетов/экзаменов»."""
    try:
        wb = open_workbook(path)
    except Exception:
        return False
    return any(is_exam_title(text) for sheet in wb.sheets for _, _, text in sheet.cells(15))


# --- к каким группам относится событие ---

_CODE_PARTS_RE = re.compile(r"^[А-ЯЁ]+\d*-(\d+)(?:\.\d+)?-\d{2}(?:/(\d+))?$")


def code_number(name, sub=False):
    """Номер группы в коде: «СГ1-5-26» -> 5, «Т2-07-26/2» -> 2 при sub=True (номер подгруппы), иначе None."""
    m = _CODE_PARTS_RE.match(_norm(name))
    if not m:
        return None
    part = m.group(2) if sub else m.group(1)
    return int(part) if part else None


def match_groups(record, groups):
    """Группы (GroupRef) из списка groups, к которым относится событие файла."""
    course = record.get("course")
    programs = record.get("programs") or []
    token = (record.get("token") or "").strip()
    if isinstance(token, float):
        token = str(int(token))
    candidates = [g for g in groups if not course or g.course == course]

    def by_code(code):
        code = _norm(code)
        return [g for g in candidates if _norm(g.name) == code or _norm(g.name).startswith(code + "/")]

    def by_number(number):
        found = [g for g in candidates if g.name == f"{number} группа" and (not programs or g.program in programs)]
        if found:
            return found
        # в шапке несколько групп, в колонке номер: «Т2-07-26/1, Т2-07-26/2» и «2» - подгруппа /2
        in_header = [g for code in header for g in by_code(code)]
        found = [g for g in in_header if code_number(g.name, sub=True) == number]
        if found:
            return found
        # «5 группа» в файле направления = «СГ1-5-26» (у магистратуры номера в кодах сквозные, «1» там не номер)
        if not programs:
            return []
        pool = in_header or [g for g in candidates if g.program in programs]
        return [g for g in pool if not _norm(g.name).startswith("МП") and code_number(g.name) == number]

    header = record.get("header_groups") or []
    number = token.split(".")[0] if re.fullmatch(r"\d+(\.0)?", token) else None
    if token and not number:
        return by_code(token)
    if len(header) == 1:  # одна группа на файл: в колонке группы стоит порядковый «1»
        found = by_code(header[0])
        if found or not number:
            return found
    if number:
        return by_number(int(number))
    result = []
    for code in header:
        result.extend(g for g in by_code(code) if g not in result)
    return result


# --- память ---

class _Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}  # ключ файла -> {"name", "records", "source"}
        self.by_group = {}  # GroupRef -> [событие, ...] по дате и времени
        self.unmatched = {}  # ключ файла -> число событий, которые не легли ни на одну группу
        self.unmatched_labels = {}  # ключ файла -> {как группа написана в файле: число событий}


_store = _Store()


def _rebuild(conn):
    groups = get_groups(conn)
    by_group, unmatched, labels = {}, {}, {}
    seen = set()
    matches = {key: [(r, match_groups(r, groups)) for r in f["records"]] for key, f in _store.files.items()}
    # у группы есть файл с сайта или от владельца: файлы репозитория для неё устарели (иначе перенесённый зачёт
    # показывался бы дважды, в старое и в новое время)
    fresh = {g for key, f in _store.files.items() if f["source"] != "repo" for _, gs in matches[key] for g in gs}
    for key in sorted(_store.files):
        repo = _store.files[key]["source"] == "repo"
        for r, matched in matches[key]:
            if not matched:
                unmatched[key] = unmatched.get(key, 0) + 1
                per_file = labels.setdefault(key, {})
                label = unmatched_label(r)
                per_file[label] = per_file.get(label, 0) + 1
            for g in matched:
                if repo and g in fresh:
                    continue
                ident = (g, r["date"], r["time"], r["kind"], r["subject"])
                if ident in seen:  # один и тот же зачёт в двух файлах (например, старая и новая версия)
                    continue
                seen.add(ident)
                by_group.setdefault(g, []).append(public(r))
    for items in by_group.values():
        items.sort(key=lambda e: (e["date"], e["time"], e["subject"]))
    _store.by_group, _store.unmatched, _store.unmatched_labels = by_group, unmatched, labels


def unmatched_label(record):
    """Как группа события записана в файле: «МП-17-26», «49.03.04, 1 курс, 17 группа»."""
    token = str(record.get("token") or "").strip()
    if token.endswith(".0"):
        token = token[:-2]
    header = record.get("header_groups") or []
    if token and not token.isdigit():
        return token
    if len(header) == 1:
        return header[0]
    where = ", ".join(record.get("programs") or []) or "направление?"
    course = record.get("course")
    return f"{where}, {course or '?'} курс, " + (f"{token} группа" if token else "группа не указана")


def unmatched_report(keys, limit=60):
    """Для отчёта /sync: какие группы из файлов не нашлись в обычном расписании (больше событий - выше)."""
    with _store.lock:
        rows = [(n, _store.files[k]["name"], label) for k in keys if k in _store.files
                for label, n in _store.unmatched_labels.get(k, {}).items()]
    rows.sort(key=lambda row: (-row[0], row[1], row[2]))
    lines = [f"  • {label} ({name}): {n}" for n, name, label in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"  … ещё {len(rows) - limit}")
    return lines


# «К, Э - 513мбк»: в колонке аудитории пишут, к какому событию она относится; показываем только аудиторию
_ROOM_KINDS_RE = re.compile(r"^\s*(?:(?:[КЭЗ]|Д\.?\s?з|К[/.]\s?[рп])\.?\s*,?\s*)+[-–—:]\s*")


def clean_room(room):
    return _ROOM_KINDS_RE.sub("", room or "").strip()


def public(r):
    badge, title = KINDS.get(r["kind"], KINDS["zachet"])
    return {"date": r["date"], "time": r["time"], "kind": r["kind"], "kind_title": title, "badge": badge,
            "subject": r["subject"], "room": clean_room(r.get("room", "")), "teacher": r.get("teacher", ""),
            "test": r["kind"] in TEST_KINDS}


def _disk_files(exams_dir):
    if not os.path.isdir(exams_dir):
        return []
    return sorted(os.path.join(exams_dir, n) for n in os.listdir(exams_dir)
                  if n.lower().endswith(SPREADSHEET_EXTENSIONS) and not n.startswith(("~$", ".")))


def file_key(file_name):
    return os.path.basename(file_name).strip().lower()


def encode(records):
    return gzip.compress(json.dumps(records, ensure_ascii=False).encode(), mtime=0)


def decode(blob):
    return json.loads(gzip.decompress(blob))


def load(conn, exams_dir=EXAMS_DIR):
    """Файлы репозитория и готовый разбор из базы (одним запросом) в память. Вызывать после загрузки
    обычного расписания: события раскладываются по известным группам."""
    files = {}
    for path in _disk_files(exams_dir):
        try:
            files[file_key(path)] = {"name": os.path.basename(path), "records": parse_path(path), "source": "repo"}
        except Exception:
            logger.exception("не удалось прочитать файл сессии %s", path)
    try:
        active = _active_keys(conn)
        for item in list_exam_parsed(conn):
            if item["key"].startswith(LMS_PREFIX) and active is not None and item["key"] not in active:
                continue  # файла больше нет на страницах сайта (заменён новым): в базе лежит, но не показывается
            source = "lms" if item["key"].startswith(LMS_PREFIX) else "db"
            files[item["key"]] = {"name": item["file_name"], "records": decode(item["parsed"]), "source": source,
                                  "sha": item.get("sha256")}
    except Exception:
        logger.exception("не удалось прочитать файлы сессии из базы, беру только exam_files/")
    with _store.lock:
        _store.files = files
        _rebuild(conn)
    return files


def regroup(conn):
    """После перезагрузки обычного расписания (новые группы) разложить события заново."""
    with _store.lock:
        _rebuild(conn)


def add_file(conn, file_name, content, fetched_at=None):
    """Файл сессии от владельца: разобрать, записать в базу, обновить память. Возвращает (событий, без группы)."""
    records = parse_bytes(content, file_name)
    if not records:
        raise ValueError("не нашёл в файле ни одного зачёта или экзамена")
    key = file_key(file_name)
    save_exam_file(conn, key, os.path.basename(file_name), content, hashlib.sha256(content).hexdigest(),
                   fetched_at or now_local().isoformat(timespec="seconds"), encode(records))
    with _store.lock:
        _store.files[key] = {"name": os.path.basename(file_name), "records": records, "source": "db",
                             "sha": hashlib.sha256(content).hexdigest()}
        _rebuild(conn)
        return len(records), _store.unmatched.get(key, 0)


# --- подгрузка с сайта вуза (страницы курсов с расписанием сессии, exam_files/sources.json) ---
# Тот же вход на сайт, что у обычной подгрузки (lms_sync.MoodleClient), тот же ежедневный запуск. Со страницы берётся
# каждая таблица, в которой нашлись зачёты или экзамены. В базу пишется только новый или изменившийся файл.

SOURCES_FILE = "sources.json"
LMS_PREFIX = "lms:"
ACTIVE_KEY = "exam_active_keys"


def load_sources(exams_dir=EXAMS_DIR):
    path = os.path.join(exams_dir, SOURCES_FILE)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _active_keys(conn):
    raw = get_sync_state(conn, ACTIVE_KEY)
    if not raw:
        return None
    try:
        return set(json.loads(raw))
    except ValueError:
        return None


def lms_key(page_url, file_name):
    """Ключ файла с сайта: страница + имя (на разных страницах файлы бывают с одинаковыми именами)."""
    course = parse_qs(urlparse(page_url).query).get("id", [""])[0] or page_url
    return f"{LMS_PREFIX}{course}:{file_key(file_name)}"


def _fetch(sources, client_factory, list_only, credentials, deadline_minutes):
    """Сетевая часть в отдельном потоке: вход, страницы, файлы-таблицы. (downloads, listing, errors, skipped):
    errors - не открылась страница; skipped - не скачался файл (на страницах бывают ссылки без файла, это не беда)."""
    import time
    from lms_sync import SyncError, file_extension, find_resources
    login, password = credentials
    client = client_factory(sources.get("base_url") or "https://lms.sportedu.ru", login, password)
    downloads, listing, errors, skipped = [], [], [], []
    deadline = time.monotonic() + deadline_minutes * 60
    try:
        client.login()
        for page in sources.get("pages", []):
            label = page.get("label") or page["url"]
            if time.monotonic() > deadline:
                errors.append(f"страницы с «{label}» не просмотрены: вышел срок {deadline_minutes:.0f} мин")
                break
            try:
                text, url = client.page(page["url"])
            except SyncError as e:
                if "сессия не действует" in str(e):
                    raise
                errors.append(f"{label}: {e}")
                continue
            names = find_resources(text, url)
            listing.append((f"{label} ({page['url']})", [name for name, _ in names]))
            if list_only:
                continue
            for name, link in names:
                if time.monotonic() > deadline:
                    errors.append(f"файлы с «{label}» не скачаны: вышел срок {deadline_minutes:.0f} мин")
                    break
                try:
                    file_name, content = client.download(link)
                except SyncError as e:
                    if "сессия не действует" in str(e):
                        raise
                    skipped.append(f"«{name}»: {e}")
                    continue
                ext = file_extension(file_name, content)
                if ext:  # pdf, doc и прочее со страницы не нужно
                    if not file_name.lower().endswith(ext):
                        file_name += ext
                    downloads.append((page["url"], name, file_name, content))
    finally:
        client.close()
    return downloads, listing, errors, skipped


async def run_sync(conn, list_only=False, client_factory=None, exams_dir=None):
    """Один запуск подгрузки сессии. Возвращает lms_sync.Report (строки начинаются с «Сессия»)."""
    import asyncio
    import lms_sync
    report = lms_sync.Report()
    exams_dir = exams_dir or EXAMS_DIR
    try:
        sources = load_sources(exams_dir)
    except Exception as e:
        report.problem(f"сессия: не читается {EXAMS_DIR}/{SOURCES_FILE} ({type(e).__name__})")
        return report
    if not sources.get("pages"):
        return report
    login, password = lms_sync.credentials()
    if not login or not password:
        report.info("Сессия: подгрузка не настроена (нет LMS_LOGIN и LMS_PASSWORD).")
        return report
    factory = client_factory or (lambda base, user, pw: lms_sync.MoodleClient(base, user, pw))
    try:
        downloads, listing, errors, not_downloaded = await asyncio.to_thread(
            _fetch, sources, factory, list_only, (login, password), lms_sync.max_minutes())
    except lms_sync.SyncError as e:
        report.problem(f"сессия: подгрузка не удалась: {e}. Показываю прошлые файлы.")
        return report
    except Exception as e:
        logger.error("подгрузка сессии: %s", lms_sync.scrub(f"{type(e).__name__}: {e}"))
        report.problem(f"сессия: подгрузка не удалась ({type(e).__name__}). Показываю прошлые файлы.")
        return report

    if list_only:
        report.info("Страницы сессии:")
        for label, names in listing:
            report.info(f"{label}: файлов {len(names)}")
            report.lines.extend(f"  • {name}" for name in names[:30])
        for error in errors:
            report.problem("сессия: " + error)
        return report

    for error in errors:
        report.problem("сессия: " + error)
    if not_downloaded:
        report.info(f"Сессия: не скачались {len(not_downloaded)} ссылок (обычно это ссылки без файла): "
                    + "; ".join(not_downloaded[:5]))
    with _store.lock:
        known = {k: f.get("sha") for k, f in _store.files.items()}
    seen, fresh, unchanged, skipped = set(), [], 0, 0
    for page_url, name, file_name, content in downloads:
        key = lms_key(page_url, file_name)
        if key in seen:
            continue
        sha = hashlib.sha256(content).hexdigest()
        if known.get(key) == sha:
            seen.add(key)
            unchanged += 1
            continue
        try:
            records = await asyncio.to_thread(parse_bytes, content, file_name)
        except Exception as e:
            report.problem(f"сессия: {file_name} не читается ({type(e).__name__})")
            continue
        if not records:
            skipped += 1  # на странице лежит что-то другое (обычное расписание, график)
            continue
        await asyncio.to_thread(save_exam_file, conn, key, file_name, content, sha,
                                lms_sync._now().isoformat(timespec="seconds"), encode(records))
        seen.add(key)
        fresh.append((key, file_name, records, sha))
    with _store.lock:
        for key, file_name, records, sha in fresh:
            _store.files[key] = {"name": file_name, "records": records, "source": "lms", "sha": sha}
        previous = {k for k in _store.files if k.startswith(LMS_PREFIX)}
        active = seen | previous if errors or not_downloaded else seen  # часть страниц не открылась: прежние файлы не выбрасываем
        for key in previous - active:
            _store.files.pop(key, None)
        _rebuild(conn)
        unmatched = sum(_store.unmatched.get(key, 0) for key in active)
    if seen and active != _active_keys(conn):
        await asyncio.to_thread(set_sync_state, conn, ACTIVE_KEY, json.dumps(sorted(active), ensure_ascii=False))
    for key, file_name, records, _ in fresh:
        report.ok(f"сессия: {file_name}: {'обновлён' if known.get(key) else 'новый'}, событий {len(records)}")
    report.info(f"Сессия: страниц {len(listing)}, файлов сессии {len(seen)} (новых или изменённых {len(fresh)}, "
                f"без изменений {unchanged}), других таблиц {skipped}"
                + (f"; событий без группы {unmatched}" if unmatched else ""))
    if unmatched:
        report.info("Группы из файлов сессии, которых нет в обычном расписании (эти события никому не видны):\n"
                    + "\n".join(unmatched_report(active)))
    return report


def for_group(group: GroupRef):
    try:
        key = GroupRef(group.program, int(group.course), group.name)
    except (AttributeError, TypeError, ValueError):
        return []
    with _store.lock:
        return list(_store.by_group.get(key, []))


def on_date(group: GroupRef, day):
    """События группы в этот день (day - date, datetime или 'ГГГГ-ММ-ДД')."""
    iso = day if isinstance(day, str) else day.strftime("%Y-%m-%d")
    return [e for e in for_group(group) if e["date"] == iso]


def all_on_date(day):
    """События всех групп в этот день: [(GroupRef, событие)] (day - date, datetime или 'ГГГГ-ММ-ДД')."""
    iso = day if isinstance(day, str) else day.strftime("%Y-%m-%d")
    with _store.lock:
        return [(g, e) for g, items in _store.by_group.items() for e in items if e["date"] == iso]


def in_week(group: GroupRef, day):
    """События группы в неделю (пн-вс), куда попадает день (date, datetime или 'ГГГГ-ММ-ДД')."""
    if isinstance(day, str):
        day = dt.date.fromisoformat(day)
    elif isinstance(day, dt.datetime):
        day = day.date()
    start = day - dt.timedelta(days=day.weekday())
    end = start + dt.timedelta(days=7)
    return [e for e in for_group(group) if start.isoformat() <= e["date"] < end.isoformat()]


def session_active(group: GroupRef, today=None):
    """Кнопка «Сессия» видна, пока у группы есть зачёт или экзамен сегодня или позже;
    исчезает на следующий день после последнего. Консультации не считаются."""
    today = (today or now_local()).strftime("%Y-%m-%d")
    return any(e["test"] and e["date"] >= today for e in for_group(group))


def summary():
    """Для владельца: файлы и сколько событий не нашли группу."""
    with _store.lock:
        return [(f["name"], f["source"], len(f["records"]), _store.unmatched.get(k, 0))
                for k, f in sorted(_store.files.items())]
