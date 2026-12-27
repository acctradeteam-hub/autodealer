"""«Одно окно»: поиск одной машины сразу по всем аукционам.

    python3 -m lot_analyzer.app            # откроется http://127.0.0.1:8765

1. В окне вводите машину («Honda Civic»), годы, пробег и, если знаете, KBB.
2. Кнопки открывают поиск этой машины на каждом аукционе.
3. На каждой вкладке нажимаете закладку «💾 Сохранить для анализа» — файл ложится
   в «Загрузки», окно само его подхватывает и показывает общую таблицу по всем
   аукционам: потолок ставки, «рынок», вердикт, ссылка на лот.

Работает только на вашем компьютере (127.0.0.1), в сеть ничего не отправляет.
Ссылки поиска по аукционам — config/search_urls.json; свои сохранённые поиски
можно вписать прямо в окне, они хранятся в data/search_links.json.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import datetime as dt
import json
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from .bid import DEFAULT_COSTS_PATH, apply_to_rows, is_electric, is_hybrid, load_costs, title_absent, transport_cost
from .normalize import parse_money
from .inspection import render_html
from . import agent_auto, bid_market, cargurus, csvcache, deals, fb_market, flip, followup, liquidity, notes_bg, resale, vin_features
from . import analytics, carfax, inbox, inspection, kbb_learning, kbb_page, photo_wait, voice, review, schedule, kbb_site, manheim_csv, notes, popular, remote, results
from . import day_review, purchases, scan
from .pages import read_page
from .parsers import parse_page
from .paths import DATA_DIR

SEARCH_URLS_PATH = Path("config/search_urls.json")
LINKS_PATH = DATA_DIR / "search_links.json"
KBB_FROM_LOG_DAYS = 30                       # KBB из своей базы — не старше стольких дней (цены меняются)
KBB_PATH = DATA_DIR / "kbb_values.json"            # KBB PP из приложения, вписанный в окне: {VIN: {"usd": …, "miles": …, "date": …}}
SAVED_BY_BOOKMARKLET = re.compile(r"^(CarMax|ACV|Manheim|ADESA|KBB|auction)_.+\.html?$", re.I)
SAVED_KBB = re.compile(r"kelley[\s_-]*blue[\s_-]*book.*\.(html?|mhtml?)$", re.I)     # страница KBB, сохранённая через Cmd+S
SHOW_ROWS = 600                              # в окне — первые 600 в каждой вкладке, иначе браузер тормозит на тысячах машин
GROUPS = ("popular", "ev", "truck", "other")
# Версия закладки (как LA_VERSION в tools/bookmarklet/save_auction_page.js): файлы старой закладки окно помечает.
BOOKMARKLET_VERSION = "2026-10-07.1"
EXTENSION_VERSION = "2.36"
PROGRAM_VERSION = "2026-12-01.26"       # видно в окне; новая версия при запуске закрывает запущенную старую            # tools/kbb_extension/manifest.json — окно просит обновить старое
LOGGER_STATUS: dict = {}              # запись торгов (расширение 2.20+): шаг, счётчики, файл итогов
LOGGER_FILE = re.compile(r"^auction_all_\d{4}-\d\d-\d\d_\d{4}\.csv$")
KBB_WEEK_PATH = DATA_DIR / "kbb_week.json"        # «KBB на неделю»: у каких машин KBB уже спрашивали и сколько раз
KBB_WEEK_STATUS: dict = {}                          # ход «KBB на неделю» от расширения — окну
KBB_WEEK_TRIES = 2                                  # за две попытки KBB не нашёлся — больше не спрашиваем, впишите вручную
KBB_WEEK_BATCH = 25                                 # машин на одну вкладку KBB-автопилота
_SLOW_CACHE: dict[str, tuple[float, object]] = {}   # сводки окна, которые не нужно считать при каждом обновлении
LOGGER_BACKUP_DIR = DATA_DIR / "auction_backup"   # резервная копия записи торгов днём — не в «Загрузках»
PHOTOS_STATUS: dict = {}              # «📷 Проверить фото»: как идёт проверка карточек (сообщает расширение 2.18+)
CARFAX_STATUS: dict = {}              # VIN → {status, note, at}: заказ Carfax кнопкой «📄 Carfax» (сообщает расширение)
NOTES_REPORT: dict = {}               # последний отчёт расширения по сайтам (CarMax, Manheim): что записано в заметки
NOTES_BG: dict = {}                   # «✍ Заметки фоном»: как идёт запись (сообщает расширение 2.33+, notes_bg.js)
CARMAX_ACCESS_PATH = DATA_DIR / "carmax_access.json"   # 27.12: нет доступа к CarMax — фоновые задачи расширения стоят (carmax_gate.js)


def load_carmax_access() -> dict:
    try:
        data = json.loads(CARMAX_ACCESS_PATH.read_text(encoding="utf-8")) if CARMAX_ACCESS_PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    return data if data.get("blocked") else {}


def save_carmax_access(data: dict) -> dict:
    """Расширение: доступа к CarMax нет (blocked) или снова есть. Хранится в data/ — плашка в окне не пропадает после перезапуска."""
    clean = {"blocked": True, "at": int(data.get("at") or time.time() * 1000), **{k: str(data.get(k) or "")[:300] for k in ("job", "why", "url", "title")}} \
        if data.get("blocked") else {}
    try:
        CARMAX_ACCESS_PATH.parent.mkdir(parents=True, exist_ok=True)
        CARMAX_ACCESS_PATH.write_text(json.dumps(clean, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return clean


_SAVED_TIMES: dict[tuple, float] = {}


def _mtime(path: Path) -> float:
    """Время файла; 0 — файла уже нет (переименовали, перенесли, ещё докачивается): такой файл просто пропускаем."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def saved_time(path: Path) -> float:
    """Когда страницу сохранили: из заголовка закладки (saved-at), из метки в имени (…_2026-10-05_1138),
    иначе время файла. Время файла меняется при копировании / переносе «Загрузок» — по нему старые списки
    выглядели бы свежими. 0 — файла уже нет (30.11: «Export (5).csv» переименовали, пока программа читала «Загрузки»,
    и окно не показывало машины, пока список «Загрузок» не обновился)."""
    try:
        stat = path.stat()
    except OSError:
        return 0.0
    key = (path, stat.st_mtime)
    if key in _SAVED_TIMES:
        return _SAVED_TIMES[key]
    when = None
    if path.suffix.lower() in (".html", ".htm"):
        try:
            with path.open("rb") as handle:
                head = handle.read(700).decode("utf-8", errors="replace")
            found = re.search(r"saved-at: (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z", head)
            if found:
                when = dt.datetime.fromisoformat(found.group(1)).replace(tzinfo=dt.timezone.utc).timestamp()
        except (OSError, ValueError):
            when = None
    if when is None:
        found = re.search(r"_(20\d{2})-(\d{2})-(\d{2})_(\d{2})(\d{2})(?!\d)", path.stem)
        if found:
            try:
                when = dt.datetime(*map(int, found.groups())).timestamp()
            except ValueError:
                when = None
    when = min(when, stat.st_mtime) if when else stat.st_mtime
    _SAVED_TIMES[key] = when
    return when


def bookmarklet_version(path: Path) -> str | None:
    """Версия закладки, сохранившей файл: «2026-10-05», «» — старая (без версии), None — файл не закладки."""
    if path.suffix.lower() not in (".html", ".htm"):
        return None
    try:
        with path.open("rb") as handle:
            head = handle.read(700).decode("utf-8", errors="replace")
    except OSError:
        return None
    if "saved-by: lot_analyzer bookmarklet" not in head:
        return None
    found = re.search(r"saved-by: lot_analyzer bookmarklet; version: ([\d.-]+);", head)
    return found.group(1) if found else ""
RANK = {"ПРОДАНА": 4.5, "НУЖЕН": 0.5, "МОЖНО": 0, "ОСМОТР:": 0, "ОСМОТР": 0, "ДОРОЖЕ": 1, "НЕТ": 2, "НЕВЫГОДНО": 3, "ПРОПУСТИТЬ": 4}


# ---------------------------------------------------------------- файлы из «Загрузок»

# Разобранные страницы — и на диске: новая версия программы (или перезапуск) берёт их готовыми, а не разбирает
# заново (60 страниц CarMax — ~85 с). Запись сбрасывается сама, если поменялся файл (размер, время) или код разбора
# страниц (_PARSE_MODULES — по их тексту); поменяли сам PageCache._parse — PAGE_CACHE_VERSION + 1.
PAGE_CACHE_DIR = DATA_DIR / "page_cache"
PAGE_CACHE_VERSION = 1
PAGE_CACHE_DAYS = 21                     # не нужны столько дней — удаляются
_PARSE_MODULES = ("acv", "extract", "kbb_page", "lists", "manheim", "manheim_csv", "market", "normalize", "notes", "pages",
                  "parsers", "paths", "results", "schema", "sites_text")
_PARSER_STAMP: list[str] = []


ERRORS_PATH = DATA_DIR / "errors.log"            # ошибки программы — для разбора (уходит и в закрытый репозиторий)
_RECENT_ERRORS: list[tuple[float, str]] = []


def log_error(where: str, exc: BaseException) -> None:
    """Ошибку — в data/errors.log (с подробностями) и в окно (коротко); программа работает дальше."""
    import traceback
    text = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} {PROGRAM_VERSION} {where}\n"
            + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) + "\n")
    try:
        ERRORS_PATH.parent.mkdir(parents=True, exist_ok=True)
        old = ERRORS_PATH.read_text(encoding="utf-8")[-200_000:] if ERRORS_PATH.exists() else ""
        ERRORS_PATH.write_text(old + text, encoding="utf-8")
    except OSError:
        pass
    _RECENT_ERRORS.append((time.time(), f"{where}: {type(exc).__name__}: {exc}"[:300]))
    del _RECENT_ERRORS[:-20]


def _safe(where: str, fn, *args, **kwargs):
    """Необязательный шаг расчёта (Carfax, CarGurus, Facebook, ликвидность): ошибка — в лог, список считается дальше без него."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — любой сбой дополнения не должен ломать весь список
        log_error(where, exc)
        return None


def _parser_stamp() -> str:
    """Отпечаток кода разбора страниц: поменялся разбор — старые записи на диске не подходят."""
    if not _PARSER_STAMP:
        digest = hashlib.sha1(f"v{PAGE_CACHE_VERSION}".encode())
        here = Path(__file__).parent
        for name in _PARSE_MODULES:
            digest.update(name.encode())
            try:
                digest.update((here / f"{name}.py").read_bytes())
            except OSError:
                pass
        _PARSER_STAMP.append(digest.hexdigest()[:16])
    return _PARSER_STAMP[0]


def prune_page_cache(days: int = PAGE_CACHE_DAYS) -> int:
    """Удаляет записи, которые не читались больше days дней (страницы давно ушли из «Загрузок»)."""
    removed = 0
    since = time.time() - days * 86400
    try:
        for item in PAGE_CACHE_DIR.glob("*.json.gz"):
            try:
                if item.stat().st_mtime < since:
                    item.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


class PageCache:
    """Разбор сохранённых страниц с кэшем по времени изменения файла (в памяти и на диске — data/page_cache)."""

    def __init__(self, disk: Path | None = None) -> None:
        self._cache: dict[Path, tuple[float, list[dict[str, str]]]] = {}
        self._kbb: dict[Path, dict | None] = {}
        self._lock = threading.Lock()
        self._parse_lock = threading.Lock()     # один разбор за раз: запросы окна не разбирают один файл параллельно
        self._disk = PAGE_CACHE_DIR if disk is None else disk
        self.parsing = ""                        # какая страница разбирается сейчас (окну — «идёт загрузка»)
        self.parsed = 0                          # сколько страниц разобрано с запуска

    @property
    def disk(self) -> Path:
        return self._disk

    def on_disk(self, path: Path) -> bool:
        """Страница уже разобрана и лежит в кэше на диске (или в памяти)."""
        with self._lock:
            cached = self._cache.get(path)
        try:
            if cached and cached[0] == path.stat().st_mtime:
                return True
        except OSError:
            return True
        item = self._disk_path(path)
        return bool(item and item.exists())

    def pending(self, pages: list[Path]) -> int:
        """Сколько из этих страниц ещё не разобрано (нет ни в памяти, ни на диске)."""
        return sum(1 for p in pages if not self.on_disk(p))

    def _disk_path(self, path: Path) -> Path | None:
        try:
            st = path.stat()
            key = f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{_parser_stamp()}"
        except OSError:
            return None
        return self._disk / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json.gz")

    def _from_disk(self, path: Path, mtime: float) -> list[dict[str, str]] | None:
        item = self._disk_path(path)
        if not item or not item.exists():
            return None
        try:
            with gzip.open(item, "rt", encoding="utf-8") as handle:
                saved = json.load(handle)
            rows, record = saved["rows"], saved["record"]
            os.utime(item, None)                 # читается — не удалять
        except (OSError, ValueError, KeyError, EOFError):
            return None
        with self._lock:
            self._cache[path] = (mtime, rows)
            self._kbb[path] = record
        return [dict(r) for r in rows]

    def _to_disk(self, path: Path, rows: list, record) -> None:
        item = self._disk_path(path)
        if not item:
            return
        try:
            blob = json.dumps({"rows": rows, "record": record}, ensure_ascii=False)
            if json.loads(blob) != {"rows": rows, "record": record}:
                return                           # в разборе есть то, что JSON не сохранит как есть, — не кэшируем
            item.parent.mkdir(parents=True, exist_ok=True)
            tmp = item.with_name(item.name + f".{os.getpid()}.tmp")
            with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as handle:
                handle.write(blob)
            os.replace(tmp, item)
        except (OSError, TypeError, ValueError):
            pass

    def kbb(self, path: Path) -> dict | None:
        """Значения KBB, если файл — сохранённая страница kbb.com (иначе None)."""
        self.rows(path)
        with self._lock:
            return self._kbb.get(path)

    def rows(self, path: Path) -> list[dict[str, str]]:
        try:
            mtime = path.stat().st_mtime
        except OSError:                          # файла уже нет (переименовали / перенесли) — прежний разбор или ничего
            with self._lock:
                cached = self._cache.get(path)
            return [dict(r) for r in cached[1]] if cached else []
        with self._lock:
            cached = self._cache.get(path)
            if cached and cached[0] == mtime:
                return [dict(r) for r in cached[1]]
        with self._parse_lock:
            with self._lock:
                cached = self._cache.get(path)
                if cached and cached[0] == mtime:      # пока ждали, файл разобрал другой запрос
                    return [dict(r) for r in cached[1]]
            saved = self._from_disk(path, mtime)
            if saved is not None:
                return saved
            try:
                return self._parse(path, mtime)
            except OSError:                      # файл исчез посреди разбора
                return []

    def _parse(self, path: Path, mtime: float) -> list[dict[str, str]]:
        self.parsing = path.name
        try:
            record = None
            if results.is_results_file(path):
                recs = results.read_file(path)
                if path.suffix.lower() == ".pdf" and recs and all(r["outcome"] == "нет итога" for r in recs):
                    # PDF-список CarMax («CarMaxList (8).pdf») — ваша печать готового списка с сайта CarMax, не наш файл:
                    # ни машин, ни итогов из него не берём.
                    rows = []
                else:
                    rows, record = [], {"results": recs}     # итоги торгов — не лоты
            elif path.suffix.lower() == ".csv":
                rows = manheim_csv.read_export(path)
            else:
                html = read_page(path)
                if kbb_page.is_kbb(html):
                    record, rows = kbb_page.parse(html), []
                    if record:
                        record["file"] = path.name
                    elif 'id="kbb-report"' in html:            # отчёт автопилота KBB: что получилось и что нет
                        from bs4 import BeautifulSoup
                        report = BeautifulSoup(html, "lxml").select_one("#kbb-report")
                        record = {"report": report.get_text("\n", strip=True) if report else ""}
                else:
                    rows = parse_page(html, source_name=path.name)
                    # ACV: проданные из боковой панели «Watch list» — итоги торгов для вашей базы.
                    from .lists import acv_watchlist_sold
                    sold = acv_watchlist_sold(html, time.strftime("%Y-%m-%d", time.localtime(mtime)))
                    if sold:
                        record = {"results": sold, "with_rows": True}
        except Exception as error:  # битый файл не должен ронять окно
            record = None
            rows = [{"auction": "?", "source_file": path.name, "needs_review": f"не разобрано: {error}"}]
        else:
            self._to_disk(path, rows, record)
        with self._lock:
            self._cache[path] = (mtime, rows)
            self._kbb[path] = record
        self.parsing = ""
        self.parsed += 1
        return [dict(r) for r in rows]


OWN_WINDOW_RE = re.compile(r"url: https?://(?:127\.0\.0\.1|localhost)[:/]")


def is_own_window(path: Path) -> bool:
    """Копия самого окна программы (закладку нажали на 127.0.0.1) — не страница аукциона, пропускаем."""
    if path.suffix.lower() not in (".html", ".htm"):
        return False
    try:
        with path.open("rb") as handle:
            head = handle.read(600).decode("utf-8", errors="replace")
    except OSError:
        return False
    return bool(OWN_WINDOW_RE.search(head))


UPCOMING_DAYS = 7
# Кнопки моделей в окне: марка и модель (Civic — все, и Hybrid; Corolla — и Hybrid, без Corolla Cross;
# Camry — и Hybrid, без Camry Solara; Accord — и Hybrid / Plug-in, без Crosstour; CX-5 — без CX-50 / CX-30 / MX-5).
MODEL_BUTTONS = {"civic": ("honda", r"^civic\b"), "corolla": ("toyota", r"^corolla\b(?!\s*cross)"),
                 "camry": ("toyota", r"^camry\b(?!\s*solara)"), "accord": ("honda", r"^accord\b(?!\s*crosstour)"),
                 "cx5": ("mazda", r"^(mazda\s*)?cx-?5\b"),
                 # 14.12: Mazda 3, Mazda 6, Honda Fit, Honda CR-V (и Hybrid), Toyota RAV4 (и Hybrid / Prime)
                 "mazda3": ("mazda", r"^(mazda\s*)?3\b"), "mazda6": ("mazda", r"^(mazda\s*)?6\b"), "fit": ("honda", r"^fit\b"),
                 "crv": ("honda", r"^cr-?v\b"), "rav4": ("toyota", r"^rav\s*-?4\b")}


# Своя папка в «Загрузках»: файлы закладки и расширения (KBB, страницы аукционов) — туда, «Загрузки» не засоряются.
# Расширение сохраняет туда сразу; что всё же легло в сами «Загрузки» (закладка без расширения, старые файлы) — переносит программа.
ARCHIVE_NAME = "Lot Analyzer"
TIDY: tuple[Path, Path] | None = None          # («Загрузки», своя папка) — задаёт main(); в тестах выключено


def _free_name(folder: Path, name: str) -> Path:
    target = folder / name
    stem, suffix, n = target.stem, target.suffix, 1
    while target.exists():
        target = folder / f"{stem} ({n}){suffix}"
        n += 1
    return target


def tidy_downloads(downloads: Path, archive: Path) -> int:
    """Переносит из «Загрузок» в свою папку файлы закладки / расширения, сохранённые через Cmd+S страницы KBB
    (вместе с их папкой «…_files») и итоги записи аукциона (auction_all_… .csv / auction_results_… .xlsx).
    Время файла сохраняется. Возвращает, сколько перенесено."""
    import shutil
    moved = 0
    try:
        items = list(downloads.iterdir())
    except OSError:
        return 0
    for path in items:
        if not path.is_file() or not (SAVED_BY_BOOKMARKLET.match(path.name) or SAVED_KBB.search(path.name) or results.LOGGER_NAME.match(path.name)):
            continue
        if path.suffix.lower() in (".html", ".htm") and is_own_window(path):
            continue
        try:
            archive.mkdir(parents=True, exist_ok=True)
            target = _free_name(archive, path.name)
            shutil.move(str(path), str(target))
            files = path.with_name(path.stem + "_files")
            if files.is_dir():
                shutil.move(str(files), str(_free_name(archive, target.stem + "_files")))
            moved += 1
        except OSError:
            continue                     # файл ещё пишется / занят — в следующий раз
    return moved


def find_pages(folders: list[Path], hours: float) -> list[Path]:
    """Страницы, сохранённые закладкой (имя «CarMax_…», «ACV_…» и т.п.) за последние `hours` часов."""
    if TIDY:
        tidy_downloads(*TIDY)
    cutoff = time.time() - hours * 3600
    found = []
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file():
                continue
            # Итоги торгов — за 30 дней, что бы ни стояло в «Файлы за, часов»: программу могли открыть через день-два.
            when = saved_time(path)
            if not when:                         # файл исчез, пока читали папку
                continue
            # Страницы аукционов — за UPCOMING_DAYS дней: машины с торгами впереди не пропадают через сутки, а уходят
            # вечером дня своих торгов («торги прошли»). «Файлы за, часов» — только для страниц без даты торгов.
            if when < cutoff and not (when >= time.time() - 30 * 86400 and results.is_results_file(path)) and not (
                    when >= time.time() - UPCOMING_DAYS * 86400 and SAVED_BY_BOOKMARKLET.match(path.name) and not path.name.startswith("KBB_")):
                continue
            if results.is_runlist_pdf(path):     # печать списка с сайта CarMax («CarMaxList (8).pdf») — не наш файл
                continue
            if (SAVED_BY_BOOKMARKLET.match(path.name) or SAVED_KBB.search(path.name) or manheim_csv.is_export(path)
                    or results.is_results_file(path)) and not is_own_window(path):
                found.append(path)
    # Новые файлы первыми; CSV-выгрузки — в конце: строка со страницы подробнее (AutoCheck, объявления).
    return sorted(found, key=lambda p: (p.suffix.lower() == ".csv", -saved_time(p)))


# ---------------------------------------------------------------- отбор и расчёт

def looks_like_vin(text: str) -> str:
    """Поле «Машина или VIN»: VIN целиком (17 знаков) или его хвост 6–16 знаков, где не меньше 5 цифр (у моделей так не бывает:
    RAV4, 4Runner, ES350, CX-5). С пробелом внутри — это поиск по машине («camry 2015»). '' — не VIN."""
    t = str(text or "").strip().upper()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{6,17}", t):
        return ""
    return t if len(t) == 17 or sum(c.isdigit() for c in t) >= 5 else ""


AUTO_MAX_MILES = 170000          # больше — KBB и Carfax сами не запрашиваются (costs.json: auto_requests.max_miles)


def auto_max_miles(costs: dict) -> int:
    try:
        return int((costs.get("auto_requests") or {}).get("max_miles") or AUTO_MAX_MILES)
    except (TypeError, ValueError):
        return AUTO_MAX_MILES


def kbb_value(row: dict) -> float | None:
    """KBB машины для фильтра и сортировки окна: настоящий KBB Private Party, а нет его — прикидка (≈), как в колонке KBB."""
    if not row.get("kbb_from_window_field"):
        real = parse_money(row.get("kbb_private_party_usd"))
        if real:
            return real
    return parse_money(row.get("kbb_estimate_usd")) or None


def money_arg(text) -> float | None:
    """«10500», «10,500», «$10 500» → 10500.0; пусто — None."""
    digits = re.sub(r"[^\d.]", "", str(text or ""))
    try:
        return float(digits) if digits else None
    except ValueError:
        return None


def kbb_range(rows: list[dict], lo: float | None, hi: float | None) -> list[dict]:
    """Фильтр окна «KBB от / до»: машины без KBB и без прикидки при заданных пределах не показываются."""
    if not (lo or hi):
        return rows
    out = []
    for r in rows:
        v = kbb_value(r)
        if v and (not lo or v >= lo) and (not hi or v <= hi):
            out.append(r)
    return out


def matches(row: dict[str, str], query: str, year_from: int | None, year_to: int | None, max_miles: int | None) -> bool:
    text = " ".join(row.get(k, "") for k in ("year", "make", "model", "trim")).lower().replace("-", " ")
    for token in query.lower().replace("-", " ").split():
        if token not in text:
            return False
    year = int(row["year"]) if str(row.get("year", "")).isdigit() else None
    if year is not None and ((year_from and year < year_from) or (year_to and year > year_to)):
        return False
    miles = int(row["odometer_miles"]) if str(row.get("odometer_miles", "")).isdigit() else None
    if miles is not None and max_miles and miles > max_miles:
        return False
    return True


def mark_passed(rows: list[dict[str, str]], now: dt.datetime | None = None) -> None:
    """row["passed"] — почему аукцион лота уже прошёл (окно такие по умолчанию скрывает): дата торгов в прошлом
    (день торгов закончился) или итог этой машины уже есть в базе после сохранения списка."""
    now = now or dt.datetime.now()
    history_by_vin: dict[str, str] = {}
    for rec in results.load_history(shared=True).values():
        if rec.get("outcome") == "нет итога":      # запись без итога (список к торгам) — не доказательство, что торги прошли
            continue
        if rec.get("vin") and rec.get("date", "") > history_by_vin.get(rec["vin"], ""):
            history_by_vin[rec["vin"]] = rec["date"]
    for row in rows:
        saved = dt.datetime.fromtimestamp(float(row.get("_saved") or now.timestamp()))
        reason = schedule.passed(row, saved, now)
        if not reason and not row.get("sale_date") and now - saved > dt.timedelta(hours=24) and row.get("lot_status") != "Make Offer":
            reason = f"файл от {saved.month}/{saved.day} без даты торгов"   # старая страница: когда торги — неизвестно
        result_day = history_by_vin.get(row.get("vin", ""), "")
        if not reason and result_day and result_day >= saved.strftime("%Y-%m-%d") and row.get("lot_status") != "Make Offer":
            reason = f"итог торгов {result_day} уже в базе"
        # Торги сегодня: машина в списке до конца дня (разбор торгов вечером), даже если итог уже есть или лот «Ended».
        end, _ = schedule.ends_at(row.get("sale_date", ""), saved)
        if reason and end and end.date() == now.date() and now.time() < schedule.NOON:
            row["today_done"], reason = reason, ""
        row["passed"] = reason


def _owners_note(r: dict, owners: dict) -> None:
    rec = owners.get(r.get("vin", "")) or {}
    if "accidents" in rec:
        r["accidents"], r["accidents_note"] = str(rec["accidents"]), rec.get("accidents_note", "")
    if rec.get("owners"):
        r["owners"], r["owners_note"] = str(rec["owners"]), rec.get("note", "")
        if rec["owners"] >= OWNERS_WARN and not r.get("calc_verdict", "").startswith("ПРОПУСТИТЬ"):
            word = "владельца" if rec["owners"] < 5 else "владельцев"
            r["calc_verdict"] = f"{r.get('calc_verdict', '')}; {rec['owners']} {word} по AutoCheck — продать сложнее".lstrip("; ")


def lot_status_notes(rows: list[dict[str, str]]) -> None:
    """После расчёта: проданные из списка (ACV «Sold») — вниз и «купить нельзя»; Make Offer — пометка."""
    for row in rows:
        status = row.get("lot_status", "")
        if status == "Sold":
            price = row.get("auction_result_price")
            row["calc_verdict"] = (f"ПРОДАНА за ${float(price):,.0f} — купить нельзя" if price else "ПРОДАНА — купить нельзя") + \
                                  "; цена продажи сохранена в вашу базу итогов"
        elif status in ("Make Offer", "Ended") and row.get("calc_verdict"):
            row["calc_verdict"] += "; торги прошли без продажи (Make Offer) — можно предложить цену продавцу" if status == "Make Offer" else "; торги закончились"


def _sold_from_lists(rows: list[dict[str, str]]) -> list[dict]:
    """Проданные машины из списков (ACV «Sold $8,000») — в базу итогов, как итоги торгов."""
    out = []
    today = time.strftime("%Y-%m-%d")
    for row in rows:
        if row.get("lot_status") != "Sold" or not row.get("auction_result_price"):
            continue
        rec = {"date": today, "auction": row.get("auction", ""), "code": "", "lot": row.get("lot_number", ""), "vin": row.get("vin", ""),
               "year": row.get("year", ""), "make": row.get("make", ""), "model": row.get("model", ""),
               "miles": re.sub(r"\D", "", str(row.get("odometer_miles", ""))), "cr": row.get("condition_grade", ""), "mmr": "",
               "outcome": "Sold", "price": row["auction_result_price"], "source": row.get("source_file", ""),
               "remarks": (row.get("defects") or "")[:300], "kbb": ""}
        rec["key"] = f"{rec['auction']}|lot:{rec['lot']}" if rec["lot"] else results._key(rec)
        out.append(rec)
    return out


SOLD_DAYS = 14          # столько дней после торгов проданная машина ждёт KBB в списке «Проданные»


def sold_recent(costs: dict, days: int = SOLD_DAYS) -> list[dict[str, str]]:
    """Проданные за `days` дней популярные машины (и Tesla Model 3 2022–2023) из итогов торгов — с KBB и без.
    Для списка «Проданные» в окне и кнопки «KBB для проданных»."""
    from .normalize import split_model

    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    known = analytics.load_kbb_log()
    out = []
    for rec in sorted(results.load_history().values(), key=lambda r: r.get("date", ""), reverse=True):
        if rec.get("outcome") != "Sold" or not rec.get("price") or not rec.get("vin") or rec.get("date", "") < since:
            continue
        if not rec.get("miles") or not rec.get("year"):
            continue
        model, trim = split_model(rec.get("model", ""))
        car = {"vin": rec["vin"], "year": rec["year"], "make": rec.get("make", ""), "model": model, "trim": trim,
               "odometer_miles": rec["miles"], "auction": rec.get("auction", ""), "date": rec.get("date", ""),
               "lot": rec.get("lot", ""), "price": rec["price"], "kbb": rec.get("kbb") or (known.get(rec["vin"]) or {}).get("kbb", "")}
        if not popular.is_stats_target(car, costs):
            continue
        try:
            car["until"] = (dt.date.fromisoformat(car["date"]) + dt.timedelta(days=days)).isoformat()
            car["share"] = f"{float(car['price']) / float(car['kbb']):.2f}" if car["kbb"] else ""
        except ValueError:
            car.setdefault("until", "")
            car["share"] = ""
        car["kbb_open"] = kbb_site.browser_url(costs, car["year"], car["make"], car["model"], car["odometer_miles"])
        tracked = popular.is_popular(car, {**costs, "popular_models": costs.get("stats_models") or popular.STATS_DEFAULT})
        car["tracked"] = "1" if tracked else ""
        out.append(car)
    return out


def sold_for_kbb(costs: dict, days: int = SOLD_DAYS, limit: int = 40) -> list[dict[str, str]]:
    """Проданные недавно популярные машины (и Tesla Model 3 2022–2023) без KBB — для кнопки «KBB для проданных»."""
    need = [c for c in sold_recent(costs, days) if not c["kbb"]]
    need.sort(key=lambda c: 0 if c["tracked"] else 1)                # отдельно отслеживаемые (Tesla Model 3 2022–2023) — первыми
    return need[:limit]


def attach_results(rows: list[dict[str, str]], pages: list[Path], cache: PageCache, costs: dict) -> dict:
    """Итоги торгов: копит их в data/auction_results.csv, пишет «Итог торгов» в строки лотов
    и возвращает настройки с «рынком» площадок, у которых набралось достаточно своих продаж."""
    history = results.load_history()
    # Раньше PDF-список CarMax к торгам ошибочно читался как итоги («нет итога») — такие записи убираем.
    stale = [k for k, r in history.items() if r.get("outcome") == "нет итога" and str(r.get("source", "")).lower().endswith(".pdf")]
    for k in stale:
        del history[k]
    new = [rec for p in pages for rec in ((cache.kbb(p) or {}).get("results") or [])] + _sold_from_lists(rows)
    changed = results.merge(history, new) or bool(stale)
    by_vin, by_ymm = results.index(history)
    # KBB, полученный кнопкой «KBB для проданных» (страница KBB с VIN проданной машины), — к её итогу.
    condition = (costs.get("kbb_page") or {}).get("condition", "good")
    for p in pages:
        page = cache.kbb(p)
        if not page or not page.get("vin") or not (page.get("private_party") or {}).get(condition):
            continue
        for rec in by_vin.get(page["vin"], []):
            if not rec.get("kbb"):
                rec["kbb"] = str(page["private_party"][condition])
                changed = True
    today = time.strftime("%Y-%m-%d")
    for row in rows:
        # Эта машина (VIN) уже была на торгах — по вашей базе: когда, где и чем кончилось.
        # «Раньше» — до дня торгов этого лота: у прошедшего лота его собственный итог — не «был раньше».
        saved = dt.datetime.fromtimestamp(float(row.get("_saved") or time.time()))
        end, _ = schedule.ends_at(row.get("sale_date", ""), saved)
        before = min(end.date().isoformat() if end else saved.date().isoformat(), today)   # без даты торгов — до дня сохранения
        past = sorted((r for r in by_vin.get(row.get("vin", ""), []) if r.get("date") and r["date"] < before), key=lambda r: r["date"])
        row["seen_before"] = "; ".join(results.short(r) for r in past)
        # Уже продавалась и снова на торгах (покупатель вернул, не оплатил, перепродаёт): последняя продажа — цена и дата.
        sold = [r for r in past if r.get("outcome") == "Sold" and parse_money(r.get("price"))]
        row["returned"] = results.short(sold[-1]).replace("был на аукционе ", "") if sold else ""
        row["returned_price"] = f"{parse_money(sold[-1]['price']):.0f}" if sold else ""
        row["returned_times"] = str(len(sold)) if sold else ""
        rec = results.find(row, by_vin, by_ymm)
        if not rec or row.get("lot_status") == "Sold":
            continue
        mmr = parse_money(row.get("mmr_adjusted_usd"))
        if mmr and not rec.get("mmr"):                     # в PDF итогов MMR нет — берём из списка до торгов
            rec["mmr"] = f"{mmr:.0f}"
            changed = True
        # Что было известно до торгов — в итог: потом по нему видно, почему машина ушла дешевле или дороже.
        kbb = parse_money(row.get("kbb_private_party_usd"))
        if kbb and not rec.get("kbb") and not row.get("kbb_from_window_field"):
            rec["kbb"] = f"{kbb:.0f}"
            changed = True
        remarks = row.get("auction_notes") or row.get("defects") or ""
        if remarks and not rec.get("remarks"):
            rec["remarks"] = remarks[:300]
            changed = True
        row["auction_result"] = results.describe(rec, mmr)
        row["auction_result_price"] = rec.get("price", "") if rec["outcome"] == "Sold" else ""
    if changed:
        results.save_history(history)
    return _with_market(history, costs)


_MARKET_MEMO: dict = {}


def _with_market(history: dict[str, dict], costs: dict) -> dict:
    """Настройки с «рынком» площадок и поправкой гибридов по вашим итогам. Пересчёт — только когда итоги, журнал KBB
    или настройки поменялись (раньше — на каждый поиск, ~0,5 с). history здесь — то же, что в файле (сохранено выше)."""
    key = (csvcache.stamp(results.HISTORY_PATH), csvcache.stamp(analytics.KBB_LOG_PATH), json.dumps(costs, sort_keys=True, default=str))
    hit = _MARKET_MEMO.get("v")
    if hit and hit[0] == key and key[0] is not None:
        return hit[1]
    own = {name: s for name, s in results.stats(history).items() if s["enough"]}
    # CarMax: своя доля «цена ÷ KBB» площадки (Chino, Oxnard …), когда своих продаж достаточно.
    joined = analytics.joined_sales(history, analytics.load_kbb_log(shared=True))
    for place, extra in analytics.market_overrides(joined).items():
        own[place] = {**own.get(place, {}), **extra}
    costs = {**costs, "hybrid": {**(costs.get("hybrid") or {}), **analytics.hybrid_factor(joined, costs)}}
    out = {**costs, "market_by_location": own} if own else costs
    _MARKET_MEMO["v"] = (key, out)
    return out


OWNERS_PATH = DATA_DIR / "owners.json"                 # AutoCheck: VIN → {owners, note, date}
OWNERS_PER_RUN = 60
OWNERS_WARN = 3                                          # от стольких владельцев — пометка в вердикте


REJECTED_PATH = DATA_DIR / "rejected.json"             # «🚫 Отбой — не покупать»: VIN → {date, car, at}
SITE_NOTES_PATH = DATA_DIR / "site_notes.json"         # ваш текст в Notes на CarMax, присланный расширением: VIN → {text, at}
MANUAL_PATH = DATA_DIR / "inspect_manual.json"         # «На осмотр» из окна: VIN → {date, car, at}
# Carfax сам: машине с KBB (любым) расширение по очереди открывает отчёт на Carfax Online. VIN → {n: попыток, at}.
CARFAX_AUTO_PATH = DATA_DIR / "carfax_auto.json"
# Вход на Carfax Online: сайт попросил войти или подтвердить вход по телефону — {need, note, at}. Пока need — заказов Carfax
# нет (ни одной новой вкладки), окно показывает «Carfax: нужен вход»; снимает — отчёт пришёл или расширение увидело, что вы вошли.
CARFAX_LOGIN_PATH = DATA_DIR / "carfax_login.json"
CARFAX_LOGIN_NOTE = "Carfax просит войти — войдите на Carfax Online в Chrome на Mac"
BMW_WMI = ("WBA", "WBS", "WBY", "WBX", "5UX", "5UJ", "5YM", "4US")    # первые знаки VIN у BMW
KBB_BMW_FIXED_AT = dt.datetime(2026, 11, 14, 12, 0).timestamp()        # с этой версии BMW ищется на KBB по серии
MB_WMI = ("WDD", "WDB", "WDC", "WDF", "W1K", "W1N", "W1V", "55S", "4JG")   # Mercedes-Benz
KBB_MB_FIXED_AT = dt.datetime(2026, 11, 15, 12, 0).timestamp()         # с этой версии Mercedes ищется на KBB по классу
CARFAX_AUTO_TRIES = 2                 # не вышло дважды (Carfax не нашёл отчёт, не открылся) — больше не пробуем
CARFAX_AUTO_RETRY = 2 * 3600          # вторая попытка — не раньше чем через 2 часа
CARFAX_AUTO_GAP = 20                  # секунд между заказами — по одному, как человек
CARFAX_AUTO_PER_DAY = 300             # больше за сутки не заказываем (costs.json: carfax_auto.per_day)
CARFAX_AUTO_RECENT: list[str] = []    # последние авто-заказы: три ошибки подряд — пауза на час
VRP_PATH = DATA_DIR / "vrp.json"                       # вход на vin-reports-pro.com (VinTrace): {email, password} — только на этом компьютере


def load_vrp() -> dict:
    try:
        return json.loads(VRP_PATH.read_text(encoding="utf-8")) if VRP_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def save_vrp(email: str, password: str | None) -> dict:
    """password=None — оставить прежний (в окне пароль не показывается). Файл — только для вашей учётной записи (600)."""
    old = load_vrp()
    data = {"email": str(email or "").strip(), "password": old.get("password", "") if password is None else str(password)}
    VRP_PATH.parent.mkdir(parents=True, exist_ok=True)
    VRP_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    try:
        VRP_PATH.chmod(0o600)
    except OSError:
        pass
    return data


PHOTOS_PATH = DATA_DIR / "photo_seen.json"           # фото на карточке лота CarMax (расширение): номер машины → {vin, count, photo, at}


def load_photos() -> dict[str, dict]:
    try:
        return json.loads(PHOTOS_PATH.read_text(encoding="utf-8")) if PHOTOS_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def save_photos(cars: list[dict]) -> int:
    """Расширение посмотрело карточку лота: сколько на ней фото (0 — «Check back for images»)."""
    data, changed = load_photos(), 0
    for car in cars:
        stock = str(car.get("stock") or "").strip()
        if not stock.isdigit():
            continue
        try:
            count = int(car.get("count"))
        except (TypeError, ValueError):
            continue
        rec = {"vin": str(car.get("vin") or "").upper(), "count": count, "photo": str(car.get("photo") or "")[:300], "at": time.time()}
        if (data.get(stock) or {}).get("count") != count or (data.get(stock) or {}).get("vin") != rec["vin"]:
            data[stock] = rec
            changed += 1
    if changed:
        PHOTOS_PATH.parent.mkdir(parents=True, exist_ok=True)
        PHOTOS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    return changed


def apply_lot_photos(row: dict, photos: dict) -> None:
    """Карточка лота свежее страницы поиска — её знание о фото главнее (список CarMax обновляет фото позже карточки)."""
    stock = (re.search(r"/vehicledetail/(\d+)", row.get("lot_url", "")) or [None, ""])[1]
    rec = photos.get(stock) if stock else None
    if not rec or float(rec.get("at") or 0) <= float(row.get("_saved") or 0):
        return
    if rec.get("vin") and row.get("vin") and rec["vin"] != str(row["vin"]).upper():
        return
    if rec.get("count", 0) > 0:
        row["no_photos"], row["photo_count"] = "", str(rec["count"])
        if rec.get("photo") and not row.get("photo_main_url"):
            row["photo_main_url"] = rec["photo"]
    elif rec.get("count") == 0:
        row["no_photos"], row["photo_count"] = "да", "0"


def load_site_notes() -> dict[str, dict]:
    try:
        return json.loads(SITE_NOTES_PATH.read_text(encoding="utf-8")) if SITE_NOTES_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def save_site_notes(cars: list[dict]) -> int:
    """Расширение прислало текст Notes с CarMax (как он сейчас в поле). Свежее страницы — его и показываем."""
    data, changed = load_site_notes(), 0
    for car in cars:
        vin = str(car.get("vin") or "").strip().upper()
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin):
            continue
        text = str(car.get("text") or "")[:3000]
        if (data.get(vin) or {}).get("text") != text:
            data[vin] = {"text": text, "at": time.time()}
            changed += 1
    if changed:
        SITE_NOTES_PATH.parent.mkdir(parents=True, exist_ok=True)
        SITE_NOTES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    return changed


def load_rejected() -> dict[str, dict]:
    try:
        return json.loads(REJECTED_PATH.read_text(encoding="utf-8")) if REJECTED_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def load_manual() -> dict[str, dict]:
    try:
        return json.loads(MANUAL_PATH.read_text(encoding="utf-8")) if MANUAL_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def set_manual(vin: str, on: bool, car: str = "") -> bool:
    """«На осмотр»: посмотрели лот — машину надо осмотреть самому (повреждения, нет фото …); ещё раз — убрать.
    Добавили после «🚫 Отбоя» — отбой снимается: последнее решение главнее. Убрали — пометка off: машину, которая
    попала в список сама (есть KBB), программа туда больше не вернёт."""
    vin = str(vin or "").strip().upper()
    if not vin:
        return False
    data = load_manual()
    if on:
        data[vin] = {"date": time.strftime("%Y-%m-%d"), "car": str(car or "")[:120], "at": time.time()}
        if vin in load_rejected():
            set_rejected(vin, False)
    else:
        data[vin] = {"off": True, "date": time.strftime("%Y-%m-%d"), "car": str(car or (data.get(vin) or {}).get("car") or "")[:120], "at": time.time()}
    MANUAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANUAL_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return True


def set_rejected(vin: str, on: bool, car: str = "") -> bool:
    """Отбой после просмотра лота: машина уходит из списка, списка на печать и автозапроса KBB; «вернуть» — обратно."""
    vin = str(vin or "").strip().upper()
    if not vin:
        return False
    data = load_rejected()
    if on:
        data[vin] = {"date": time.strftime("%Y-%m-%d"), "car": str(car or "")[:120], "at": time.time()}
    else:
        data.pop(vin, None)
    REJECTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    REJECTED_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return True


def load_owners() -> dict[str, dict]:
    try:
        return json.loads(OWNERS_PATH.read_text(encoding="utf-8")) if OWNERS_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def save_owners(cars: list[dict]) -> int:
    """Расширение прислало число владельцев из AutoCheck. 0 — не нашло (повторим не раньше чем через сутки)."""
    data = load_owners()
    done = 0
    for car in cars:
        vin = str(car.get("vin") or "").strip().upper()
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin):
            continue
        try:
            owners = int(car.get("owners") or 0)
        except (TypeError, ValueError):
            owners = 0
        if not owners and data.get(vin, {}).get("owners"):
            continue                                   # уже знаем — неудачная попытка не затирает
        rec = {"owners": owners if 0 < owners < 20 else 0, "note": str(car.get("note") or "")[:200], "date": time.strftime("%Y-%m-%d")}
        try:
            accidents = int(car.get("accidents"))
        except (TypeError, ValueError):
            accidents = -1
        if 0 <= accidents < 30:                         # ДТП из того же отчёта; -1 — не нашли (оставляем прежнее)
            rec["accidents"], rec["accidents_note"] = accidents, str(car.get("accidents_note") or "")[:120]
        elif "accidents" in data.get(vin, {}):
            rec["accidents"], rec["accidents_note"] = data[vin]["accidents"], data[vin].get("accidents_note", "")
        data[vin] = rec
        done += 1
    OWNERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    OWNERS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    return done


OWNERS_SCOPE: dict = {"vins": [], "at": 0.0}       # машины из списка окна, для которых нажали «👤 Владельцы»


PHOTOS_PER_RUN = 100
PHOTOS_RECHECK_HOURS = 2


def photos_needed(rows: list[dict]) -> list[dict]:
    """Машины CarMax «без фото» с торгами впереди — чьи карточки лотов посмотреть: сначала ставки, избранное,
    популярные; карточки, проверенные последние 2 часа, — не снова."""
    seen = load_photos()
    fresh = time.time() - PHOTOS_RECHECK_HOURS * 3600
    out = []
    for r in sorted(rows, key=lambda r: (not r.get("my_proxy_usd"), not r.get("favorite"), not r.get("popular"), -expected_gain(r))):
        stock = (re.search(r"/vehicledetail/(\d+)", r.get("lot_url", "")) or [None, ""])[1]
        if (r.get("auction") != "CarMax" or r.get("no_photos") != "да" or r.get("passed") or r.get("rejected") or not stock
                or float((seen.get(stock) or {}).get("at") or 0) > fresh):
            continue
        out.append({"stock": stock, "vin": r.get("vin", "")})
        if len(out) >= PHOTOS_PER_RUN:
            break
    return out


def owners_needed(rows: list[dict]) -> list[str]:
    """Кому спросить AutoCheck: машины CarMax впереди торгов, не «ПРОПУСТИТЬ», не убранные из избранного,
    без известного числа владельцев — сначала избранное и популярные, по выгоде."""
    known = load_owners()
    today = time.strftime("%Y-%m-%d")
    if OWNERS_SCOPE["vins"] and time.time() - OWNERS_SCOPE["at"] < 1800:     # кнопку нажали со списком окна — только эти
        return [v for v in OWNERS_SCOPE["vins"] if not ((known.get(v) or {}).get("owners") and "accidents" in known[v])][:OWNERS_PER_RUN]
    out = []
    for r in sorted(rows, key=lambda r: (not r.get("favorite"), r.get("group") != "popular", -expected_gain(r))):
        vin = r.get("vin", "")
        rec = known.get(vin) or {}
        if (r.get("auction") != "CarMax" or not vin or r.get("passed") or r.get("favorite_removed") or r.get("rejected")
                or r.get("calc_verdict", "").startswith("ПРОПУСТИТЬ") or (rec.get("owners") and "accidents" in rec) or rec.get("date") == today):
            continue
        out.append(vin)
        if len(out) >= OWNERS_PER_RUN:
            break
    return out


FAVORITES_PATH = DATA_DIR / "favorites.json"          # машины, отмеченные звёздочкой на CarMax: {VIN: карточка}
FAVORITES_DAYS = 21


def load_favorites() -> dict[str, dict]:
    try:
        return json.loads(FAVORITES_PATH.read_text(encoding="utf-8")) if FAVORITES_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def favorite_click(card: dict) -> tuple[float, bool] | None:
    """Последняя звёздочка по этой машине из расширения: (когда, в избранном ли). Старые записи — только с датой."""
    added = float(card.get("at") or 0) or (time.mktime(time.strptime(card["added"], "%Y-%m-%d")) if card.get("added") else 0)
    removed = float(card.get("removed_at") or 0)
    if removed and removed >= added:
        return removed, False
    return (added, True) if added else None


def remove_favorites(cars: list[dict]) -> int:
    """Звёздочку на CarMax сняли — машина уходит из списка на печать, и Notes ей больше не пишем
    (CarMax сам кладёт в избранное машину, которой пишут заметку)."""
    favs = load_favorites()
    by_stock = {c.get("stock"): v for v, c in favs.items() if c.get("stock")}
    now, done = time.time(), 0
    for car in cars:
        vin = str(car.get("vin") or "").strip().upper() or by_stock.get(str(car.get("stock") or ""), "")
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin):
            continue
        card = favs.setdefault(vin, {"vin": vin, "stock": str(car.get("stock") or "")})
        card["removed_at"] = now
        done += 1
    FAVORITES_PATH.parent.mkdir(parents=True, exist_ok=True)
    FAVORITES_PATH.write_text(json.dumps(favs, ensure_ascii=False, indent=0), encoding="utf-8")
    return done


def add_favorites(cars: list[dict], costs: dict) -> dict:
    """Звёздочка на CarMax → машина в окне программы; кому нужен KBB — адрес KBB-автопилота для них (одна вкладка)."""
    from .normalize import split_model

    favs = load_favorites()
    known = analytics.load_kbb_log()
    saved = load_kbb()
    need, added = [], 0
    today = time.strftime("%Y-%m-%d")
    for car in cars:
        vin = str(car.get("vin") or "").strip().upper()
        if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin):
            continue
        card = {k: str(car.get(k) or "")[:2000] for k in ("stock", "title", "lane_run", "location", "miles", "announcements", "notes", "start", "lot_url", "photo")}
        card["vin"], card["added"], card["at"] = vin, favs.get(vin, {}).get("added") or today, time.time()
        added += vin not in favs
        favs[vin] = card
        if vin in known or vin in saved or re.search(r"\bKBB\s*(PP)?\s*\$?\s*[\d,]{3,}", card["notes"], re.I):
            continue                                   # KBB уже есть — не запрашиваем заново
        found = re.match(r"((?:19|20)\d\d)\s+(\S+)\s+(.*)", card["title"].strip())
        miles = re.sub(r"\D", "", card["miles"])
        if miles and int(miles) > auto_max_miles(costs):
            continue                                   # пробег больше 170 000 — KBB сам не запрашиваем
        if found and miles:
            model, trim = split_model(found.group(3))
            need.append({"v": vin, "y": found.group(1), "mk": found.group(2), "md": model, "t": trim, "mi": miles})
    FAVORITES_PATH.parent.mkdir(parents=True, exist_ok=True)
    FAVORITES_PATH.write_text(json.dumps(favs, ensure_ascii=False, indent=0), encoding="utf-8")
    url = ""
    if need:
        first = need[0]
        url = kbb_site.browser_url(costs, first["y"], first["mk"], first["md"], first["mi"]).split("#")[0] + "#la=" + quote(json.dumps(need, ensure_ascii=False))
    return {"added": added, "need_kbb": len(need), "url": url, "cars": json.dumps(need, ensure_ascii=False)}


SCAN_HOURS = 168          # «📷 скан»: лоты со страниц за неделю (машины ближайших торгов)


def scan_brief(row: dict) -> dict:
    """Машина для ответа телефону: коротко — что это, где, сколько стоит брать."""
    return {"vin": str(row.get("vin", "")).upper(), "title": " ".join(str(row.get(k, "")) for k in ("year", "make", "model", "trim")).strip(),
            "place": place_of_row(row), "lot": row.get("lot_number", ""), "sale": row.get("sale_date", ""), "miles": row.get("odometer_miles", ""),
            "notes": row.get("auction_notes", ""), "verdict": row.get("calc_verdict", ""),
            "ceiling": row.get("calc_max_bid_if_defect_usd") or row.get("calc_max_bid_usd") or "", "market": row.get("market_estimate_usd", ""),
            "kbb": row.get("kbb_private_party_usd", ""), "kbb_est": row.get("kbb_estimate_usd", ""),
            "carfax": row.get("carfax_grade", ""), "carfax_score": row.get("carfax_score", ""), "carfax_flags": row.get("carfax_flags", ""),
            "bid": row.get("my_proxy_usd", ""), "take": row.get("phone_take", ""), "scanned": row.get("scanned", "")}


def scan_car(data: dict, folders: list[Path], cache: "PageCache", costs: dict) -> dict:
    """«📷» на телефоне: фото штрихкода VIN, VIN текстом / его хвост или номер лота → машина в списке (как со звёздочкой),
    KBB — командой расширению на Mac (KBB-автопилот в фоновой вкладке), Carfax — автозаказом Carfax Online, первой в очереди.
    Правило 170 000 миль здесь не действует: машину выбрали сами."""
    import base64
    from .normalize import split_model

    texts = [str(data.get("text") or "")[:300]]
    decoded, err = [], ""
    if data.get("image"):
        try:
            raw = base64.b64decode(str(data["image"]).split(",", 1)[-1])
        except ValueError:
            raw = b""
        decoded, err = scan.decode_image(raw) if raw else ([], "фото не пришло")
        texts += decoded
        if not decoded and not err:
            err = "штрихкод на фото не найден — снимите ближе и ровнее, без бликов, или введите VIN / номер лота"
    if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(data.get("vin") or "").upper()):
        texts = [str(data["vin"]).upper()]           # выбрали машину из нескольких
    place = str(data.get("place") or "")[:40]
    rows = [r for r in search_rows(find_pages(folders, SCAN_HOURS), cache, costs) if not r.get("passed") and not r.get("archived")]
    m = scan.match(texts, rows, place)
    out = {"ok": True, "decoded": decoded, "note": m["note"], "how": m["how"], "vin": m["vin"],
           "mac": bool(remote.status()["ext"].get("fresh"))}
    if m["choices"]:
        return {**out, "found": False, "choices": [scan_brief(r) for r in m["choices"]]}
    vin, row = m["vin"], m["row"]
    if not vin:
        return {**out, "ok": False, "error": err or m["note"]}
    favs = load_favorites()
    old = favs.get(vin, {})
    now, today = time.time(), time.strftime("%Y-%m-%d")
    if row:
        car = scan_brief(row)
        year, make, model, trim = (str(row.get(k, "")) for k in ("year", "make", "model", "trim"))
        miles = re.sub(r"\D", "", str(row.get("odometer_miles", "")))
        card = {**old, "vin": vin, "title": car["title"], "lane_run": row.get("lot_number", ""), "location": row.get("location", ""),
                "miles": miles, "announcements": old.get("announcements") or row.get("defects", ""), "start": row.get("sale_date", ""),
                "lot_url": row.get("lot_url", ""), "photo": row.get("photo_main_url", "")}
        have_kbb = bool(row.get("kbb_private_party_usd"))
        have_cf = bool(row.get("carfax_url") or row.get("carfax_saved") or row.get("carfax_score"))
    else:                                            # не среди лотов: год / марка / модель — по VIN от NHTSA, пробег — с телефона
        dec = scan.vpic(vin) if scan.check_ok(vin) else {}
        year, make = dec.get("year", ""), dec.get("make", "")
        model, trim = split_model(f"{dec.get('model', '')} {dec.get('trim', '')}".strip()) if dec else ("", "")
        miles = re.sub(r"\D", "", str(data.get("miles") or "")) or re.sub(r"\D", "", str(old.get("miles", "")))
        title = " ".join(x for x in (year, make, model, trim) if x) or old.get("title", "")
        card = {**old, "vin": vin, "title": title, "miles": miles}
        car = {"vin": vin, "title": title, "place": "", "lot": "", "sale": "", "miles": miles, "notes": "",
               "verdict": "", "ceiling": "", "market": "", "kbb": "", "kbb_est": "", "carfax": "", "carfax_score": "", "carfax_flags": "",
               "bid": "", "take": "", "scanned": ""}
        have_kbb = vin in load_kbb()
        have_cf = vin in carfax.load()
        out["decoded_by"] = "NHTSA" if dec else ""
    if card.get("title"):                            # в список (как звёздочка) — строке окна нужна хотя бы машина
        card.update(added=old.get("added") or today, at=now, scan_at=now)
        favs[vin] = card
        FAVORITES_PATH.parent.mkdir(parents=True, exist_ok=True)
        FAVORITES_PATH.write_text(json.dumps(favs, ensure_ascii=False, indent=0), encoding="utf-8")
    if have_kbb:
        kbb_state = "есть"
    elif not (year and make and model):
        kbb_state = "нет модели — VIN не расшифровался"
    elif not miles:
        kbb_state = "нужен пробег"
    else:
        need = [{"v": vin, "y": year, "mk": make, "md": model, "t": trim, "mi": miles}]
        cars = quote(json.dumps(need, ensure_ascii=False))
        url = kbb_site.browser_url(costs, year, make, model, miles).split("#")[0] + "#la=" + cars
        kbb_state = remote.add_command({"type": "open-bg", "url": url, "cars": cars}) or "запрошен"
    # Carfax — тем же автозаказом Carfax Online, что и для машин с KBB (не платный vin-reports-pro): отсканированная — первой в очереди.
    pause, pause_note = carfax_auto_pause(load_carfax_auto(), costs)
    cf_state = "есть" if have_cf else ("в очереди первой" if not pause else f"в очереди первой — {pause_note}") if card.get("title") else "не заказан: машина не определилась"
    scan.save_scan(vin, {"how": m["how"] or "vin", "place": car["place"], "lot": car["lot"], "title": car["title"], "miles": miles})
    return {**out, "found": bool(row), "car": car, "kbb": kbb_state, "carfax": cf_state, "listed": bool(card.get("title")),
            "need_miles": kbb_state == "нужен пробег", "error": err if not row else ""}


def favorite_rows(seen_vins: set[str]) -> list[dict[str, str]]:
    """Избранные машины, которых нет в сохранённых списках, — строками окна (как карточки списка CarMax)."""
    from .parsers import empty_row, sites_text

    since = (dt.date.today() - dt.timedelta(days=FAVORITES_DAYS)).isoformat()
    out = []
    for vin, card in load_favorites().items():
        if vin in seen_vins or card.get("added", "") < since or not (favorite_click(card) or (0, False))[1]:
            continue
        row = empty_row()
        row["source_file"], row["parsed_at"] = ("📷 скан на площадке" if card.get("scan_at") and not card.get("lane_run") else "CarMax ★ избранное"), card.get("added", "")
        full = {"vin": vin, "stock": card.get("stock", ""), "lot_url": card.get("lot_url", ""), "photo": card.get("photo", "") or "x",
                "lane_run": card.get("lane_run", ""), "location": card.get("location", ""), "title": card.get("title", ""),
                "miles": re.sub(r"\D", "", card.get("miles", "")), "drive": "", "announcements": card.get("announcements", ""),
                "notes": notes.strip_own(card.get("notes", "")), "status": "", "start": card.get("start", ""), "your_bid": ""}
        try:
            sites_text.row_from_carmax_card(row, full)
        except Exception:  # неполная карточка — пропускаем
            continue
        row["auction"] = "CarMax"
        if not card.get("photo"):
            row["photo_main_url"], row["no_photos"] = "", ""
        out.append(row)
    return out


def set_favorite(row: dict, saved_at: float, card: dict | None) -> None:
    """Избранное CarMax по самому свежему знанию: звёздочка на сохранённой странице или щелчок по ней (расширение).
    row["favorite"] = «1» — в избранном; row["favorite_known"] = «1» — известно, в избранном или нет."""
    scanned = float((card or {}).get("scan_at") or 0)
    if scanned:
        row["scanned"] = time.strftime("%d.%m %H:%M", time.localtime(scanned))
    known = []
    if row.get("carmax_favorite") in ("0", "1"):
        known.append((saved_at, row["carmax_favorite"] == "1"))
    click = favorite_click(card) if card else None
    if click:
        known.append(click)
    if not known:
        return
    on = max(known, key=lambda k: k[0])[1]
    # Отсканировали на площадке — машина в списке, пока звёздочку не сняли позже скана (страница без звёздочки не в счёт).
    if scanned and scanned > float((card or {}).get("removed_at") or 0):
        on = True
    row["favorite"], row["favorite_known"] = ("1" if on else ""), "1"
    # Машина с вашей заметкой вне избранного — её убрали сами: заметку CarMax сразу кладёт в избранное.
    if not on and (row.get("site_notes") or (click and not click[1])):
        row["favorite_removed"] = "1"


_ROWS_MEMO: dict = {}
_ROWS_COSTS: dict = {}          # ключ расчёта → настройки, с которыми считали (с поправками рынка по итогам торгов)
MEMO_EVERY = 600                # полный расчёт не чаще раза в 10 минут, если файлы не менялись («торги прошли» — каждый раз)
_ROWS_LOCKS: dict = {}
_ROWS_GUARD = threading.Lock()


_PREKBB: dict = {}               # прикидка KBB по базе (PreKbb): строится заново, только когда база поменялась


def _pre_kbb(costs: dict, learned: dict) -> "analytics.PreKbb":
    """Оценщик KBB по вашей базе — один на все поиски, пока журнал KBB, итоги и настройки те же (каждый поиск
    строил его заново: 0,85 с). Каждому расчёту — своя копия: он дописывает в неё машины своего списка."""
    key = (csvcache.stamp(analytics.KBB_LOG_PATH), csvcache.stamp(results.HISTORY_PATH),
           json.dumps(learned, sort_keys=True, default=str), json.dumps(costs, sort_keys=True, default=str))
    hit = _PREKBB.get("v")
    if not hit or hit[0] != key:
        hit = _PREKBB["v"] = (key, analytics.PreKbb(analytics.load_kbb_log(shared=True), costs, learned, results.load_history(shared=True)))
    return hit[1].copy()


def vin_rows(vin_q: str, folders: list[Path], cache: "PageCache", costs: dict) -> list[dict[str, str]]:
    """Поиск по VIN (или его концу): считается только машина с этим VIN — сначала за неделю, не нашлась — за 30 дней,
    прошедшие торги тоже (полный расчёт). Раньше считались все машины недели (8 тыс., 17–37 с), а фоновый «прогрев»
    повторял это каждые 90 секунд — и тормозил всё окно."""
    for hours in (168, 24 * 30):
        found = search_rows(find_pages(folders, hours), cache, costs, "", vin=vin_q, archive=True)
        if found:
            return found
    return []


LIST_SETTINGS_PATH = DATA_DIR / "list_settings.json"      # {"manheim": true} — машины Manheim в общем списке (по умолчанию нет)
_LIST_SETTINGS: dict = {}


def manheim_on() -> bool:
    """Машины Manheim в общем списке? По умолчанию — нет: каждый день работаем с CarMax (01.12). Выгрузки Manheim
    по-прежнему читают «🔁 Опт на Manheim» (MMR машин CarMax), перепродажи и повторный Carfax — сами, мимо списка."""
    try:
        stamp = LIST_SETTINGS_PATH.stat().st_mtime
    except OSError:
        return False
    if _LIST_SETTINGS.get("stamp") != stamp:
        try:
            data = json.loads(LIST_SETTINGS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        _LIST_SETTINGS.update(stamp=stamp, manheim=bool(data.get("manheim")))
    return bool(_LIST_SETTINGS.get("manheim"))


def set_manheim(on: bool) -> None:
    data = {}
    try:
        data = json.loads(LIST_SETTINGS_PATH.read_text(encoding="utf-8")) if LIST_SETTINGS_PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    data["manheim"] = bool(on)
    LIST_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    LIST_SETTINGS_PATH.write_text(json.dumps(data), encoding="utf-8")
    _LIST_SETTINGS.clear()


def is_manheim_lots(path: Path) -> bool:
    """Список машин Manheim: выгрузка CSV с сайта или сохранённая закладкой страница Manheim (итоги торгов — не это)."""
    name = path.name.lower()
    if path.suffix.lower() in (".html", ".htm"):
        return name.startswith("manheim_")
    return path.suffix.lower() == ".csv" and manheim_csv.is_export(path)


def list_pages(pages: list[Path]) -> list[Path]:
    """Файлы для общего списка: без списков Manheim, пока Manheim выключен (их тысячи — пересчёт шёл в разы дольше)."""
    return pages if manheim_on() else [p for p in pages if not is_manheim_lots(p)]


def search_rows(pages: list[Path], cache: PageCache, costs: dict, *args, **kwargs) -> list[dict[str, str]]:
    """Тот же расчёт для тех же файлов — один раз. Окно, расширение (заметки) и «KBB для проданных» спрашивают
    почти одновременно; пока идёт KBB-автопилот, новые файлы приходят каждые 2–3 секунды — без этого запросы
    копились и окно «зависало». Одинаковые запросы ждут первый, а не считают заново."""
    if not kwargs.get("vin"):                    # по VIN — все файлы, Manheim тоже
        pages = list_pages(pages)
    def stamp(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0
    key = (tuple((str(p), stamp(p)) for p in pages), json.dumps(costs, sort_keys=True, default=str), args, tuple(sorted(kwargs.items())),
           _memo_stamps(), int(time.time() // MEMO_EVERY))
    with _ROWS_GUARD:
        lock = _ROWS_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if key in _ROWS_MEMO:
            rows = [dict(r) for r in _ROWS_MEMO[key]]
            for r in rows:                             # «торги прошли» зависит от времени — отмечаем заново (это быстро)
                r.pop("today_done", None)
            mark_passed(rows)
            return rows
        box: dict = {}
        rows = _search_rows(pages, cache, costs, *args, _out=box, **kwargs)
        with _ROWS_GUARD:
            if len(_ROWS_MEMO) > 8:
                _ROWS_MEMO.clear()
                _ROWS_LOCKS.clear()
                _ROWS_COSTS.clear()
            # Ключ — с временем файлов базы после расчёта: сам расчёт мог дописать итоги / журнал KBB.
            after = key[:4] + (_memo_stamps(), key[5])
            _ROWS_MEMO[after] = rows
            _ROWS_COSTS[after] = box.get("costs", costs)
        return [dict(r) for r in rows]


def _memo_stamps() -> tuple:
    """Время файлов базы: что-то поменялось (KBB, ставки, итоги, избранное …) — расчёт заново."""
    def stamp(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0
    return tuple(stamp(p) for p in (KBB_PATH, BIDS_PATH, results.HISTORY_PATH, analytics.KBB_LOG_PATH, FAVORITES_PATH, OWNERS_PATH, voice.LOCAL_PATH,
                                    voice.WINDOW_PATH, REJECTED_PATH, SITE_NOTES_PATH, PHOTOS_PATH, carfax.PATH, MANUAL_PATH, fb_market.PATH, liquidity.MMR_PATH, cargurus.PATH, flip.OBS_PATH))


class _SameKbb:
    """Пересчёт одной машины: прикидка KBB — та же, что в общем расчёте (базу похожих машин заново не строим)."""

    def __init__(self, row: dict) -> None:
        self.row = row

    def add_rows(self, rows: list[dict]) -> None:
        pass

    def estimate(self, *args, **kwargs):
        from types import SimpleNamespace
        value = parse_money(self.row.get("kbb_estimate_usd"))
        if not value:
            return None
        return SimpleNamespace(value=value, raw=parse_money(self.row.get("kbb_estimate_raw_usd")) or None,
                               source=self.row.get("kbb_estimate_source", ""), n=10 ** 6)


def _with_bid(row: dict, usd: float | None, costs: dict, owners: dict) -> dict:
    """Машина с новой ставкой: тот же расчёт, что в общем списке, — но только для неё."""
    r = dict(row)
    r.pop("my_bid_from_window", None)
    r.pop("mp_removed", None)
    if usd:
        r["my_proxy_usd"], r["my_bid_from_window"] = f"{usd:.0f}", "1"
    else:
        r["my_proxy_usd"], r["mp_removed"] = "", "1"
    apply_to_rows([r], costs, estimator=_SameKbb(row))
    goal_bids([r], costs)
    _owners_note(r, owners)
    return r


def recalc_bid(vin: str, usd: float | None) -> dict | None:
    """Ставку вписали в окне: пересчитать только эту машину (доли секунды, а не 5–10 с на все машины) — в уже
    посчитанных списках (они остаются в силе) и для окна. Машины нет в посчитанном — None (окно обновится целиком)."""
    vin = vin.upper()
    owners = load_owners()
    fresh = None
    with _ROWS_GUARD:
        for key in list(_ROWS_MEMO):
            rows, costs = _ROWS_MEMO[key], _ROWS_COSTS.get(key)
            places = [i for i, r in enumerate(rows) if str(r.get("vin", "")).upper() == vin]
            if not places or costs is None:
                continue                                 # машины в этом списке нет (фильтр «Потолок до») — посчитается заново
            for i in places:
                rows[i] = fresh = _with_bid(rows[i], usd, costs, owners)
            new_key = key[:4] + (_memo_stamps(),) + key[5:]
            _ROWS_MEMO[new_key] = _ROWS_MEMO.pop(key)
            _ROWS_COSTS[new_key] = _ROWS_COSTS.pop(key)
            _ROWS_LOCKS.setdefault(new_key, threading.Lock())
    return fresh


def mark_inspect(vin: str, on: bool, car: str = "") -> bool:
    """«На осмотр» / убрать в окне: сохранить и поправить машину в уже посчитанных списках на месте — окно не ждёт
    пересчёта всех машин (5–15 с). Снялся «Отбой» — список меняется, тогда считается заново."""
    vin = str(vin or "").strip().upper()
    was_rejected = vin in load_rejected()
    before = _memo_stamps()
    if not set_manual(vin, on, car):
        return False
    if was_rejected and on:
        return True
    after, day = _memo_stamps(), time.strftime("%Y-%m-%d")
    with _ROWS_GUARD:
        for key in list(_ROWS_MEMO):
            if key[4] != before:
                continue                                 # посчитано до других изменений — пусть посчитается заново
            for r in _ROWS_MEMO[key]:
                if str(r.get("vin", "")).upper() == vin:
                    r.pop("inspect_manual", None)
                    r.pop("inspect_off", None)
                    r["inspect_manual" if on else "inspect_off"] = day
            new_key = key[:4] + (after,) + key[5:]
            _ROWS_MEMO[new_key] = _ROWS_MEMO.pop(key)
            if key in _ROWS_COSTS:
                _ROWS_COSTS[new_key] = _ROWS_COSTS.pop(key)
            _ROWS_LOCKS.setdefault(new_key, threading.Lock())
    return True


def _search_rows(pages: list[Path], cache: PageCache, costs: dict, query: str = "", year_from: int | None = None,
                year_to: int | None = None, max_miles: int | None = None, kbb: float | None = None,
                only_no_photos: bool = False, max_bid: float | None = None, archive: bool = False, vin: str = "",
                _out: dict | None = None) -> list[dict[str, str]]:
    """Машины для окна. Прошедшие торги («архив») без archive=True полностью не считаются: у них — итог торгов,
    KBB и «был раньше» (всё это идёт в базу итогов и журнал KBB, то есть в аналитику), но без расчёта ставки,
    Carfax, рынка и ликвидности; в списке они с пометкой row["archived"]. Окно показывает их галочкой «🗄 Архив».
    На 26.11: 7 тыс. из 8,2 тыс. машин недели — прошедшие торги; без них расчёт в 5–7 раз быстрее.
    vin — только машины с этим VIN (или его концом)."""
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    latest: list[dict[str, str]] = []
    saved_kbb = load_kbb()
    # Своя база KBB (kbb_history.csv): KBB, полученный раньше, — к машине по VIN, даже когда страницы KBB
    # уже старше «Файлы за, часов» или удалены из «Загрузок». Не старше KBB_FROM_LOG_DAYS и при том же пробеге.
    known_kbb = analytics.load_kbb_log()
    log_since = (dt.date.today() - dt.timedelta(days=KBB_FROM_LOG_DAYS)).isoformat()
    bids = load_bids()
    kbb_cfg = costs.get("kbb_page") or {}
    condition = kbb_cfg.get("condition", "good")
    kbb_pages = kbb_page.Index([{**r, "_date": time.strftime("%Y-%m-%d", time.localtime(saved_time(p)))}
                                for p, r in ((p, cache.kbb(p)) for p in pages) if r and r.get("miles")])   # без пробега — не подставляем
    # Новые файлы первыми: дубликаты берутся из свежего. В конце — машины со звёздочкой на CarMax, которых нет в списках.
    favorites = load_favorites()
    lot_photos = load_photos()
    sources = [(saved_time(path), cache.rows(path)) for path in pages] + [(time.time(), favorite_rows(set()))]
    # День торгов машины — с самой свежей страницы, где он указан: в части видов CarMax (watch list) даты нет,
    # и машина со свежей страницы без даты на следующий день пряталась как «без даты торгов» (A/2 Murrieta 23.10).
    sale_days: dict[str, str] = {}
    for _, page_rows in sources:
        for row in page_rows:
            if row.get("vin") and row.get("sale_date"):
                sale_days.setdefault(row["vin"], row["sale_date"])
    for saved_at, page_rows in sources:
        for row in page_rows:
            row["_saved"] = saved_at
            if not row.get("sale_date") and sale_days.get(row.get("vin", "")):
                row["sale_date"] = sale_days[row["vin"]]
            set_favorite(row, saved_at, favorites.get(row.get("vin", "")))
            key = row.get("vin") or f"{row.get('auction')}:{row.get('lot_number')}:{row.get('location')}"
            # Машину решает самый свежий файл: сначала «уже видели», потом фильтры — иначе вчерашняя строка
            # (ещё без фото, с другим пробегом) проходила фильтр «без фото», когда сегодняшняя его не проходила.
            if key in seen:
                continue
            seen.add(key)
            apply_lot_photos(row, lot_photos)  # фото на карточке лота появились раньше, чем в списке поиска
            latest.append(row)                 # самая свежая строка машины — для «Wait Pictures», даже если фильтр её не берёт
            if vin and vin not in str(row.get("vin", "")).upper():
                continue
            if not matches(row, query, year_from, year_to, max_miles):
                continue
            if only_no_photos and row.get("no_photos") != "да":
                continue
            bid = bids.get(row.get("vin", ""))
            if bid and bid.get("usd"):        # ставка, вписанная в окне, — главнее «MP …» из заметки
                row["my_proxy_usd"] = str(bid["usd"])
                row["my_bid_from_window"] = "1"
            elif bid and bid.get("removed"):  # ставку стёрли в окне — «MP …» из Notes на CarMax её не возвращает
                row["mp_removed"] = "1"
                noted = parse_money(row.get("my_proxy_usd"))
                was = parse_money(str(bid.get("was") or ""))
                # Та же сумма или страница сохранена до того, как стёрли, — это старая ставка. Новая «MP …» другой суммой,
                # вписанная на CarMax уже после, — считается.
                if noted and (not was or round(noted) == round(was) or float(row.get("_saved") or 0) <= float(bid.get("at") or 0)):
                    row["my_proxy_usd"] = ""
            own = saved_kbb.get(row.get("vin", ""))
            if own:                          # вписан в окне по этому VIN — главнее всего
                row["kbb_private_party_usd"] = f"{float(own['usd']):.0f}"
                row["kbb_entered"] = " ".join(x for x in (own.get("source", "вручную"), own.get("note", ""), own.get("date", "")) if x)
                row["kbb_url"] = own.get("url", "")
                row["kbb_date"] = own.get("date", "")
            elif not row.get("kbb_private_party_usd"):
                page = kbb_pages.find(row, int(kbb_cfg.get("max_miles_gap", 3000)))
                if page and page["private_party"].get(condition):
                    row["kbb_private_party_usd"] = str(page["private_party"][condition])
                    row["kbb_entered"] = f"страница KBB: {kbb_page.describe(page)}"
                    row["kbb_date"] = page.get("_date", "")
                    if page["zip"] != str(kbb_cfg.get("zip", "92620")):
                        row["needs_review"] = "; ".join(x for x in (row.get("needs_review", ""), f"KBB для ZIP {page['zip']}, не {kbb_cfg.get('zip', '92620')}") if x)
            logged = known_kbb.get(row.get("vin", "")) if not row.get("kbb_private_party_usd") else None
            if logged and logged.get("kbb") and logged.get("date", "") >= log_since:
                miles_now, miles_then = parse_money(row.get("odometer_miles")), parse_money(logged.get("miles"))
                if not (miles_now and miles_then) or abs(miles_now - miles_then) <= int(kbb_cfg.get("max_miles_gap", 3000)):
                    row["kbb_private_party_usd"] = logged["kbb"]
                    row["kbb_entered"] = f"из вашей базы KBB: {logged.get('date', '')}" + (f", {int(miles_then):,} миль" if miles_then else "")
                    row["kbb_date"] = logged.get("date", "")
            if kbb and not (row.get("kbb_private_party_usd") or row.get("retail_estimate_usd")):
                row["kbb_private_party_usd"] = f"{kbb:.0f}"
                row["kbb_from_window_field"] = "1"           # не настоящий KBB этой машины — в базу не пишем
                row["needs_review"] = "; ".join(x for x in (row.get("needs_review", ""), "KBB — из окна поиска, одинаковый для всех") if x)
            rows.append(row)
    # Архив: торги прошли — дальше только то, что нужно базе итогов и журналу KBB (аналитика), без расчёта ставки.
    mark_passed(rows)
    archived = [] if archive else [r for r in rows if r.get("passed")]
    if archived:
        rows = [r for r in rows if not r.get("passed")]
    if _out is not None:
        _out["archived"] = len(archived)
    waits = photo_wait.load()
    if photo_wait.update(latest, waits):              # «Wait Pictures»: ждём фото — и отмечаем, когда появились
        try:
            photo_wait.save(waits)
        except OSError:
            pass
    kbb_log = analytics.load_kbb_log()
    if analytics.record_kbb(rows + archived, kbb_log):            # каждый настоящий KBB — в свою базу
        analytics.save_kbb_log(kbb_log)
    costs = attach_results(rows + archived, pages, cache, costs)
    if _out is not None:
        _out["costs"] = costs                          # с этими настройками считаем — для пересчёта одной машины (ставка)
    lot_status_notes(rows + archived)
    mark_passed(rows)
    try:
        review.remember(rows)                       # прогноз до торгов — для «Разбора торгов» после них
    except OSError:
        pass
    # Машинам без KBB — предварительная цена продажи по вашей базе (KBB ÷ MMR той же модели), а не MMR × 1.3.
    learning = kbb_learning.load()
    _safe("Facebook", fb_market.attach, rows, costs)   # Facebook Marketplace (Muse): цены похожих объявлений — в цену продажи
    _safe("CarGurus", cargurus.attach, rows, costs)    # CarGurus (Claude в Chrome): IMV и конкуренты в 50 милях — в цену продажи
    _safe("MMR", liquidity.attach_mmr, rows)           # MMR, вписанный в окне, — в расчёт (у кого своего нет)
    _safe("Carfax", carfax.attach, rows, vin_features.engine)   # Carfax — до расчёта: ДТП, владельцы, аренда — скидка; рама, титул — стоп
    # нет похожих в базе KBB — по вашим итогам продаж CarMax той же модели
    history = results.load_history(shared=True)
    apply_to_rows(rows, costs, estimator=_pre_kbb(costs, learning["learned"]))
    _safe("ликвидность", liquidity.attach, rows, history)   # ликвидность: ваши итоги торгов по модели + MMR ÷ KBB
    # Опт на Manheim: MMR машин CarMax (вписанный или прикидка по выгрузкам Manheim) и потолок перепродажи — flip.py
    _safe("Опт на Manheim", flip.attach, rows, costs, sorted({p.parent for p in pages}), history)
    # Civic, Corolla, Accord, Camry, CT 200h с брендированным титулом — не рассматриваем вовсе: ни в списке, ни на осмотре, ни на телефоне.
    rows = [r for r in rows if not r.get("branded_hidden")]
    goal_bids(rows, costs)                           # ставка на 15% прибыли — под потолком (10%)
    # прикидка → настоящий KBB: насколько ошиблись, поправка на будущее. Запоминаем по полному списку окна: у поиска
    # («corolla») прикидка чуть другая (другие похожие в списке) — и файл (1,7 МБ) переписывался на каждый поиск.
    if kbb_learning.update(rows, learning) and not (query or vin or year_from or year_to or max_miles or kbb or only_no_photos or max_bid):
        try:
            kbb_learning.save(learning)
        except OSError:
            pass
    # Вкладки окна: популярные модели (Civic, Camry, RAV4 …), электромобили, пикапы, остальные; в каждой — сверху самые выгодные.
    for r in archived:
        r["archived"] = "1"
    rows += archived
    limit = auto_max_miles(costs)
    for r in rows:
        r["place"] = place_of_row(r)
        # Пробег больше 170 000 — KBB-автопилот, «KBB на неделю», пачка 15+5+5+5, звёздочка и «Carfax сам» эту машину пропускают.
        r["auto_skip"] = f"пробег больше {limit:,} миль — KBB и Carfax сами не запрашиваются (у машины — кнопками можно)" if (parse_money(r.get("odometer_miles")) or 0) > limit else ""
        r["popular"] = "да" if popular.is_popular(r, costs) else ""
        try:
            miles = int(float(r.get("odometer_miles") or 0))
        except ValueError:
            miles = 0
        r["high_miles_value"] = "да" if r["popular"] and HIGH_MILES[0] <= miles <= HIGH_MILES[1] else ""
        r["group"] = "popular" if r["popular"] else "truck" if popular.is_pickup(r) else "ev" if is_electric(r) else "other"
    voice.attach(rows)                               # надиктовано на аукционе — в окно, список на печать и Notes
    if max_bid:                              # дороже своего бюджета — не показываем; со ставкой и «Беру» с осмотра — всегда
        rows = [r for r in rows if float(r.get("calc_max_bid_usd") or 0) <= max_bid or parse_money(r.get("my_proxy_usd"))
                or r.get("phone_take") == "Беру" or r.get("archived")]
    rejected, site_notes, manual = load_rejected(), load_site_notes(), load_manual()
    for r in rows:
        vin = r.get("vin", "").upper()
        if vin in manual and manual[vin].get("off"):  # «убрать с осмотра» в окне — и сама (по KBB) не вернётся
            r["inspect_off"] = manual[vin].get("date", "") or "да"
        elif vin in manual:                          # «На осмотр» из окна — в списке на осмотр всегда
            r["inspect_manual"] = manual[vin].get("date", "") or "да"
        if vin in rejected:
            r["rejected"] = rejected[vin].get("date", "") or "да"
            r["rejected_at"] = str(rejected[vin].get("at") or 0)
        live = site_notes.get(vin)
        if live and float(live.get("at") or 0) > float(r.get("_saved") or 0):    # Notes на CarMax свежее сохранённой страницы
            r["site_notes"] = live.get("text", "")
    owners = load_owners()
    for r in rows:                                   # AutoCheck: владельцев много — продать сложнее, видно сразу
        _owners_note(r, owners)
    rows.sort(key=list_order)
    return rows


BIDS_PATH = DATA_DIR / "my_bids.json"


def load_bids() -> dict[str, dict]:
    try:
        return json.loads(BIDS_PATH.read_text(encoding="utf-8")) if BIDS_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


BID_REMOVED_DAYS = 30                # отметку «ставку стёрли» помним месяц — торги машины давно прошли


def save_bid(vin: str, usd: float | None, was: float | None = None) -> None:
    """Ваша ставка по VIN (вписана в окне); пустое значение — стереть.
    Стёртую ставку помним (usd: None, was — какая была): строка «MP …» в Notes на CarMax остаётся и на сохранённых
    страницах, но ставку больше не возвращает. Новая ставка в окне эту отметку заменяет."""
    bids = load_bids()
    if usd:
        bids[vin] = {"usd": round(usd), "date": time.strftime("%Y-%m-%d")}
    else:
        old = bids.get(vin) or {}
        prev = old.get("usd") or old.get("was") or (round(was) if was else None)
        bids[vin] = {"usd": None, "removed": time.strftime("%Y-%m-%d"), "at": time.time(), "was": prev}
    cutoff = time.time() - BID_REMOVED_DAYS * 86400
    bids = {v: b for v, b in bids.items() if b.get("usd") or float(b.get("at") or 0) > cutoff}
    BIDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    BIDS_PATH.write_text(json.dumps(bids, ensure_ascii=False, indent=1), encoding="utf-8")


def bid_step(usd: float) -> int:
    """Шаг ставки на CarMax (как в итогах торгов): до $2,000 — $50, до $5,000 — $100, дальше — $250."""
    return 50 if usd < 2000 else 100 if usd < 5000 else 250


def goal_bids(rows: list[dict], costs: dict) -> None:
    """Ставка на цель прибыли (profit_goal_pct, 15% от цены продажи): потолок (10%) минус разница целей,
    вниз до шага ставки. Потолок — предел, выше не идём; ставка на 15% — с чего начинать."""
    from .bid import target_profit
    goal = float(costs.get("profit_goal_pct") or 0)
    if not goal:
        return
    for r in rows:
        if str(r.get("calc_verdict", "")).startswith(("ПРОПУСТИТЬ", "НЕВЫГОДНО")):
            continue
        try:
            cap, sale = float(r.get("calc_max_bid_usd") or 0), float(r.get("sale_estimate_usd") or 0)
        except ValueError:
            continue
        extra = sale * goal - target_profit(sale, costs) if cap > 0 and sale > 0 else 0
        if extra <= 0:
            continue
        bid = cap - extra
        step = bid_step(bid)
        if bid >= step:
            r["calc_bid_goal_usd"] = str(int(bid // step * step))
            r["calc_goal_pct"] = f"{goal:.0%}"


def auto_kbb_cars(rows: list[dict], costs: dict, limit: int = 30) -> list[dict]:
    """Популярные машины без фото (NO PICTURES): KBB для них окно запрашивает само — смотреть их всё равно ехать на площадку.
    Только с торгами впереди, без настоящего KBB и не «ПРОПУСТИТЬ»."""
    out = []
    for r in rows:
        if (r.get("popular") and r.get("no_photos") == "да" and not r.get("kbb_private_party_usd") and not r.get("passed") and not export_only(r)
                and not r.get("rejected") and not r.get("auto_skip") and not str(r.get("calc_verdict", "")).startswith("ПРОПУСТИТЬ")
                and (r.get("vin") or r.get("lot_number")) and r.get("year") and r.get("make") and r.get("odometer_miles")):
            car = {k: r.get(k, "") for k in ("vin", "lot_number", "year", "make", "model", "trim", "odometer_miles")}
            car["kbb_open"] = kbb_site.browser_url(costs, car["year"], car["make"], car["model"], car["odometer_miles"])
            out.append(car)
    return out[:limit]


def _real_kbb(row: dict) -> bool:
    return bool(parse_money(row.get("kbb_private_party_usd"))) and not row.get("kbb_from_window_field")


def kbb_week_pool(row: dict) -> bool:
    """Кандидаты «KBB на неделю» (чт 18:00 → пт 9:00): популярные машины с торгами впереди, без стоп-факторов
    (рама, титул, затопление) и без Major Engine/Transmission. Civic, Corolla, Accord, Camry, CT 200h — все («считаем все»),
    кроме брендированного титула."""
    from .inspection import major_defects

    if row.get("passed") or row.get("rejected") or row.get("branded_hidden") or row.get("tmu") or row.get("auto_skip") or export_only(row):
        return False                                 # TMU — не интересны, KBB не берём; пробег > 170 000 и выгрузки Manheim — тоже
    if not (row.get("vin") and row.get("year") and row.get("make") and parse_money(row.get("odometer_miles"))):
        return False
    if row.get("all_in"):
        return True                                  # Civic, Corolla, Accord, Camry, CT 200h — все, любых лет
    if not row.get("popular"):
        return False
    verdict = str(row.get("calc_verdict") or "")
    if verdict.startswith("ПРОПУСТИТЬ") or (verdict.startswith("РИСК") and not row.get("risk_soft")):
        return False                                 # «РИСК: повреждение рамы / кузова» — KBB берём: смотрим её в общем списке
    return not major_defects(row)


def load_kbb_week() -> dict[str, dict]:
    """{VIN: {"n": попыток, "at": когда спрашивали}} за последние 7 дней."""
    try:
        data = json.loads(KBB_WEEK_PATH.read_text(encoding="utf-8")) if KBB_WEEK_PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    since = time.time() - 7 * 86400
    # До 14–15.11.2026 BMW «535» и Mercedes «C300» искались на KBB по номеру (а там «5 Series», «C-Class») — те попытки не считаем.
    def stale(vin: str, at: float) -> bool:
        return (vin[:3] in BMW_WMI and at < KBB_BMW_FIXED_AT) or (vin[:3] in MB_WMI and at < KBB_MB_FIXED_AT)
    return {vin: a for vin, a in (data.get("asked") or {}).items() if isinstance(a, dict) and float(a.get("at") or 0) > since
            and not stale(vin, float(a.get("at") or 0))}


def kbb_week_summary(rows: list[dict], asked: dict[str, dict] | None = None) -> dict:
    """Для окна: сколько кандидатов, у скольких KBB есть, сколько осталось, где KBB не нашёлся."""
    asked = load_kbb_week() if asked is None else asked
    pool = [r for r in rows if kbb_week_pool(r)]
    have = [r for r in pool if _real_kbb(r)]
    failed = [r for r in pool if not _real_kbb(r) and int(asked.get(r["vin"], {}).get("n") or 0) >= KBB_WEEK_TRIES]
    return {"pool": len(pool), "have": len(have), "left": len(pool) - len(have) - len(failed), "failed": len(failed),
            "failed_cars": [f"{place_of_row(r).replace('CarMax ', '')} {r.get('lot_number', '')} {r.get('year', '')} {r.get('make', '')} {r.get('model', '')}".strip()
                            for r in failed[:20]]}


def kbb_week_batch(rows: list[dict], costs: dict, limit: int = KBB_WEEK_BATCH, only_all_in: bool = False) -> dict:
    """Следующая пачка для KBB-автопилота: машины без KBB, сначала ещё не спрошенные, Civic / Corolla / Accord / Camry /
    CT 200h, ближайшие торги, бо́льшая выгода. only_all_in — только эти модели: KBB сразу, как они появились в списках
    аукционов (в любой день, не дожидаясь четверга)."""
    from .inspection import _day as sale_day

    asked = load_kbb_week()
    todo = [r for r in rows if kbb_week_pool(r) and not _real_kbb(r) and int(asked.get(r["vin"], {}).get("n") or 0) < KBB_WEEK_TRIES
            and (r.get("all_in") or not only_all_in)]
    todo.sort(key=lambda r: (int(asked.get(r["vin"], {}).get("n") or 0), 0 if r.get("all_in") else 1,
                             sale_day(r.get("sale_date", "")) or "99", -expected_gain(r)))
    need = []
    for r in todo[:limit]:
        need.append({"v": r["vin"], "y": str(r["year"]), "mk": r["make"], "md": r.get("model", ""), "t": r.get("trim", ""),
                     "mi": re.sub(r"\D", "", str(r["odometer_miles"]))})
        mark = asked.setdefault(r["vin"], {"n": 0})
        mark["n"] = int(mark.get("n") or 0) + 1
        mark["at"] = time.time()
    if need:
        KBB_WEEK_PATH.parent.mkdir(parents=True, exist_ok=True)
        KBB_WEEK_PATH.write_text(json.dumps({"asked": asked}, ensure_ascii=False), encoding="utf-8")
    url = ""
    if need:
        first = need[0]
        url = kbb_site.browser_url(costs, first["y"], first["mk"], first["md"], first["mi"]).split("#")[0] + "#la=" + quote(json.dumps(need, ensure_ascii=False))
    return {"cars": need, "url": url, "cars_json": json.dumps(need, ensure_ascii=False), **kbb_week_summary(rows, asked)}


def carfax_auto_pool(row: dict) -> bool:
    """Carfax сам: машина с настоящим KBB (вручную, пачкой, «KBB на неделю» — при любой цене), торги впереди,
    не «Отбой», не убрана с осмотра; Carfax по ней ещё нет. Отсканированная на площадке («📷») — сразу, без KBB и при любом
    пробеге, титуле и TMU: её выбрали сами."""
    if row.get("scanned"):
        return bool(row.get("vin") and not row.get("passed") and not row.get("rejected") and not row.get("carfax"))
    return bool(row.get("vin") and _real_kbb(row) and not row.get("passed") and not row.get("rejected") and not row.get("auto_skip")
                and not row.get("branded_hidden") and not row.get("inspect_off") and not row.get("carfax") and not row.get("tmu")
                and not export_only(row))


def load_carfax_login() -> dict:
    """{"need": сайт просит вход / подтверждение, "note": что именно, "at": когда} — переживает перезапуск программы."""
    try:
        data = json.loads(CARFAX_LOGIN_PATH.read_text(encoding="utf-8")) if CARFAX_LOGIN_PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    return {"need": bool(data.get("need")), "note": str(data.get("note") or ""), "at": float(data.get("at") or 0)}


def set_carfax_login(need: bool, note: str = "") -> None:
    """Carfax попросил вход (need=True) / вы вошли, отчёт пришёл (need=False). Записываем только перемену."""
    was = load_carfax_login()
    if was["need"] == need and (not need or was["note"] == note):
        return
    CARFAX_LOGIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    CARFAX_LOGIN_PATH.write_text(json.dumps({"need": need, "note": (note or CARFAX_LOGIN_NOTE) if need else "", "at": time.time()},
                                            ensure_ascii=False), encoding="utf-8")
    _SLOW_CACHE.pop("carfax_auto", None)


def load_carfax_auto() -> dict[str, dict]:
    """{VIN: {"n": попыток, "at": когда заказали}} за 14 дней."""
    try:
        data = json.loads(CARFAX_AUTO_PATH.read_text(encoding="utf-8")) if CARFAX_AUTO_PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    since = time.time() - 14 * 86400
    return {vin: a for vin, a in data.items() if isinstance(a, dict) and float(a.get("at") or 0) > since}


def carfax_auto_pause(asked: dict[str, dict], costs: dict, now: float | None = None) -> tuple[str, str]:
    """Почему сейчас не заказываем: (код, пояснение для окна); ('', '') — можно."""
    now = time.time() if now is None else now
    cfg = costs.get("carfax_auto") or {}
    if cfg.get("on") is False:
        return "off", "выключено (costs.json: carfax_auto.on)"
    if load_carfax_login()["need"]:       # сайт просит вход / код по телефону — ждём вас, новых вкладок не открываем
        return "login", "Carfax просит вход — войдите на Carfax Online, заказы продолжатся сами"
    recent = [CARFAX_STATUS.get(v, {}) for v in CARFAX_AUTO_RECENT[-3:]]
    if len(recent) == 3 and all(s.get("status") == "error" for s in recent) and now - max(float(s.get("at") or 0) for s in recent) < 3600:
        return "errors", "три отчёта подряд не открылись — пауза на час"
    per_day = int(cfg.get("per_day") or CARFAX_AUTO_PER_DAY)
    if sum(1 for a in asked.values() if now - float(a.get("at") or 0) < 86400) >= per_day:
        return "limit", f"за сутки заказано {per_day} — продолжу завтра"
    return "", ""


def carfax_next(rows: list[dict], costs: dict, now: float | None = None) -> dict:
    """Следующая машина для Carfax: по одной, сначала ещё не заказанные, Civic / Corolla / Accord / Camry / CT 200h,
    ближайшие торги. Заказ отмечается."""
    from .inspection import _day as sale_day

    now = time.time() if now is None else now
    asked = load_carfax_auto()
    why, note = carfax_auto_pause(asked, costs, now)
    busy = [v for v, s in CARFAX_STATUS.items() if s.get("status") in ("sent", "opened") and now - float(s.get("at") or 0) < 200]
    if not why and busy:
        why, note = "busy", "открывается отчёт"
    if not why and asked and now - max(float(a.get("at") or 0) for a in asked.values()) < CARFAX_AUTO_GAP:
        why, note = "busy", "пауза между отчётами"

    def tries(r: dict) -> int:
        return int(asked.get(r["vin"].upper(), {}).get("n") or 0)
    # «🧾 Мои покупки» — первыми: Carfax для клиента (PDF), даже когда торги прошли и KBB нет.
    try:
        purchases.sync(results.load_history())
        bought = purchases.load()["cars"]
        mine = [v for v in purchases.need_fetch() if tries({"vin": v}) < CARFAX_AUTO_TRIES
                and (not tries({"vin": v}) or now - float(asked[v].get("at") or 0) > CARFAX_AUTO_RETRY)]
    except Exception as exc:  # noqa: BLE001 — покупки не должны ломать очередь Carfax
        log_error("Мои покупки: Carfax", exc)
        bought, mine = {}, []
    if not why and mine:
        vin = mine[0]
        mark = asked.setdefault(vin, {"n": 0})
        mark["n"] = int(mark.get("n") or 0) + 1
        mark["at"] = now
        CARFAX_AUTO_PATH.parent.mkdir(parents=True, exist_ok=True)
        CARFAX_AUTO_PATH.write_text(json.dumps(asked, ensure_ascii=False), encoding="utf-8")
        CARFAX_AUTO_RECENT.append(vin)
        del CARFAX_AUTO_RECENT[:-10]
        return {"vin": vin, "why": "", "car": f"{bought.get(vin, {}).get('car', '')} — моя покупка (PDF для клиента)".strip(" —"),
                "left": len(mine) - 1, "purchase": True}
    todo = [r for r in rows if carfax_auto_pool(r) and tries(r) < CARFAX_AUTO_TRIES
            and (not tries(r) or now - float(asked[r["vin"].upper()].get("at") or 0) > CARFAX_AUTO_RETRY)]
    todo.sort(key=lambda r: (0 if r.get("scanned") else 1, tries(r), 0 if r.get("all_in") else 1, sale_day(r.get("sale_date", "")) or "99",
                             -expected_gain(r)))           # отсканированные на площадке — первыми
    if not why and not todo:
        try:
            followup.refresh(results.load_history(), costs, now)
            again = followup.next_vin(costs, now)      # повторный Carfax (машины конкурентов) — без правила 170 000: там важна любая
        except Exception as exc:  # noqa: BLE001 — повторный Carfax не должен ломать очередь
            log_error("Повторный Carfax", exc)
            again = None
        if again:
            CARFAX_AUTO_RECENT.append(again["vin"])
            del CARFAX_AUTO_RECENT[:-10]
            return {"vin": again["vin"], "why": "", "followup": True, "left": 0,
                    "car": f"{again['car']} — повторно, что стало после CarMax ({again['buyer']})"}
    if why or not todo:
        return {"vin": "", "why": why or "done", "note": note, "left": len(todo)}
    r = todo[0]
    vin = r["vin"].upper()
    mark = asked.setdefault(vin, {"n": 0})
    mark["n"] = int(mark.get("n") or 0) + 1
    mark["at"] = now
    CARFAX_AUTO_PATH.parent.mkdir(parents=True, exist_ok=True)
    CARFAX_AUTO_PATH.write_text(json.dumps(asked, ensure_ascii=False), encoding="utf-8")
    CARFAX_AUTO_RECENT.append(vin)
    del CARFAX_AUTO_RECENT[:-10]
    return {"vin": vin, "why": "", "car": " ".join(str(r.get(k, "")) for k in ("year", "make", "model")).strip(), "left": len(todo) - 1}


def carfax_auto_summary(rows: list[dict], costs: dict) -> dict:
    """Для окна: машин с KBB (торги впереди), у скольких Carfax есть, сколько в очереди, где не вышло; пауза — почему."""
    asked = load_carfax_auto()
    base = [r for r in rows if r.get("vin") and _real_kbb(r) and not r.get("passed") and not r.get("rejected")
            and not r.get("branded_hidden") and not r.get("inspect_off") and not r.get("auto_skip")]
    todo = [r for r in base if not r.get("carfax")]
    failed = [r for r in todo if int(asked.get(r["vin"].upper(), {}).get("n") or 0) >= CARFAX_AUTO_TRIES]
    why, note = carfax_auto_pause(asked, costs)
    return {"kbb": len(base), "have": len(base) - len(todo), "left": len(todo) - len(failed), "failed": len(failed),
            "failed_cars": [f"{r.get('year', '')} {r.get('make', '')} {r.get('model', '')} {r.get('vin', '')}".strip() for r in failed[:20]],
            "why": why, "note": note}


_SLOW_BUSY: set = set()


def cached(name: str, ttl: float, make):
    """Значение не старше ttl секунд: «KBB на неделю» и «уровень победителей» не пересчитываются при каждом обновлении окна
    (пока идёт KBB-автопилот, окно обновляется каждые несколько секунд). Устарело — окно сразу получает прежнее значение,
    новое считается в фоне: раньше нажатие кнопки (например «💰 Мои ставки») иногда ждало пересчёта сводок 3–5 с."""
    hit = _SLOW_CACHE.get(name)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    if hit:
        if name not in _SLOW_BUSY:
            _SLOW_BUSY.add(name)

            def work() -> None:
                try:
                    _SLOW_CACHE[name] = (time.time(), make())
                except Exception:  # файл пишется / занят — посчитается в следующий раз
                    pass
                finally:
                    _SLOW_BUSY.discard(name)
            threading.Thread(target=work, daemon=True).start()
        return hit[1]
    value = make()
    _SLOW_CACHE[name] = (time.time(), value)
    return value


def buyable(row: dict) -> bool:
    """«Реально купить»: наш потолок не ниже средней цены, за которую такая машина уходит на аукционе."""
    try:
        cap = float(row.get("calc_max_bid_if_defect_usd") or row.get("calc_max_bid_usd") or 0)
        market = float(row.get("market_estimate_usd") or 0)
    except ValueError:
        return False
    if str(row.get("calc_verdict", "")).startswith(("ПРОПУСТИТЬ", "НЕВЫГОДНО")):
        return False
    return cap > 0 and market > 0 and cap >= market


HIGH_MILES = (140_000, 180_000)     # пробег, который на CarMax дешевле всего относительно KBB (≈0,74 за октябрь)


def ceiling_bid(row: dict) -> int | None:
    """MP = потолок программы, округлённый вниз до шага ставки; у «Major … Defect» — потолок «с дефектом»."""
    try:
        cap = float(row.get("calc_max_bid_if_defect_usd") or row.get("calc_max_bid_usd") or 0)
    except ValueError:
        return None
    if cap <= 0:
        return None
    step = bid_step(cap)
    return int(cap // step * step)


def save_bids(bids_in: dict[str, float]) -> int:
    """Несколько ставок сразу (кнопка «MP = потолок»)."""
    bids = load_bids()
    today = time.strftime("%Y-%m-%d")
    for vin, usd in bids_in.items():
        bids[vin] = {"usd": round(usd), "date": today}
    BIDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    BIDS_PATH.write_text(json.dumps(bids, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(bids_in)


def load_kbb() -> dict[str, dict]:
    try:
        return json.loads(KBB_PATH.read_text(encoding="utf-8")) if KBB_PATH.exists() else {}
    except (OSError, ValueError):
        return {}


def save_kbb(vin: str, usd: float | None, miles: str = "", source: str = "вручную", note: str = "", url: str = "") -> None:
    """Запоминает KBB по VIN; пустое значение — стереть."""
    values = load_kbb()
    if usd:
        values[vin] = {"usd": round(usd), "miles": miles, "date": time.strftime("%Y-%m-%d"), "source": source, "note": note, "url": url}
    else:
        values.pop(vin, None)
    KBB_PATH.parent.mkdir(parents=True, exist_ok=True)
    KBB_PATH.write_text(json.dumps(values, ensure_ascii=False, indent=1), encoding="utf-8")


def place_of_row(row: dict) -> str:
    """Площадка лота одним названием: «CarMax Murrieta», «CarMax Oceanside», «Manheim California» …"""
    auction = str(row.get("auction", "")).strip()
    place = str(row.get("location", "")).strip()
    if " - " in place:                         # Manheim: «CA - Manheim California»
        place = place.split(" - ", 1)[1]
    place = place.split(",")[0].strip()        # CarMax: «Chino, CA»
    if auction and place.lower().startswith(auction.lower()):
        return place
    if auction == "ACV":                       # ACV — машины у дилеров по всему региону, площадки нет
        return "ACV"
    if auction == "Manheim" and place:         # машина стоит у продавца (Santa Ana, Anaheim …), не на площадке Manheim
        return "Manheim — у продавца (не на площадке)"
    return f"{auction} {place}".strip() or "—"


def picked(row: dict) -> bool:
    """Отобранная вами машина: есть настоящий KBB (вы его смотрели) или ваша ставка."""
    return bool((row.get("kbb_private_party_usd") and not row.get("kbb_from_window_field")) or row.get("my_bid_from_window"))


def export_only(row: dict) -> bool:
    """Машина только из CSV-выгрузки Manheim (не с сохранённой страницы), и вы её не отбирали (ставка, заметка, «Беру»,
    скан). 30.11: три выгрузки Manheim — 10 тыс. машин — заняли весь список (36 из первых 40), машины CarMax ушли вниз,
    и KBB-автопилот брал KBB для Manheim. Такие машины — по кнопке площадки Manheim или галочке «Manheim из выгрузок»;
    для аналитики (перепродажи, MMR, рынок) выгрузки используются всегда."""
    return bool(row.get("from_export")) and not (row.get("my_proxy_usd") or row.get("favorite") or row.get("scanned")
                                                 or row.get("phone_take") or row.get("window_note"))


def by_place(rows: list[dict], q: dict) -> tuple[list[dict], list[list]]:
    """Отбор по площадке (q["place"]) и «только отобранные» (q["picked"]); плюс список площадок со счётчиками.
    Без выбранной площадки машины только из выгрузок Manheim (CSV) не показываются — галочка q["mhcsv"] их возвращает."""
    if q.get("picked") == "1":
        rows = [r for r in rows if picked(r)]
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["place"]] = counts.get(r["place"], 0) + 1
    places = sorted(([name, n] for name, n in counts.items()), key=lambda x: (-x[1], x[0]))
    chosen = place_choice(q)
    if chosen:                                   # одна или несколько площадок («CarMax Chino|CarMax Oxnard»)
        rows = [r for r in rows if r["place"] in chosen]
    elif q.get("mhcsv") != "1":
        rows = [r for r in rows if not export_only(r)]
    return rows, places


def export_places(rows: list[dict]) -> set[str]:
    """Площадки, где все машины — только из выгрузок Manheim: в «📍 До 100 миль» их не берём (иначе снова весь Manheim)."""
    seen: dict[str, bool] = {}
    for r in rows:
        seen[r["place"]] = seen.get(r["place"], True) and export_only(r)
    return {p for p, only in seen.items() if only}


def near_places(places: list[list], costs: dict) -> dict:
    """«📍 До 100 миль от 92620»: площадки из списка, которые ближе radius_miles (costs.json: near_places), с милями."""
    cfg = costs.get("near_places") or {}
    radius = float(cfg.get("radius_miles") or 100)
    known = {str(k).lower(): float(v) for k, v in (cfg.get("places") or {}).items() if str(v).replace(".", "", 1).isdigit()}
    out = []
    for name, n in places:
        low = str(name).lower()
        miles = known.get(low)
        if miles is None:
            miles = next((m for k, m in known.items() if k in low and "у продавца" not in low), None)
        if miles is not None and miles <= radius:
            out.append([name, n, int(miles)])
    out.sort(key=lambda x: x[2])
    return {"zip": str(cfg.get("zip") or ""), "radius": int(radius), "places": out}


def place_choice(q: dict) -> set[str]:
    return {p for p in str(q.get("place", "")).split("|") if p}


def verdict_rank(verdict: str) -> float:
    """Место вердикта в сортировке. «РИСК: рама …; МОЖНО до …» — по тому, что после риска: машину с выгодой — наверх."""
    if verdict.startswith("РИСК") and "; " in verdict:
        verdict = verdict.split("; ", 1)[1]
    if verdict.startswith("ПРОПУСТИТЬ"):
        # Среди «ПРОПУСТИТЬ»: структурные повреждения — выше (старые машины с ними берут), без титула на руках — ниже,
        # брендированный титул (salvage / rebuilt / lemon) — в самом низу.
        reasons = verdict.split(";")[0].lower()
        if "брендированный титул" in reasons:
            return 4.4
        if re.search(r"нет титула|title absent|reg 227", reasons):
            return 4.2
        return 4.0
    return RANK.get(verdict.split(" ")[0].rstrip(":"), 5)


def list_tier(row: dict[str, str]) -> int:
    """Часть списка в окне: 0 — можно брать (МОЖНО, ОСМОТР, «РИСК: …; МОЖНО», НУЖЕН KBB — с прикидкой KBB тоже; без
    REG 227 — тоже здесь, с лишними днями в расчёте); 1 — программа брать не советует (невыгодно, дороже потолка, нет оценки,
    ПРОПУСТИТЬ); 2 — в самом низу: без титула на руках (Title absent), брендированный титул (salvage / rebuilt / lemon,
    Title branded) и TMU — вам интересны меньше всего (05.12); 3 — уже проданы."""
    verdict = row.get("calc_verdict", "")
    rank = verdict_rank(verdict)
    if rank >= 4.5:
        return 3
    return 2 if title_last(row) else 0 if rank <= 0.5 else 1


def title_last(row: dict[str, str]) -> bool:
    """Без титула, брендированный титул, TMU — в самом конце списка при любой сортировке окна."""
    return bool(row.get("title_trouble") or row.get("tmu") or "брендированный титул" in row.get("calc_verdict", "").split("; ")[0])


PROFIT_STEP = 250              # при прибыли в пределах одного шага выше — машина с лучшим Carfax


def carfax_rank(row: dict) -> int:
    """Оценка Carfax для порядка списка; без отчёта — «средняя» (carfax.NEUTRAL)."""
    try:
        return int(row.get("carfax_score") or "")
    except ValueError:
        return carfax.NEUTRAL


def list_order(row: dict[str, str]) -> tuple:
    """Порядок «по выгоде»: внутри части — по колонке «Прибыль по средней» (сверху — самая большая), одним списком,
    без деления на «с настоящим KBB» и «с прикидкой». При прибыли в одном шаге ($250) выше — машина с лучшим Carfax
    (A — чистая история): её проще продать, и при той же прибыли она лучше."""
    try:
        profit = float(row.get("calc_profit_market_usd") or "")
    except ValueError:
        profit = None
    return (GROUPS.index(row.get("group") or "other"), list_tier(row), profit is None, -((profit or 0.0) // PROFIT_STEP),
            -carfax_rank(row), -(profit or 0.0), -expected_gain(row))


def expected_gain(row: dict[str, str]) -> float:
    """Порядок в окне: сначала прибыль при покупке по рынку (сколько реально заработаете), иначе прибыль при потолке × шанс."""
    if row.get("calc_profit_market_usd"):
        return float(row["calc_profit_market_usd"]) * (0.5 if "грубо по MMR" in row.get("calc_verdict", "") else 1.0)
    profit = float(row.get("calc_profit_usd") or 0)
    chance = float(row["calc_win_chance_pct"]) / 100 if row.get("calc_win_chance_pct") else 0.3
    if "грубо по MMR" in row.get("calc_verdict", ""):
        chance *= 0.5                        # цена продажи — прикидка, доверия меньше
    return profit * chance


# ---------------------------------------------------------------- ссылки поиска

def search_links(query: str, year_from: int | None, year_to: int | None) -> list[dict[str, str]]:
    templates = json.loads(SEARCH_URLS_PATH.read_text(encoding="utf-8")) if SEARCH_URLS_PATH.exists() else {}
    own = json.loads(LINKS_PATH.read_text(encoding="utf-8")) if LINKS_PATH.exists() else {}
    words = query.split()
    make = words[0].title() if words else ""
    model = " ".join(words[1:]).title() if len(words) > 1 else ""
    values = {
        "make": quote(make), "model": quote(model), "query": quote(query), "query_plus": "+".join(quote(w) for w in words),
        "year_from": str(year_from or ""), "year_to": str(year_to or ""),
    }
    links = []
    for auction, spec in templates.items():
        if auction.startswith("_"):
            continue
        saved = own.get(query.lower().strip(), {}).get(auction)
        if saved:
            links.append({"auction": auction, "url": saved, "kind": "ваш сохранённый поиск"})
        elif spec.get("template") and make:
            url = spec["template"]
            for key, value in values.items():
                url = url.replace("{" + key + "}", value)
            url = url.replace("&year=-", "")          # годы не заданы
            links.append({"auction": auction, "url": url, "kind": "поиск по шаблону"})
        else:
            links.append({"auction": auction, "url": spec.get("home", ""), "kind": spec.get("home_title") or "страница поиска — впишите модель или сохраните свой поиск"})
    return links


def save_link(query: str, auction: str, url: str) -> None:
    own = json.loads(LINKS_PATH.read_text(encoding="utf-8")) if LINKS_PATH.exists() else {}
    own.setdefault(query.lower().strip(), {})[auction] = url
    LINKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    LINKS_PATH.write_text(json.dumps(own, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- веб-сервер

COLUMNS = ("auction", "location", "lot_number", "year", "make", "model", "trim", "exterior_color", "odometer_miles", "current_bid_usd",
           "kbb_private_party_usd", "kbb_estimate_usd", "kbb_estimate_source", "market_estimate_usd", "calc_max_bid_usd", "calc_profit_usd", "calc_win_chance_pct", "calc_verdict",
           "sale_estimate_usd", "calc_profit_market_usd", "calc_profit_items", "auction_result", "auction_result_price", "condition_grade", "cr_url", "photo_main_url",
           "sale_date", "lot_url", "vin", "my_proxy_usd", "lot_status", "no_photos", "inspect", "calc_max_bid_if_defect_usd", "calc_bid_goal_usd", "calc_goal_pct", "defects", "source_file", "calc_breakdown", "needs_review",
           "auction_notes", "site_notes", "odometer_brand", "auction_light", "favorite", "favorite_known", "favorite_removed", "rejected", "window_note", "carfax", "carfax_url", "carfax_flags", "carfax_pdf", "carfax_check", "carfax_saved", "carfax_copy", "carfax_score", "carfax_grade", "carfax_score_why", "carfax_service", "carfax_service_warn", "carfax_checks", "carfax_checks_bad", "fb_median_usd", "fb_n", "fb_note", "cg_median_usd", "cg_imv_usd", "cg_n", "cg_days", "cg_note", "cg_links", "fb_links", "liq", "liq_note", "mmr_manual", "mmr_adjusted_usd", "mmr_est_usd", "mmr_est_n", "mmr_est_note", "flip_mmr_usd", "flip_ceiling_usd", "flip_profit_usd", "flip_note", "inspect_manual", "phone_rating", "phone_take",
           "returned", "returned_price", "returned_times", "high_miles_value", "kbb_prelim_usd", "kbb_prelim_pct", "market_share", "my_bid_share", "share_base", "my_bid_win_pct",
           "photo_wait", "photo_arrived", "owners", "owners_note", "auto_skip", "accidents", "accidents_note", "voice_notes", "today_done", "all_in", "phone_smog", "phone_camera")


def make_handler(folders: list[Path], costs_path: Path, cache: PageCache):
    def inspection_source(q: dict) -> list[dict]:
        """Машины для списка на осмотр и для телефона — с фильтрами окна (машина, годы, пробег, потолок, площадки)."""
        def num(key: str) -> int | None:
            value = str(q.get(key, "")).replace(",", "").strip()
            return int(float(value)) if value.replace(".", "", 1).isdigit() else None
        rows = search_rows(find_pages(folders, float(q.get("hours") or 24)), cache, load_costs(costs_path), q.get("q", ""), num("y1"), num("y2"),
                           num("miles"), None, max_bid=num("maxbid"))
        rows = kbb_range([r for r in rows if not r.get("passed")], money_arg(q.get("kbb1")), money_arg(q.get("kbb2")))
        rows, _ = by_place(rows, q)
        # Машины с вашей ставкой — всегда, даже если фильтры окна (годы, пробег, площадка …) их не берут.
        have = {r.get("vin") for r in rows}
        rows += [r for r in search_rows(find_pages(folders, float(q.get("hours") or 24)), cache, load_costs(costs_path), "")
                 if r.get("my_proxy_usd") and not r.get("passed") and r.get("vin") not in have]
        return rows

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:  # тихо
            pass

        def _send(self, body: bytes, kind: str = "application/json; charset=utf-8", status: int = 200, headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            try:
                self._get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:  # noqa: BLE001 — ошибка запроса: в журнал и ответ окну, программа работает дальше
                log_error("GET " + self.path[:80], exc)
                try:
                    self._send(json.dumps({"error": f"{type(exc).__name__}: {exc}"[:400]}, ensure_ascii=False).encode("utf-8"), status=500)
                except OSError:
                    pass

        def _get(self) -> None:
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            num = lambda key: int(q[key]) if q.get(key, "").isdigit() else None
            if url.path == "/":
                self._send(PAGE.replace("__EXT_V__", EXTENSION_VERSION).replace("__PROG_V__", PROGRAM_VERSION).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/api/rows":
                # Поиск по VIN (целиком или хвост от 6 символов): машина видна, какие бы фильтры ни стояли —
                # любая площадка и вкладка, прошедшие торги, убранные из избранного, страницы за неделю.
                vin_q = re.sub(r"[^A-Z0-9]", "", q.get("vin", "").upper()) or looks_like_vin(q.get("q", ""))   # одно поле «Машина или VIN»
                if len(vin_q) >= 6:
                    q = {"hours": "168", "passed": "1", "removed_any": "1", "mhcsv": "1"}       # по VIN — и машины из выгрузок Manheim
                    pages = find_pages(folders, 168)
                    rows = vin_rows(vin_q, folders, cache, load_costs(costs_path))
                else:
                    vin_q = ""
                    pages = find_pages(folders, float(q.get("hours") or 24))
                    rows = search_rows(pages, cache, load_costs(costs_path), q.get("q", ""), num("y1"), num("y2"), num("miles"), None,
                                       only_no_photos=q.get("nophoto") == "1", max_bid=num("maxbid"), archive=q.get("passed") == "1")
                # Фильтр «Major-дефекты»: только CarMax, по замечаниям аукциона (двигатель / коробка / оба / любой из двух / без них).
                defect = q.get("defect", "")
                if defect in ("engine", "trans", "both", "any", "none"):
                    def has(r: dict, what: str) -> bool:
                        return bool(re.search(rf"major\s+{what}\w*\s+defect", f"{r.get('auction_notes', '')} {r.get('defects', '')}", re.I))
                    want = {"engine": lambda r: has(r, "engine"), "trans": lambda r: has(r, "transmission"),
                            "both": lambda r: has(r, "engine") and has(r, "transmission"),
                            "any": lambda r: has(r, "engine") or has(r, "transmission"),
                            "none": lambda r: not (has(r, "engine") or has(r, "transmission"))}[defect]
                    rows = [r for r in rows if r.get("auction") == "CarMax" and want(r)]
                # Кнопки моделей: Civic, Corolla, Camry, Accord (можно несколько сразу — одним списком).
                chosen = [m for m in q.get("models", "").split(",") if m in MODEL_BUTTONS]
                if chosen:
                    rows = [r for r in rows if any(str(r.get("make", "")).lower() == MODEL_BUTTONS[m][0]
                                                   and re.search(MODEL_BUTTONS[m][1], f"{r.get('model', '')} {r.get('trim', '')}", re.I) for m in chosen)]
                if q.get("hybrid") == "1":         # «🔋 Гибриды»: только гибриды и plug-in (вместе с кнопками моделей — Camry Hybrid и т.п.)
                    rows = [r for r in rows if is_hybrid(r)]
                # «KBB от / до»: настоящий KBB, а нет его — прикидка (≈), как в колонке KBB
                rows = kbb_range(rows, money_arg(q.get("kbb1")), money_arg(q.get("kbb2")))
                nophoto_total = sum(1 for r in rows if r.get("no_photos") == "да" and not r.get("passed"))
                # «🛡 Carfax без ДТП»: только машины, у которых отчёт Carfax есть и в нём нет ДТП / повреждений, рамы, титула
                shown = [r for r in rows if not r.get("passed") or q.get("passed") == "1"]
                cfclean_total = sum(1 for r in shown if r.get("carfax_clean") == "1")
                cfx_total = sum(1 for r in shown if r.get("carfax_accidents") or r.get("carfax_score"))
                if q.get("cfclean") == "1":
                    rows = [r for r in rows if r.get("carfax_clean") == "1"]
                # «📄 Только с титулом»: убрать машины без титула на руках (Title absent / delay / No title в замечаниях аукциона)
                def no_title(r: dict) -> bool:
                    return title_absent(f"{r.get('auction_notes', '')} | {r.get('defects', '')} | {r.get('site_notes', '')}")
                notitle_total = sum(1 for r in shown if no_title(r))
                if q.get("titled") == "1":
                    rows = [r for r in rows if not no_title(r)]
                bids_total = sum(1 for r in rows if r.get("my_proxy_usd") and not r.get("passed"))
                if q.get("bids") == "1":         # «💰 Мои ставки»: машины с вашей ставкой, сверху — самая прибыльная при ней
                    def at_bid(r: dict) -> float:
                        try:
                            return float(r.get("profit_at_my_bid_usd") or r.get("calc_profit_market_usd") or "-1e9")
                        except ValueError:
                            return -1e9
                    rows = sorted((r for r in rows if r.get("my_proxy_usd")), key=at_bid, reverse=True)
                # «📱 Не беру»: на осмотре в приложении нажали «Не беру». Отдельный список — проверить, что ставок на них нет:
                # сверху — где ваша ставка ещё стоит. В нём и «Отбой», и убранные из избранного — чтобы ничего не спряталось.
                not_take = [r for r in rows if r.get("phone_take") == "Не беру" and not r.get("passed")]
                nottake_total = len(not_take)
                nottake_bids = [{"vin": r.get("vin", ""), "car": " ".join(str(r.get(k, "")) for k in ("year", "make", "model")).strip(),
                                 "lot": r.get("lot_number", ""), "place": place_of_row(r), "bid": r.get("my_proxy_usd", ""), "url": r.get("lot_url", "")}
                                for r in not_take if r.get("my_proxy_usd")]
                # 07.12: ставка на машину без титула (Title absent) или с брендированным титулом — красный баннер над списком,
                # по всему списку, какие бы фильтры ни стояли.
                notitle_bids = [{"vin": r.get("vin", ""), "car": " ".join(str(r.get(k, "")) for k in ("year", "make", "model")).strip(),
                                 "lot": r.get("lot_number", ""), "place": place_of_row(r), "bid": r.get("my_proxy_usd", ""),
                                 "url": r.get("lot_url", ""), "why": r.get("title_trouble", "")}
                                for r in (rows if vin_q else search_rows(pages, cache, load_costs(costs_path), ""))
                                if r.get("my_proxy_usd") and r.get("title_trouble") and not r.get("passed")]
                # «📱 Беру»: на осмотре нажали «Беру». Сверху — где ставки ещё нет: не забыть поставить до торгов.
                from .inspection import _day as sale_day
                take = [r for r in rows if r.get("phone_take") == "Беру" and not r.get("passed")]
                take_total = len(take)
                take_nobid = sorted(({"vin": r.get("vin", ""), "car": " ".join(str(r.get(k, "")) for k in ("year", "make", "model")).strip(),
                                      "lot": r.get("lot_number", ""), "place": place_of_row(r), "url": r.get("lot_url", ""), "sale": r.get("sale_date", ""),
                                      "ceiling": r.get("calc_max_bid_if_defect_usd") or r.get("calc_max_bid_usd") or ""}
                                     for r in take if not r.get("my_proxy_usd")), key=lambda x: (sale_day(x["sale"]) or "99", x["place"], x["lot"]))
                only_not_take = q.get("nottake") == "1"
                if only_not_take:
                    rows = sorted((r for r in rows if r.get("phone_take") == "Не беру"), key=lambda r: (not r.get("my_proxy_usd"), bool(r.get("passed"))))
                only_take = q.get("take") == "1"
                if only_take:
                    rows = sorted((r for r in rows if r.get("phone_take") == "Беру"), key=lambda r: (bool(r.get("my_proxy_usd")), bool(r.get("passed"))))
                only_not_take = only_not_take or only_take        # и в «Беру» — машины из «Отбоя» и убранные из избранного
                arrived_total = sum(1 for r in rows if r.get("photo_arrived") and not r.get("passed"))
                if q.get("arrived") == "1":      # «📷 Фото появились»: ждали фото — появились, пересмотреть
                    rows = [r for r in rows if r.get("photo_arrived")]
                # Сняли звёздочку на CarMax — машина не в общем списке, а в отдельном «☆ Убранные из избранного».
                # «🚫 Отбой»: посмотрели лот — не покупать. В общем списке их нет, отдельная кнопка показывает только их.
                rejected_total = sum(1 for r in rows if r.get("rejected") and not r.get("passed"))
                if not vin_q and not only_not_take:
                    rows = [r for r in rows if bool(r.get("rejected")) == (q.get("rejected") == "1")]
                if q.get("rejected") == "1":     # последний отбой — сверху: вернуть случайно отбитую — без пролистывания
                    rows.sort(key=lambda r: -float(r.get("rejected_at") or 0))
                removed_total = sum(1 for r in rows if r.get("favorite_removed") and (q.get("passed") == "1" or not r.get("passed")))
                if q.get("removed_any") != "1" and not only_not_take:
                    rows = [r for r in rows if bool(r.get("favorite_removed")) == (q.get("removed") == "1")]
                buyable_total = sum(1 for r in rows if buyable(r) and not r.get("passed"))
                if q.get("buyable") == "1":      # «✅ Реально купить»: потолок ≥ средней цены покупки
                    rows = [r for r in rows if buyable(r)]
                returned_total = sum(1 for r in rows if r.get("returned") and (q.get("passed") == "1" or not r.get("passed")))
                if q.get("returned") == "1":     # «↩ Вернулись после продажи»: уже продавались и снова на торгах
                    rows = [r for r in rows if r.get("returned")]
                # День торгов: кнопки — только торги сегодня и впереди («Аукцион понедельника», «Аукцион вторника»).
                # Прошедшие дни кнопками не показываются: их машины — галочкой «показать прошедшие». Сегодняшние
                # торги — до конца дня, вместе с уже прошедшими лотами (разбор вечером).
                from .inspection import _day
                day_counts: dict[str, int] = {}
                today_key = dt.date.today().strftime("%m-%d")
                for r in rows:
                    key = _day(r.get("sale_date", ""))
                    if key and (not r.get("passed") or key == today_key) and key >= today_key:
                        day_counts[key] = day_counts.get(key, 0) + 1
                if q.get("day") in day_counts:
                    rows = [r for r in rows if _day(r.get("sale_date", "")) == q["day"]]
                passed_total = sum(1 for r in rows if r.get("passed"))
                if q.get("passed") != "1" and q.get("day") not in day_counts:       # прошедшие торги — скрыты (галочка «показать прошедшие»)
                    rows = [r for r in rows if not r.get("passed")]
                if manheim_on():                 # Manheim включён в общий список — и машины из его выгрузок тоже
                    q = {**q, "mhcsv": "1"}
                before_place = rows
                mhcsv_total = sum(1 for r in before_place if export_only(r))
                rows, places = by_place(rows, q)
                all_count = sum(1 for r in before_place if (q.get("mhcsv") == "1" or not export_only(r)) and (q.get("picked") != "1" or picked(r)))
                exp_places = export_places(before_place) if q.get("mhcsv") != "1" else set()
                total = len(rows)
                all_rows = rows
                hidden_total = 0          # список пуст, а машины на торгах есть — значит, всё спрятали фильтры окна
                if not total and not vin_q:
                    hidden_total = sum(1 for r in search_rows(pages, cache, load_costs(costs_path), "")
                                       if not r.get("passed") and not r.get("rejected") and not r.get("favorite_removed"))
                # Сортировка из окна: по средней цене покупки на аукционе (↑ / ↓); машины без неё — в конце.
                # …или по прибыли при покупке по средней цене (сверху — самая большая), одним списком, без деления по вердиктам.
                sorts = {"market": ("market_estimate_usd", 1), "market_desc": ("market_estimate_usd", -1),
                         "profit": ("calc_profit_market_usd", -1), "profit_asc": ("calc_profit_market_usd", 1)}
                if q.get("sort") == "lane":      # по линии и номеру: A/1, A/2 … B/1 … — как идут машины на торгах
                    def lane_key(r: dict) -> tuple:
                        found = re.match(r"^\s*([A-Z]{1,2})\s*/\s*(\d+)", str(r.get("lot_number", "")))
                        return (r.get("place", ""), found.group(1) if found else "~", int(found.group(2)) if found else 10**6)
                    rows = sorted(rows, key=lane_key)
                elif q.get("sort") in ("kbb", "kbb_desc") and q.get("bids") != "1":   # по KBB (настоящий или прикидка); без KBB — внизу
                    sign = 1 if q["sort"] == "kbb" else -1
                    rows = sorted(rows, key=lambda r: (kbb_value(r) is None, sign * (kbb_value(r) or 0)))
                elif q.get("sort") == "carfax" and q.get("bids") != "1":   # «⭐ Carfax»: сверху — лучшая история, без отчёта — ниже
                    def cfx_key(r: dict) -> tuple:
                        try:
                            profit = float(r.get("calc_profit_market_usd") or "")
                        except ValueError:
                            profit = -1e9
                        return (not r.get("carfax_score"), -carfax_rank(r), -profit)
                    rows = sorted(rows, key=cfx_key)
                elif q.get("sort") in sorts and q.get("bids") != "1":   # «Мои ставки» — всегда по прибыли при ставке
                    field, sign = sorts[q["sort"]]

                    def value(r: dict, field: str = field) -> float | None:
                        try:
                            return float(r.get(field) or "")
                        except ValueError:
                            return None
                    rows = sorted(rows, key=lambda r: (value(r) is None, sign * (value(r) or 0)))
                # Без титула, брендированный титул, TMU — интересны меньше всего: в самом конце при любой сортировке (05.12).
                # Не трогаем: «💰 Мои ставки» (ваши ставки — по прибыли) и «лот: A1, A2 …» (как идут машины на торгах).
                if not vin_q and q.get("bids") != "1" and q.get("sort") != "lane":
                    rows = [r for r in rows if not title_last(r)] + [r for r in rows if title_last(r)]
                # По SHOW_ROWS из каждой части: одна не вытесняет другие.
                rows = [r for g in GROUPS for r in [x for x in rows if x.get("group") == g][:SHOW_ROWS]]
                kbb_cfg = load_costs(costs_path).get("kbb_page") or {}
                files = []
                for p in pages:
                    item = {"name": p.name, "time": time.strftime("%d.%m %H:%M", time.localtime(saved_time(p))), "cars": len(cache.rows(p))}
                    version = bookmarklet_version(p)
                    if version is not None and version < BOOKMARKLET_VERSION and not p.name.startswith("KBB_"):
                        item["old"] = "старая закладка — машин может быть не все: переустановите её (кнопка «🔖 Закладка») и сохраните снова"
                    record = cache.kbb(p)
                    if record and record.get("with_rows"):
                        item["note"] = f"+ {len(record['results'])} проданных из вашего watch list ACV — в базу итогов"
                    elif record and "results" in record:
                        recs = record["results"]
                        sold = sum(1 for r in recs if r["outcome"] == "Sold")
                        where = ", ".join(sorted({f"{r['auction']} {r['date']}" for r in recs}))
                        item["kbb"] = f"Итоги торгов {where}: {len(recs)} машин, продано {sold} — сохранены в историю"
                    elif record and "report" in record:
                        item["kbb"] = record["report"].replace("\n", " · ")
                        if "НЕТ " in record["report"]:
                            item["kbb"] = "⚠ " + item["kbb"]
                    elif record:
                        pp = record["private_party"].get(kbb_cfg.get("condition", "good"))
                        warn = ("" if record["miles"] else " — ⚠ пробег не указан на KBB, не подставлено: введите пробег на kbb.com и сохраните снова")
                        if not pp:
                            warn += " — ⚠ нет Private Party (Good) — на KBB нажмите «Sell it yourself», состояние Good, и сохраните снова"
                        item["kbb"] = (f"KBB {record['year']} {record['make']} {record['model']} {kbb_page.describe(record)}: "
                                       + (f"PP Good ${pp:,}" if pp else "") + warn)
                    files.append(item)
                costs_now = load_costs(costs_path)
                payload = {"rows": [window_row(r, costs_now) for r in rows], "files": files, "total": total, "places": places,
                           "near": near_places([pl for pl in places if pl[0] not in exp_places], costs_now), "all_count": all_count, "mhcsv_total": mhcsv_total, "manheim_on": manheim_on(),
                           "passed_total": passed_total, "returned_total": returned_total, "buyable_total": buyable_total, "rejected_total": rejected_total, "removed_total": removed_total, "vin_search": vin_q,
                           "days": sorted(day_counts.items()), "day": q.get("day", ""), "arrived_total": arrived_total, "bids_total": bids_total, "nottake_total": nottake_total, "nottake_bids": nottake_bids, "take_total": take_total, "take_nobid": take_nobid, "nophoto_total": nophoto_total, "notitle_bids": notitle_bids, "cfclean_total": cfclean_total, "notitle_total": notitle_total, "cfx_total": cfx_total, "kbb_learning": kbb_learning.summary(kbb_learning.load()["learned"]), "place": q.get("place", ""), "popular_total": sum(1 for r in all_rows if r.get("popular")),
                           "group_total": {g: sum(1 for r in all_rows if r.get("group") == g) for g in GROUPS},
                           "folders": [str(f) for f in folders], "hidden_total": hidden_total, "version": PROGRAM_VERSION, "carfax_status": CARFAX_STATUS, "carfax_login": load_carfax_login(),
                           "errors": [m for t, m in _RECENT_ERRORS if time.time() - t < 1800][-3:], "photos_status": PHOTOS_STATUS,
                           "kbb_week": {**cached("kbb_week", 120, lambda: kbb_week_summary(search_rows(find_pages(folders, 168), cache, costs_now, ""))), "status": KBB_WEEK_STATUS},
                           "fb_market": cached("fb_market", 60, lambda: {k: v for k, v in fb_market.task(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now).items() if k in ("due", "total", "last_answer", "listings")}),
                           "cargurus": cached("cargurus", 60, lambda: {k: v for k, v in cargurus.task(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now).items() if k in ("due", "total", "last_answer", "listings")}),
                           "agents": agent_auto.summary(),
                           "flip": {"obs": len(flip.load_obs()["cars"]), "files": len(flip.load_obs()["files"])},   # MMR-прикидка: сколько машин Manheim в базе
                           # «🔎 Повторный Carfax»: машины дилеров из списка — что стало после CarMax (followup.py)
                           "followup": cached("followup", 60, lambda: _safe("Повторный Carfax", followup.refresh, results.load_history(), costs_now)),
                           # «🔁 Перепродажи»: машины, купленные на CarMax, в выгрузках поиска Manheim (resale.py)
                           "resale": cached("resale:" + resale.stamp(folders), 600, lambda: _safe("Перепродажи", resale.refresh, folders, results.load_history())),          # «🤖 Muse сам» / Claude в Chrome: идёт ли задание, последний итог
                           "carfax_auto": cached("carfax_auto", 60, lambda: carfax_auto_summary(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now)),
                           "win_level": cached("win_level", 300, lambda: review.win_level(review.load(), results.load_history())),
                           "day_review": cached("day_review_latest", 120, lambda: day_review.latest(folders)),
                           "carmax_access": load_carmax_access(),
                           "results_stats": {k: {"n": v["n"], "median": v["median"], "enough": v["enough"]}
                                             for k, v in results.stats(results.load_history()).items()}}
                self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/inspection":
                rows = inspection_source(q)
                title = ("На осмотр" + (f" — {', '.join(sorted(place_choice(q)))}" if q.get("place") else "") + (" — отобранные" if q.get("picked") == "1" else "")
                         + (f" — {q['q']}" if q.get("q") else "" if q.get("place") or q.get("picked") == "1" else " — все машины из файлов"))
                self._send(render_html(rows, title).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/api/files":         # дёшево: только список файлов — окно пересчитывает таблицу, если он изменился
                pages = find_pages(folders, float(q.get("hours") or 24))
                if fb_market.import_files(folders):       # ответ Muse файлом fb_market*.csv в «Загрузках» — прочитать
                    _SLOW_CACHE.pop("fb_market", None)
                if cargurus.import_files(folders):        # ответ CarGurus файлом cargurus*.csv
                    _SLOW_CACHE.pop("cargurus", None)
                # + избранное CarMax: сняли звёздочку — окно пересчитывается сразу, не дожидаясь нового файла.
                extra = [f"{path.name}:{_mtime(path):.0f}" for path in (FAVORITES_PATH, OWNERS_PATH, voice.LOCAL_PATH, voice.WINDOW_PATH, REJECTED_PATH, SITE_NOTES_PATH, PHOTOS_PATH, carfax.PATH, MANUAL_PATH, agent_auto.PATH) if path.exists()]
                extra += [f"carfax-status:{v.get('at', 0)}" for v in CARFAX_STATUS.values()] + [f"carfax-login:{load_carfax_login()['at']}"]
                voice.pull_soon()                     # заметки с телефона — раз в пару минут, в фоне
                self._send(json.dumps([f"{p.name}:{_mtime(p):.0f}" for p in pages] + extra).encode("utf-8"))
            elif url.path == "/api/remote_status":      # окно: доступ с телефона, расширение на Mac (для телефона)
                self._send(json.dumps(remote.status(), ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/auto_kbb":           # окно: популярные без фото — KBB сразу, без кнопки
                costs_now = load_costs(costs_path)
                rows = search_rows(find_pages(folders, 168), cache, costs_now, "")
                self._send(json.dumps({"cars": auto_kbb_cars(rows, costs_now)}).encode("utf-8"))
            elif url.path == "/api/photos_needed":      # расширение: у каких машин «без фото» посмотреть карточку лота
                rows = search_rows(find_pages(folders, 168), cache, load_costs(costs_path), "")
                self._send(json.dumps({"cars": photos_needed(rows)}).encode("utf-8"))
            elif url.path == "/api/owners_needed":      # расширение: для каких машин открыть AutoCheck
                rows = search_rows(find_pages(folders, float(q.get("hours") or 168)), cache, load_costs(costs_path), "")
                self._send(json.dumps({"vins": owners_needed(rows)}).encode("utf-8"))
            elif carfax.VIN_RE.fullmatch(url.path[len("/carfax/"):].upper()) and url.path.startswith("/carfax/"):
                # Сохранённый отчёт Carfax в программе (окно на Mac и на телефоне): итоги, сервис, календарь ТО, полный текст.
                vin = url.path[len("/carfax/"):].upper()
                body = carfax.page(vin, q.get("mi", ""), q.get("car", ""), vin_features.engine({"vin": vin}))
                if body:
                    self._send(body.encode("utf-8"), "text/html; charset=utf-8")
                else:
                    self._send("Отчёта Carfax по этому VIN в программе нет.".encode("utf-8"), "text/plain; charset=utf-8", status=404)
            elif url.path.startswith("/carfax/") and url.path.endswith("/copy"):    # копия отчёта с Carfax Online — без входа на сайт
                vin = url.path[len("/carfax/"):-len("/copy")].upper()
                body = carfax.copy_html(vin) if carfax.VIN_RE.fullmatch(vin) else ""
                if body:   # чужая страница с нашего адреса: никаких скриптов (CSP), только картинки и стили изнутри
                    self._send(body.encode("utf-8"), "text/html; charset=utf-8", headers={
                        "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline' data:; font-src data:; media-src data:; frame-src data:"})
                else:
                    self._send("Копии этого отчёта нет: она сохраняется с версии 2026-11-28 (расширение 2.34), когда отчёт открывается на Carfax Online.".encode("utf-8"),
                               "text/plain; charset=utf-8", status=404)
            elif url.path.startswith("/carfax/") and url.path.endswith(".pdf"):     # PDF Carfax из окна («PDF ↗»)
                vin = url.path[len("/carfax/"):-len(".pdf")].upper()
                path = carfax.PDF_DIR / f"{vin}.pdf"
                if carfax.VIN_RE.fullmatch(vin) and path.is_file():
                    card = purchases.load()["cars"].get(vin) or {"vin": vin, "car": (carfax.load().get(vin, {}).get("summary") or {}).get("car", "")}
                    name = purchases.file_name(card)          # «Carfax 2014 Honda Odyssey 5FN….pdf» — так и уйдёт клиенту
                    self._send(path.read_bytes(), "application/pdf", headers={
                        "Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}"})
                else:
                    self._send(b"not found", "text/plain; charset=utf-8", status=404)
            elif url.path == "/bids_market":           # «📊 Рынок по ставкам»: FB / CarGurus по машинам с вашей ставкой — bid_market.py
                costs_now = load_costs(costs_path)
                rows_ = search_rows(find_pages(folders, 168), cache, costs_now, "")
                try:
                    my_deals = deals.load()
                except Exception:                          # журнала сделок нет или он испорчен — без него
                    my_deals = []
                self._send(bid_market.page(rows_, costs_now, bid_market.load(), agent_auto.summary(), my_deals).encode("utf-8"),
                           "text/html; charset=utf-8")
            elif url.path == "/purchases":             # «🧾 Мои покупки»: купленные машины и Carfax в PDF для клиентов
                purchases.sync(results.load_history())
                archive = next((f for f in folders if f.name == ARCHIVE_NAME), None)
                for vin in purchases.need_pdf():       # страница отчёта есть, PDF ещё нет — напечатать
                    carfax.pdf_later(vin, archive / "Carfax" if archive else None)
                costs_now = load_costs(costs_path)
                why, note = carfax_auto_pause(load_carfax_auto(), costs_now)
                login = note if why == "login" else ""
                left = len(purchases.need_fetch())
                queue = (f"ждут Carfax: {left}" + (f" — пауза: {note}" if why and why != "login" else "")) if left else ""
                self._send(purchases.page(login, queue, bool(carfax.find_chrome())).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/purchases/carfax.zip":  # все готовые PDF покупок одним архивом
                data, n = purchases.zip_bytes()
                self._send(data, "application/zip", headers={"Content-Disposition": f"attachment; filename=\"Carfax {time.strftime('%Y-%m-%d')} ({n}).zip\""})
            elif url.path == "/followup":              # «🔎 Повторный Carfax»: что стало с машинами дилеров после CarMax
                costs_now = load_costs(costs_path)
                followup.refresh(results.load_history(), costs_now)
                body = followup.page(followup.load(), costs_now)
                followup.mark_viewed()                 # открыли — «новое» в окне гаснет
                _SLOW_CACHE.pop("followup", None)
                self._send(body.encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/carfax_stats":          # Carfax × итоги торгов: влияет ли история на цену продажи
                search_rows(find_pages(folders, 168), cache, load_costs(costs_path), "")    # свежие итоги — в базу
                joined = carfax.results_join(results.load_history(shared=True), analytics.load_kbb_log(shared=True))
                self._send(carfax.stats_page(joined, len(carfax.load())).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/mmr":                   # «≈ MMR» у машины: по каким машинам посчитано + «Открыть Manheim MMR»
                vin_q = re.sub(r"[^A-Z0-9]", "", q.get("vin", "").upper())
                found = vin_rows(vin_q, folders, cache, load_costs(costs_path)) if len(vin_q) == 17 else []
                row = next((r for r in found if str(r.get("vin", "")).upper() == vin_q), None)
                if not row:
                    self._send("Машины с таким VIN нет в сохранённых страницах.".encode("utf-8"), "text/plain; charset=utf-8", status=404)
                    return
                cfg = flip.config(load_costs(costs_path))
                self._send(flip.mmr_page(row, flip.index(flip.load_obs()), int(cfg["min_comps"])).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/flip":                  # «🔁 Опт на Manheim»: есть ли смысл покупать на CarMax и сдавать на Manheim
                costs_now = load_costs(costs_path)
                flip.refresh_obs(folders, days=int(flip.config(costs_now)["obs_days"]))
                self._send(flip.page(results.load_history(), costs_now).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/resale":                # «🔁 Перепродажи»: кто купил на CarMax и выставил на Manheim, наценка
                history = results.load_history()
                resale.refresh(folders, history)
                self._send(resale.page(resale.load(), resale.carmax_buys(history), resale.postsale_todo(folders, history)).encode("utf-8"),
                           "text/html; charset=utf-8")
            elif url.path in ("/agent/cg", "/agent/fb"):   # Claude в Chrome (ярлык по расписанию): задание + поле ответа — agent_auto.py
                s = url.path[-2:]
                costs_now = load_costs(costs_path)
                mod = cargurus if s == "cg" else fb_market
                def page_build():                          # сначала машины с вашей ставкой (bid_market), потом общее
                    rows_ = search_rows(find_pages(folders, 168), cache, costs_now, "")
                    got_ = bid_market.next_task(rows_, s, costs_now, lambda vins: mod.task(rows_, costs_now, vins=vins))
                    if got_:
                        bid_market.mark(got_[1], s)
                        return got_[0]
                    return mod.task(rows_, costs_now)
                job = agent_auto.page_task(s, page_build)
                if job.get("text"):
                    mod.mark_asked(job.get("ids") or {})    # номера G1… / C1… — чтобы понять ответ
                    _SLOW_CACHE.pop("cargurus" if s == "cg" else "fb_market", None)
                self._send(agent_auto.page(s, job).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path in ("/api/fb_task", "/api/cg_task"):   # окно: задание для Muse / CarGurus — только группы без свежих цен
                costs_now = load_costs(costs_path)
                mod = fb_market if url.path == "/api/fb_task" else cargurus
                vins = [v for v in re.split(r"[^A-Za-z0-9]+", q.get("vins", "")) if len(v) == 17]   # «🛒 Рынок» — выбранные машины
                self._send(json.dumps(mod.task(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now, vins=vins or None),
                                      ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/vrp":               # окно: вход на vin-reports-pro сохранён? (пароль не показывается)
                v = load_vrp()
                self._send(json.dumps({"email": v.get("email", ""), "saved": bool(v.get("email") and v.get("password"))}, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/logger_status":     # окно: запись торгов (понедельник 7:55)
                self._send(json.dumps(LOGGER_STATUS, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/photos_status":     # окно: как идёт «📷 Проверить фото»
                self._send(json.dumps(PHOTOS_STATUS, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/carfax_status":     # окно: что сейчас с заказами Carfax (расширение сообщает по ходу)
                self._send(json.dumps(CARFAX_STATUS, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/version":
                self._send(json.dumps({"version": PROGRAM_VERSION}).encode("utf-8"))
            elif url.path == "/api/load_status":       # окно ждёт список: сколько страниц ещё разбирается
                pages = list_pages(find_pages(folders, 168))
                self._send(json.dumps({"pending": cache.pending(pages), "total": len(pages), "parsing": cache.parsing,
                                       "parsed": cache.parsed}, ensure_ascii=False).encode("utf-8"))
            elif url.path in ("/day_review", "/day_review.xlsx"):   # разбор дня торгов по файлу записи торгов (auction_all_….csv)
                found = day_review.files(folders)
                day = q.get("day") or (max(found) if found else "")
                costs_now = load_costs(costs_path)
                rep = day_review.build(day, found, review.load(), results.load_history(shared=True),
                                       list(followup.config(costs_now, followup.load())["buyers"]) + list(costs_now.get("day_review_dealers") or day_review.EXTRA_DEALERS),
                                       carfax.load()) if day else {}
                if url.path.endswith(".xlsx"):
                    self._send(day_review.xlsx(rep), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                               headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(f'Торги {day} — разбор.xlsx')}"})
                else:
                    self._send(day_review.page(rep).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/review":              # разбор торгов: наш прогноз ↔ итоги
                search_rows(find_pages(folders, float(q.get("hours") or 168)), cache, load_costs(costs_path), "")   # свежие итоги — в базу
                self._send(review.render(results.load_history()).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/analytics":           # своя база: KBB, итоги торгов, доли по площадкам и моделям
                pages = find_pages(folders, float(q.get("hours") or 168))
                search_rows(pages, cache, load_costs(costs_path), "")      # свежие файлы — в базу
                self._send(analytics.render(results.load_history(), analytics.load_kbb_log()).encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/install":               # страница установки закладки и расширения
                page = Path(__file__).resolve().parent.parent / "tools" / "bookmarklet" / "install.html"
                if page.exists():
                    self._send(page.read_bytes(), "text/html; charset=utf-8")
                else:
                    self._send("Нет файла tools/bookmarklet/install.html — скачайте программу заново.".encode("utf-8"), "text/plain; charset=utf-8", 404)
            elif url.path == "/api/sold_for_kbb":     # проданные без KBB — для своей статистики
                search_rows(find_pages(folders, float(q.get("hours") or 168)), cache, load_costs(costs_path), "")   # свежие итоги — в базу
                costs = load_costs(costs_path)
                if q.get("all") == "1":                   # список «Проданные» в окне: все, с KBB и без
                    self._send(json.dumps(sold_recent(costs), ensure_ascii=False).encode("utf-8"))
                else:
                    self._send(json.dumps(sold_for_kbb(costs), ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/inbox":            # состояние отправки Claude (токен не показывается)
                self._send(json.dumps(inbox.state(), ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/notes_report":
                self._send(json.dumps(NOTES_REPORT, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/notes_queue":   # расширение: каким машинам вписать заметку на CarMax фоном (notes_bg.py)
                costs_now = load_costs(costs_path)
                answer = notes_bg.queue(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now)
                _SLOW_CACHE["notes_bg"] = (time.time(), {k: answer[k] for k in ("pending", "written", "failed")} | {"enabled": answer["cfg"]["enabled"]})
                self._send(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/notes_bg":       # окно: «✍ Заметки на CarMax фоном» — сколько записано, сколько ждут, как идёт
                costs_now = load_costs(costs_path)
                counts = cached("notes_bg", 60, lambda: notes_bg.summary(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now))
                cfg = {k: v for k, v in notes_bg.config(costs_now).items() if k in ("every_min", "from_hour", "to_hour")}
                self._send(json.dumps({**counts, "status": NOTES_BG, "cfg": cfg}, ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/notes":         # для расширения: тексты заметок (Notes) машинам с настоящим KBB
                pages = find_pages(folders, float(q.get("hours") or 168))
                rows = search_rows(pages, cache, load_costs(costs_path), "")
                # Убранным из избранного CarMax заметку не пишем: запись в Notes вернула бы машину в избранное.
                # Расширение 2.19+ (?ext=…) умеет убрать из Notes на CarMax строку «MP …» стёртой ставки.
                self._send(json.dumps(notes.notes_for([r for r in rows if not r.get("favorite_removed") and not r.get("archived")],
                                                      clear_mp=bool(q.get("ext"))),
                                      ensure_ascii=False).encode("utf-8"))
            elif url.path == "/api/links":
                self._send(json.dumps(search_links(q.get("q", ""), num("y1"), num("y2")), ensure_ascii=False).encode("utf-8"))
            else:
                self._send(b'{"error":"not found"}', status=404)

        def do_POST(self) -> None:
            if urlparse(self.path).path == "/api/shutdown":   # новая версия при запуске закрывает эту (только с заголовком X-LA)
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                self._send(b'{"ok":true}')
                threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
                return
            if urlparse(self.path).path == "/api/save_page":      # расширение, автосбор: страница аукциона — сразу в папку программы
                # Мимо загрузок Chrome: файл не теряется из-за настроек или сбоя скачивания (05.11: «собрано 3 площадки,
                # 696 машин», а файлов в «Загрузках» нет). Только с заголовком X-LA — обычная веб-страница его не пошлёт.
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > 80 * 1024 * 1024:
                    self._send(b'{"ok":false,"error":"too big"}', status=413)
                    return
                data = json.loads(self.rfile.read(length) or b"{}")
                name, html = Path(str(data.get("name") or "")).name, str(data.get("html") or "")
                if not SAVED_BY_BOOKMARKLET.match(name) or name.startswith("KBB_") or len(html) < 500:
                    self._send(b'{"ok":false,"error":"bad page"}', status=400)
                    return
                folder = next((f for f in folders if f.name == ARCHIVE_NAME), folders[0])
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    target = _free_name(folder, name)
                    target.write_text(html, encoding="utf-8")
                except OSError as err:
                    self._send(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False).encode("utf-8"), status=500)
                    return
                self._send(json.dumps({"ok": True, "path": str(target)}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/scan":           # «📷»: фото штрихкода VIN / VIN / номер лота с площадки
                length = int(self.headers.get("Content-Length") or 0)
                if length > 15 * 1024 * 1024:
                    self._send(b'{"ok":false,"error":"\u0444\u043e\u0442\u043e \u0441\u043b\u0438\u0448\u043a\u043e\u043c \u0431\u043e\u043b\u044c\u0448\u043e\u0435"}', status=413)
                    return
                try:
                    data = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    data = {}
                answer = scan_car(data if isinstance(data, dict) else {}, folders, cache, load_costs(costs_path))
                self._send(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/bid_market":     # «📊 Рынок по ставкам»: авто вкл / выкл, «🔄 Проверить сейчас»
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    data = json.loads(self.rfile.read(min(length, 65536)) or b"{}")
                except ValueError:
                    data = {}
                out = {"ok": True}
                if "auto" in data:
                    st_ = bid_market.set_auto(bool(data.get("auto")))
                    out["note"] = "проверять рынок по ставкам сами — " + ("включено" if st_["auto"] else "выключено")
                if data.get("now"):
                    costs_now = load_costs(costs_path)
                    rows_ = search_rows(find_pages(folders, 168), cache, costs_now, "")
                    vins = [r["vin"].upper() for r in bid_market.bid_rows(rows_)][:bid_market.PER_TASK]
                    notes_ = []
                    for s_, m_, name in (("fb", fb_market, "Facebook"), ("cg", cargurus, "CarGurus")):
                        if not vins:
                            break
                        res = agent_auto.queue(s_, m_.task(rows_, costs_now, vins=vins), "bids", vins)
                        if res.get("ok"):
                            bid_market.mark(vins, s_)            # номера C1… — когда расширение возьмёт задание (agent_next)
                        notes_.append(f"{name}: " + (f"задание по {len(vins)} машинам — в очереди" if res.get("ok") else res.get("note", "не вышло")))
                    out["note"] = " · ".join(notes_) if vins else "машин со ставкой и торгами впереди нет"
                self._send(json.dumps(out, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/purchases":      # «🧾 Мои покупки»: добавить / убрать / заметка
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    data = json.loads(self.rfile.read(min(length, 65536)) or b"{}")
                except ValueError:
                    data = {}
                answer: dict = {"ok": False}
                if data.get("add"):
                    vin = re.sub(r"[^A-Z0-9]", "", str(data["add"]).upper())
                    if not purchases.VIN_RE.fullmatch(vin):
                        answer = {"ok": False, "error": "VIN — 17 знаков (буквы и цифры, без I, O, Q)"}
                    else:
                        info = {k: data.get(k) for k in ("car", "date", "auction", "lot", "price", "miles", "note")}
                        if not info.get("car"):            # машина: из итогов торгов, из списков лотов, иначе — по VIN (NHTSA)
                            rec = next((r for r in results.load_history().values() if str(r.get("vin") or "").upper() == vin), None)
                            if rec:
                                info.update(car=purchases._car(rec), auction=info.get("auction") or rec.get("auction"), lot=info.get("lot") or rec.get("lot"),
                                            miles=info.get("miles") or rec.get("miles"))
                            else:
                                found = vin_rows(vin, folders, cache, load_costs(costs_path))
                                if found:
                                    r = found[0]
                                    info.update(car=" ".join(str(r.get(k) or "") for k in ("year", "make", "model", "trim")).strip(),
                                                auction=info.get("auction") or place_of_row(r), lot=info.get("lot") or r.get("lot_number"),
                                                miles=info.get("miles") or r.get("odometer_miles"))
                                else:
                                    dec = scan.vpic(vin)
                                    if dec:
                                        info["car"] = " ".join(x for x in (dec.get("year"), dec.get("make"), dec.get("model"), dec.get("trim")) if x)
                        answer = {"ok": purchases.add(vin, info), "vin": vin}
                elif data.get("remove"):
                    answer = {"ok": purchases.remove(str(data["remove"]))}
                elif data.get("note"):
                    answer = {"ok": purchases.set_note(str(data["note"]), str(data.get("text") or ""))}
                self._send(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/manheim_list":   # окно: машины Manheim в общем списке — да / нет
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    data = json.loads(self.rfile.read(min(length, 4096)) or b"{}")
                except ValueError:
                    data = {}
                set_manheim(bool(data.get("on")))
                if manheim_on():
                    from . import prewarm
                    prewarm.start(find_pages(folders, 168), cache)
                self._send(json.dumps({"ok": True, "manheim": manheim_on()}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/favorite":       # расширение: звёздочка на CarMax
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                answer = add_favorites(list(data.get("cars") or [])[:50], load_costs(costs_path))
                self._send(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/voice_push":     # окно: «📱 На телефон» — тот же список, что на печать
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                q = {k: v[0] for k, v in parse_qs(str(data.get("params") or "")).items()}
                removed = {str(v).upper() for v in data.get("removed") or []}      # убраны кнопкой ✕ в списке на печать
                rows = [r for r in inspection_source(q) if str(r.get("vin", "")).upper() not in removed]
                if data.get("keep") is not None:     # из самого списка на осмотр: ровно эти машины и ваш текст графы «Заметки»
                    keep = [str(v).upper() for v in data.get("keep") or []]
                    notes_in = {str(k).upper(): str(v)[:500] for k, v in (data.get("notes") or {}).items()}
                    rows = [dict(r) for r in rows if str(r.get("vin", "")).upper() in keep]     # копии: строки — из кэша окна
                    for r in rows:
                        if notes_in.get(str(r.get("vin", "")).upper()):
                            r["print_note"] = notes_in[str(r["vin"]).upper()]
                self._send(json.dumps(voice.push_list(rows), ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/owners_scope":    # окно: «👤 Владельцы» для машин этого списка
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                vins = [str(v).upper() for v in (data.get("vins") or []) if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(v).upper())]
                OWNERS_SCOPE.update(vins=vins, at=time.time())
                self._send(json.dumps({"vins": len(vins)}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/owners":          # расширение: число владельцев из AutoCheck
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                self._send(json.dumps({"saved": save_owners(list(data.get("cars") or [])[:50])}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/vrp":            # окно: сохранить вход на vin-reports-pro
                if not str(self.headers.get("Content-Type", "")).startswith("application/json"):   # чужая страница так не пошлёт
                    self._send(b"{}", status=415)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 5000)) or b"{}")
                v = save_vrp(data.get("email", ""), data.get("password") or None)
                self._send(json.dumps({"email": v["email"], "saved": bool(v["email"] and v["password"])}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/vrp_login":      # расширение: сайт просит войти — логин и пароль (только с X-LA)
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                v = load_vrp()
                self._send(json.dumps({"email": v.get("email", ""), "password": v.get("password", "")}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/vrp_page":       # расширение: страница заказа, где не нашлось поле VIN, — в data/carfax
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 8 * 1024 * 1024)) or b"{}")
                html_text = str(data.get("html") or "")
                if len(html_text) > 200:
                    carfax.PDF_DIR.mkdir(parents=True, exist_ok=True)
                    path = carfax.PDF_DIR / f"vrp_order_page_{time.strftime('%Y-%m-%d_%H%M')}.html"
                    path.write_text(html_text, encoding="utf-8")
                    self._send(json.dumps({"ok": True, "path": str(path)}, ensure_ascii=False).encode("utf-8"))
                else:
                    self._send(b'{"ok":false}')
                return
            if urlparse(self.path).path in ("/api/remote_cmd", "/api/remote_poll", "/api/remote_settings"):
                # Телефон: кнопка, которую выполняет расширение, — в очередь (remote_cmd). Расширение на Mac раз в 30 с
                # забирает очередь и отдаёт своё состояние (remote_poll, только X-LA). PIN — только в окне на Mac.
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    data = json.loads(self.rfile.read(min(length, 200_000)) or b"{}")
                except ValueError:
                    data = {}
                if path == "/api/remote_poll":
                    if self.headers.get("X-LA") != "1":
                        self._send(b"{}", status=403)
                        return
                    self._send(json.dumps({"commands": remote.take_commands(data.get("status"))}, ensure_ascii=False).encode("utf-8"))
                    return
                if path == "/api/remote_settings":
                    if "enabled" in data:
                        remote.set_enabled(bool(data.get("enabled")))
                    error = remote.set_pin(str(data.get("pin") or "")) if "pin" in data else ""
                    if "pin" in data and not error and data.get("pin"):
                        remote.set_enabled(True)
                    self._send(json.dumps({**remote.status(), "ok": not error, "pin_error": error}, ensure_ascii=False).encode("utf-8"),
                               status=400 if error else 200)
                    return
                error = remote.add_command(data)
                self._send(json.dumps({"ok": not error, "error": error}, ensure_ascii=False).encode("utf-8"), status=400 if error else 200)
                return
            if urlparse(self.path).path == "/api/kbb_week":
                # «KBB на неделю» (расширение, чт 18:00 → пт 9:00): batch — следующая пачка машин для KBB-автопилота,
                # status — ход для окна. Только расширение (X-LA): пачка отмечает машины как «спрошенные».
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 1024 * 1024)) or b"{}")
                if data.get("action") == "status":
                    state = data.get("state") if isinstance(data.get("state"), dict) else {}
                    KBB_WEEK_STATUS.clear()
                    KBB_WEEK_STATUS.update({k: state.get(k) for k in ("week", "started", "batches", "asked", "last", "finished", "note", "manual", "deadline", "busy")})
                    KBB_WEEK_STATUS["got"] = time.time()
                    self._send(b'{"ok":true}')
                    return
                costs_now = load_costs(costs_path)
                rows = search_rows(find_pages(folders, 168), cache, costs_now, "")
                limit = max(1, min(int(data.get("limit") or KBB_WEEK_BATCH), 40))
                batch = kbb_week_batch(rows, costs_now, limit, only_all_in=bool(data.get("only_all_in")))
                _SLOW_CACHE["kbb_week"] = (time.time(), {k: batch[k] for k in ("pool", "have", "left", "failed", "failed_cars")})   # окну — свежий счёт
                self._send(json.dumps(batch, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/carfax_next":
                # Carfax сам (расширение, раз в минуту и сразу после готового отчёта): следующая машина с KBB без Carfax.
                # Только расширение (X-LA): ответ отмечает машину как заказанную.
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                costs_now = load_costs(costs_path)
                rows = search_rows(find_pages(folders, 168), cache, costs_now, "")
                nxt = carfax_next(rows, costs_now)
                if nxt.get("vin"):
                    _SLOW_CACHE.pop("carfax_auto", None)
                self._send(json.dumps(nxt, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path in ("/api/auction_log", "/api/logger_status", "/api/logger_page"):
                # Запись торгов (расширение): днём — резервная копия в данных программы (backup), в 16:00 — ОДИН файл итогов
                # дня в «Загрузки/Lot Analyzer» (final_of — копия удаляется); вкладку закрыли — файл дня из копии (promote).
                # Ход записи — окну, страница, на которой не вышло, — в данные программы для разбора.
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > 60 * 1024 * 1024:
                    self._send(b'{"ok":false,"error":"too big"}', status=413)
                    return
                data = json.loads(self.rfile.read(length) or b"{}")
                path = urlparse(self.path).path
                if path == "/api/logger_status":
                    LOGGER_STATUS.clear()
                    LOGGER_STATUS.update({k: data.get(k) for k in ("enabled", "date", "step", "note", "file", "started", "exported", "next", "at", "manual", "backup", "saved")})
                    stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
                    LOGGER_STATUS["stats"] = {k: stats.get(k) for k in ("lots", "sold", "bids", "lanes", "last")}
                    LOGGER_STATUS["got"] = time.time()
                    self._send(b'{"ok":true}')
                    return
                if path == "/api/logger_page":
                    step = re.sub(r"[^a-z]", "", str(data.get("step") or "page"))[:12] or "page"
                    try:
                        DATA_DIR.mkdir(parents=True, exist_ok=True)
                        (DATA_DIR / f"logger_page_{step}_{time.strftime('%Y-%m-%d_%H%M%S')}.html").write_text(str(data.get("html") or ""), encoding="utf-8")
                        for old in sorted(DATA_DIR.glob("logger_page_*.html"))[:-6]:
                            old.unlink()
                    except OSError:
                        pass
                    self._send(b'{"ok":true}')
                    return
                name, text = Path(str(data.get("name") or "")).name, str(data.get("text") or "")
                promote = Path(str(data.get("promote") or "")).name
                done_backup = Path(str(data.get("final_of") or "")).name
                if not LOGGER_FILE.match(name) or (promote and not LOGGER_FILE.match(promote)) or (not promote and len(text) < 50):
                    self._send(b'{"ok":false,"error":"bad file"}', status=400)
                    return
                folder = LOGGER_BACKUP_DIR if data.get("backup") else next((f for f in folders if f.name == ARCHIVE_NAME), folders[0])
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    if promote:
                        source = LOGGER_BACKUP_DIR / promote
                        if not source.is_file():
                            self._send(b'{"ok":false,"error":"no backup"}', status=404)
                            return
                        text = source.read_text(encoding="utf-8")
                    tmp = folder / (name + ".part")
                    tmp.write_text(text, encoding="utf-8")
                    tmp.replace(folder / name)            # новая версия целиком, без полузаписанного
                    for used in (promote, done_backup):   # файл дня записан — резервная копия больше не нужна
                        if used and LOGGER_FILE.match(used):
                            (LOGGER_BACKUP_DIR / used).unlink(missing_ok=True)
                except OSError as err:
                    self._send(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False).encode("utf-8"), status=500)
                    return
                self._send(json.dumps({"ok": True, "path": str(folder / name)}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/photos_status":  # расширение: проверка фото идёт / готово / CarMax не пустил
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 20000)) or b"{}")
                PHOTOS_STATUS.clear()
                PHOTOS_STATUS.update({k: (int(data[k]) if str(data.get(k, "")).isdigit() else 0) for k in ("total", "done", "found", "failed", "pass")})
                PHOTOS_STATUS.update({k: str(data.get(k) or "")[:300] for k in ("state", "why", "url", "title", "error", "note", "current")})
                PHOTOS_STATUS["at"] = time.time()
                self._send(b'{"ok":true}')
                return
            if urlparse(self.path).path == "/api/carfax_status":  # расширение: заказ Carfax идёт / нужен вход / не вышло / готово
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 20000)) or b"{}")
                vin = str(data.get("vin") or "").upper()
                state = str(data.get("status") or "")[:20]
                if carfax.VIN_RE.fullmatch(vin):
                    CARFAX_STATUS[vin] = {"status": state, "note": str(data.get("note") or "")[:300], "at": time.time()}
                if state == "login":                      # страница входа / подтверждения телефона — пауза до входа
                    set_carfax_login(True, str(data.get("note") or "")[:300])
                elif state == "done" or data.get("signed_in"):   # отчёт открылся / вы вошли на Carfax Online
                    set_carfax_login(False)
                self._send(b'{"ok":true}')
                return
            if urlparse(self.path).path == "/api/carfax_copy":    # расширение 2.34: страница отчёта Carfax Online целиком (MHTML)
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > 60 * 1024 * 1024:
                    self._send(b'{"ok":false,"error":"too big"}', status=413)
                    return
                data = json.loads(self.rfile.read(length) or b"{}")
                vin = str(data.get("vin") or "").strip().upper()
                ok = carfax.save_copy(vin, str(data.get("mhtml") or "").encode("utf-8", "replace"))
                if ok:              # PDF — в фоне: data/carfax/<VIN>.pdf и «Загрузки/Lot Analyzer/Carfax»
                    archive = next((f for f in folders if f.name == ARCHIVE_NAME), None)
                    carfax.pdf_later(vin, archive / "Carfax" if archive else None)
                self._send(json.dumps({"ok": ok}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/carfax_pdf":     # расширение: PDF Carfax, заказанного кнопкой «📄 Carfax»
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > 40 * 1024 * 1024:
                    self._send(b'{"ok":false,"error":"too big"}', status=413)
                    return
                data = json.loads(self.rfile.read(length) or b"{}")
                try:
                    import base64
                    rec = carfax.save_pdf(str(data.get("vin") or ""), str(data.get("url") or ""), base64.b64decode(str(data.get("pdf") or "")))
                except (ValueError, RuntimeError, OSError) as err:
                    self._send(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False).encode("utf-8"))
                    return
                except Exception as err:                       # битый PDF — сказать, а не упасть
                    self._send(json.dumps({"ok": False, "error": f"PDF не читается: {err}"}, ensure_ascii=False).encode("utf-8"))
                    return
                self._send(json.dumps({"ok": bool(rec), "line": (rec or {}).get("line", ""), "flags": (rec or {}).get("flags", []),
                                       "error": "" if rec else "это не отчёт Carfax"}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/carfax":         # расширение: отчёт Carfax (Carfax Online) — текст и адрес
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                rec = carfax.save(data.get("vin", ""), data.get("url", ""), str(data.get("text") or "")[:400000])
                if rec:
                    set_carfax_login(False)                 # отчёт пришёл — значит, вход на Carfax есть
                self._send(json.dumps({"ok": bool(rec), "line": (rec or {}).get("line", "")}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/mmr":            # окно: MMR вручную (mmr.manheim.com / приложение Manheim)
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 10000)) or b"{}")
                self._send(json.dumps({"ok": liquidity.save_mmr(data.get("vin", ""), data.get("usd", ""))}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/followup":       # страница /followup: дилеры в списке, «🔁 ещё раз»
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 10000)) or b"{}")
                costs_now = load_costs(costs_path)
                out = {"ok": True}
                if data.get("again"):
                    out["ok"] = followup.again(str(data["again"]))
                if data.get("add") or data.get("remove"):
                    out["buyers"] = followup.set_buyers(str(data.get("add") or ""), str(data.get("remove") or ""), costs_now)
                    followup.refresh(results.load_history(), costs_now)
                _SLOW_CACHE.pop("followup", None)
                self._send(json.dumps(out, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path in ("/api/agent_run", "/api/agent_auto", "/api/agent_next", "/api/agent_report", "/api/agent_answer"):
                path_ = urlparse(self.path).path
                if path_ in ("/api/agent_next", "/api/agent_report", "/api/agent_answer") and self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)          # только расширение и страница программы — не чужой сайт
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 2_000_000)) or b"{}")
                s = "cg" if data.get("src") == "cg" else "fb"
                if path_ == "/api/agent_report" and agent_auto.owner(str(data.get("id") or "")) == "cg":
                    s = "cg"                                   # CarGurus через Muse: расширение шлёт ответ как от Muse
                mod = cargurus if s == "cg" else fb_market
                costs_now = load_costs(costs_path)

                def build(vins=None, mod=mod):
                    return mod.task(search_rows(find_pages(folders, 168), cache, costs_now, ""), costs_now, vins=vins)
                if path_ == "/api/agent_run":                  # окно: «🤖 Muse сам» / «🤖 CarGurus сам» (+ отмеченные «🛒 Рынок»)
                    vins = [v for v in re.split(r"[^A-Za-z0-9]+", ",".join(map(str, data.get("vins") or []))) if len(v) == 17]
                    out = agent_auto.queue(s, build(vins or None), "picked" if vins else "button", vins)
                elif path_ == "/api/agent_auto":               # окно: «Авто раз в день»; CarGurus — через Muse / Claude в Chrome
                    if data.get("via"):
                        out = {"ok": True, **agent_auto.set_via(s, "claude" if data.get("via") == "claude" else "muse")}
                    else:
                        out = {"ok": True, **agent_auto.set_auto(s, bool(data.get("on")), data.get("hour"))}
                elif path_ == "/api/agent_next":               # расширение (раз в минуту): есть задание для Muse? (Facebook, CarGurus)
                    def bids_for(m, src):                    # «📊 Рынок по ставкам»: машины с вашей ставкой — bid_market.py
                        def f():
                            rows_ = search_rows(find_pages(folders, 168), cache, costs_now, "")
                            return bid_market.next_task(rows_, src, costs_now, lambda vins: m.task(rows_, costs_now, vins=vins))
                        return f
                    got = agent_auto.next_muse({"fb": lambda: build(mod=fb_market), "cg": lambda: build(mod=cargurus)},
                                               bids={"fb": bids_for(fb_market, "fb"), "cg": bids_for(cargurus, "cg")})
                    out = {}
                    if got:
                        s, job = got
                        (cargurus if s == "cg" else fb_market).mark_asked(job.get("ids") or {})
                        if job.get("kind") == "bids":
                            bid_market.mark(job.get("vins") or [], s)
                        url_ = str(fb_market.config(costs_now).get("agent_url") or "https://muse.ai/")
                        out = {"id": job["id"], "text": job["text"], "kind": job["kind"], "url": url_, "src": s}
                elif path_ == "/api/agent_report":             # расширение: отправлено / ответ / не вышло
                    state, job_id = str(data.get("state") or ""), str(data.get("id") or "")
                    out = {"ok": True}
                    if state == "done":
                        res = mod.add_answer(str(data.get("text") or ""))
                        if res.get("ok"):
                            note = f"загружено объявлений: {res['added']} новых (в ответе {res['found']}, групп {res['groups']})"
                            agent_auto.report(s, job_id, "done", note)
                            out = {"ok": True, "close": True, "note": note}
                        else:
                            state, data["note"] = "error", "Muse ответил без таблицы — вкладка muse.ai оставлена открытой, посмотрите ответ"
                    if state == "error":
                        job = agent_auto.report(s, job_id, "error", str(data.get("note") or "не вышло"))
                        if job:
                            mod.unmark_asked(job.get("ids") or {})   # не дошло — эти группы можно спросить снова
                            if job.get("kind") == "bids":
                                bid_market.unmark(job.get("vins") or [], s)
                        out = {"ok": False, "close": False}
                    elif state != "done":
                        agent_auto.report(s, job_id, "sent", str(data.get("note") or ""))
                else:                                          # /api/agent_answer — страница /agent/cg (Claude в Chrome)
                    out = mod.add_answer(str(data.get("text") or ""))
                    if out.get("ok"):
                        agent_auto.answered(s, f"загружено объявлений: {out['added']} новых (в ответе {out['found']}, групп {out['groups']})")
                _SLOW_CACHE.pop("cargurus" if s == "cg" else "fb_market", None)
                self._send(json.dumps(out, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path in ("/api/fb_task", "/api/fb_answer", "/api/cg_task", "/api/cg_answer"):   # задание скопировано / ответ
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 2_000_000)) or b"{}")
                path_ = urlparse(self.path).path
                mod = fb_market if path_.startswith("/api/fb_") else cargurus
                if path_.endswith("_task"):
                    mod.mark_asked({str(k): str(v) for k, v in (data.get("ids") or {}).items()})
                    out = {"ok": True}
                else:
                    out = mod.add_answer(str(data.get("text") or ""))
                    if out.get("ok"):                      # у скольких машин теперь есть цены этого источника
                        costs_now = load_costs(costs_path)
                        rows = search_rows(find_pages(folders, 168), cache, costs_now, "")
                        field = "fb_median_usd" if mod is fb_market else "cg_median_usd"
                        out["cars"] = sum(1 for r in rows if r.get(field))
                        out["candidates"] = len(fb_market.candidates(rows))
                _SLOW_CACHE.pop("fb_market" if mod is fb_market else "cargurus", None)
                self._send(json.dumps(out, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/photos":         # расширение: фото на карточке лота CarMax
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                self._send(json.dumps({"saved": save_photos(list(data.get("cars") or [])[:100])}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/site_notes":     # расширение: ваш текст в Notes на CarMax
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                self._send(json.dumps({"saved": save_site_notes(list(data.get("cars") or [])[:300])}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/inspect":        # окно: «На осмотр» / убрать
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                self._send(json.dumps({"ok": mark_inspect(data.get("vin", ""), bool(data.get("on")), data.get("car", ""))}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/reject":         # окно: «🚫 Отбой» / «↩ вернуть»
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                self._send(json.dumps({"ok": set_rejected(data.get("vin", ""), bool(data.get("on")), data.get("car", ""))}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/window_note":    # окно: заметка к машине (🎤 голосом или текстом)
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                voice.save_window_note(data.get("vin", ""), data.get("text", ""))
                self._send(json.dumps({"ok": True}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/unfavorite":     # расширение: звёздочку на CarMax сняли
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                self._send(json.dumps({"removed": remove_favorites(list(data.get("cars") or [])[:50])}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/carmax_access":    # расширение: доступа к CarMax нет / снова есть (carmax_gate.js)
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                saved = save_carmax_access(json.loads(self.rfile.read(min(length, 100_000)) or b"{}"))
                self._send(json.dumps({"ok": True, "blocked": bool(saved)}).encode("utf-8"))
                return
            if urlparse(self.path).path in ("/api/notes_done", "/api/notes_bg_status"):   # расширение: заметки записаны / как идёт
                if self.headers.get("X-LA") != "1":
                    self._send(b"{}", status=403)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 2_000_000)) or b"{}")
                if urlparse(self.path).path == "/api/notes_done":
                    saved = notes_bg.done(list(data.get("cars") or [])[:500])
                    _SLOW_CACHE.pop("notes_bg", None)
                    self._send(json.dumps({"ok": True, "saved": saved}).encode("utf-8"))
                    return
                NOTES_BG.clear()
                NOTES_BG.update({k: (int(data[k]) if str(data.get(k, "")).isdigit() else 0) for k in ("total", "done", "written", "same", "failed")})
                NOTES_BG.update({k: str(data.get(k) or "")[:300] for k in ("state", "why", "url", "title", "note", "current")})
                NOTES_BG["at"] = time.time()
                if NOTES_BG["state"] in ("done", "blocked", "closed", "error"):
                    _SLOW_CACHE.pop("notes_bg", None)
                self._send(b'{"ok":true}')
                return
            if urlparse(self.path).path == "/api/notes_report":     # расширение: что оно сделало с Notes на CarMax
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                site = "Manheim" if data.get("site") == "Manheim" else "CarMax"
                NOTES_REPORT[site] = {k: data[k] for k in ("url", "fields", "in_program", "ready", "written", "already", "failed", "busy", "note") if k in data}
                NOTES_REPORT[site]["at"] = time.strftime("%H:%M:%S")
                self._send(b"{}")
                return
            if urlparse(self.path).path == "/api/inbox":
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                repo = str(data.get("repo", "")).strip()
                if data.get("enabled") and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
                    self._send('{"error":"репозиторий в виде владелец/имя"}'.encode(), status=400)
                    return
                inbox.save_settings(repo, data.get("token") or None, bool(data.get("enabled")))
                self._send(json.dumps(inbox.state(), ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/bid":
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                vin = str(data.get("vin", "")).strip().upper()
                value = str(data.get("usd", "")).replace("$", "").replace(",", "").strip()
                if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin) or (value and not value.replace(".", "", 1).isdigit()):
                    self._send(b'{"error":"need vin and number"}', status=400)
                    return
                was = str(data.get("was", "")).replace("$", "").replace(",", "").strip()
                save_bid(vin, float(value) if value else None, float(was) if was.replace(".", "", 1).isdigit() else None)
                row = recalc_bid(vin, float(value) if value else None)        # только эта машина — окно не ждёт пересчёта всех
                self._send(json.dumps({"ok": True, "row": window_row(row, load_costs(costs_path)) if row else None}, ensure_ascii=False).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/bids_ceiling":    # окно: «MP = потолок» для машин списка
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                vins = {str(v).upper() for v in (data.get("vins") or [])}
                rows = search_rows(find_pages(folders, float(data.get("hours") or 168)), cache, load_costs(costs_path), "")
                bids = {}
                for r in rows:
                    if (r.get("vin") in vins and not r.get("passed") and r.get("phone_take") != "Не беру"
                            and not r.get("calc_verdict", "").startswith(("ПРОПУСТИТЬ", "НЕВЫГОДНО"))):
                        usd = ceiling_bid(r)
                        if usd:
                            bids[r["vin"]] = usd
                self._send(json.dumps({"saved": save_bids(bids)}).encode("utf-8"))
                return
            if urlparse(self.path).path == "/api/kbb":
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
                vin = str(data.get("vin", "")).strip().upper()
                value = str(data.get("usd", "")).replace("$", "").replace(",", "").strip()
                if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin) or (value and not value.replace(".", "", 1).isdigit()):
                    self._send(b'{"error":"need vin and number"}', status=400)
                    return
                save_kbb(vin, float(value) if value else None, str(data.get("miles", "")))
                self._send(b'{"ok":true}')
                return
            if urlparse(self.path).path != "/api/links":
                self._send(b'{"error":"not found"}', status=404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            if data.get("q") and data.get("auction") and str(data.get("url", "")).startswith("https://"):
                save_link(data["q"], data["auction"], data["url"])
                self._send(b'{"ok":true}')
            else:
                self._send(b'{"error":"need q, auction, https url"}', status=400)

    return Handler


def _running_version(port: int) -> str | None:
    """Версия программы, уже работающей на этом порту: «2026-10-13», «старая» (окно есть, версии нет) или None (не наша
    или не отвечает — занята разбором страниц)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=10) as resp:
            return json.loads(resp.read() or b"{}").get("version") or "старая"
    except Exception:  # старые версии не знают /api/version
        pass
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as resp:
            return "старая" if "Одно окно" in resp.read(4000).decode("utf-8", "replace") else None
    except Exception:
        return None


def _our_pids(port: int) -> list[int]:
    """Процессы этой программы (lot_analyzer), которые держат порт: старая версия, даже если не отвечает."""
    import subprocess
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    ours = []
    for pid in {int(x) for x in out.split() if x.strip().isdigit()}:
        if pid == os.getpid():
            continue
        try:
            command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
        except Exception:
            continue
        if "lot_analyzer" in command:
            ours.append(pid)
    return ours


def _stop_running(port: int) -> None:
    """Закрывает уже запущенную программу на порту: новые версии — по /api/shutdown, старые — по номеру процесса."""
    import subprocess
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST", headers={"X-LA": "1"})
        urllib.request.urlopen(req, timeout=3).read()
        return
    except Exception:
        pass
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=5).stdout
        for pid in {int(x) for x in out.split() if x.strip().isdigit()}:
            if pid != os.getpid():
                os.kill(pid, 15)
    except Exception:
        pass


LOGIN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Вход — Lot Analyzer</title><style>body{font-family:-apple-system,system-ui,sans-serif;background:#f4f6fb;margin:0;padding:24px 16px;color:#1d2433}
.card{max-width:360px;margin:40px auto;background:#fff;border-radius:14px;padding:22px;box-shadow:0 2px 12px rgba(0,0,0,.08)}
input{width:100%;box-sizing:border-box;font-size:22px;padding:12px;border:1px solid #c9d1e3;border-radius:10px;letter-spacing:4px;text-align:center}
button{width:100%;margin-top:12px;font-size:18px;padding:12px;border:0;border-radius:10px;background:#1f3864;color:#fff}.err{color:#c0392b;margin-top:10px}</style></head>
<body><div class="card"><h2 style="margin-top:0">Одно окно — с телефона</h2><p>PIN, который вы задали в программе на Mac («📱 Доступ с телефона»).</p>
<form onsubmit="event.preventDefault();go()"><input id="pin" type="password" inputmode="numeric" autocomplete="one-time-code" autofocus><button>Войти</button></form>
<div id="err" class="err"></div></div><script>
async function go(){const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pin:document.getElementById('pin').value})});
 if(r.ok){location.href='/'+location.hash}else{document.getElementById('err').textContent=r.status===429?'Слишком много попыток — подождите 15 минут':'Неверный PIN'}}
</script></body></html>"""


def make_remote_handler(folders: list[Path], costs_path: Path, cache: PageCache):
    """Окно для телефона (адрес Tailscale): то же окно, но с PIN; без настроек и без адресов расширения."""
    base = make_handler(folders, costs_path, cache)

    class Remote(base):
        def _deny(self, status: int = 403) -> None:
            self._send(json.dumps({"ok": False, "error": "это можно только в окне на Mac"}, ensure_ascii=False).encode("utf-8"), status=status)

        def do_GET(self) -> None:
            remote.seen(self.client_address[0])            # запрос с телефона дошёл (окно на Mac это покажет)
            path = urlparse(self.path).path
            if path == "/login":
                if remote.authorized(self.headers.get("Cookie")):          # без PIN (или уже вошли) — сразу окно
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                self._send(LOGIN_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if not remote.authorized(self.headers.get("Cookie")):
                if path.startswith("/api/"):
                    self._send(b'{"ok":false,"error":"login"}', status=401)
                else:
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.end_headers()
                return
            super().do_GET()

        def do_POST(self) -> None:
            remote.seen(self.client_address[0])
            path = urlparse(self.path).path
            if path == "/api/login":
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    pin = json.loads(self.rfile.read(min(length, 4096)) or b"{}").get("pin", "")
                except ValueError:
                    pin = ""
                token = remote.login(pin)
                if not token:
                    self._send(b'{"ok":false}', status=401)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", remote.cookie_header(token))
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            if not remote.authorized(self.headers.get("Cookie")):
                self._send(b'{"ok":false,"error":"login"}', status=401)
                return
            if path not in remote.REMOTE_POST or self.headers.get("X-LA"):
                self._deny()
                return
            super().do_POST()

    return Remote


def window_row(r: dict, costs: dict) -> dict:
    """Машина — для окна (список и ответ на новую ставку)."""
    return {**{k: r.get(k, "") for k in COLUMNS}, "title_trouble": r.get("title_trouble", ""), "tmu": r.get("tmu", ""), "kbb_entered": r.get("kbb_entered", ""), "kbb_url": r.get("kbb_url", ""), "popular": r.get("popular", ""),
            "group": r.get("group", "other"), "profit_at_my_bid_usd": r.get("profit_at_my_bid_usd", ""), "profit_at_my_bid_items": r.get("profit_at_my_bid_items", ""),
            "seen_before": r.get("seen_before", ""), "passed": r.get("passed", ""), "scanned": r.get("scanned", ""),
            "insp_why": inspection.on_list(r), "inspect_off": r.get("inspect_off", ""), "tier": list_tier(r),
            "key_note": vin_features.key_note(r), "camera": vin_features.camera(r), "phone_start": r.get("phone_start", ""),
            "transport_usd": f"{transport_cost(r.get('location', ''), costs):.0f}",
            "kbb_open": kbb_site.browser_url(costs, r.get("year", ""), r.get("make", ""), r.get("model", ""), r.get("odometer_miles", ""))}


def _take_port(port: int, handler, open_browser: bool):
    """Занимает порт программы. Если там уже работает эта же версия — открывает её окно и выходит (None);
    если старая — закрывает её и запускается вместо неё (иначе браузер показывал бы старое окно)."""
    try:
        return ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        pass
    running = _running_version(port)
    address = f"http://127.0.0.1:{port}"
    if running == PROGRAM_VERSION:
        print(f"Программа этой версии ({PROGRAM_VERSION}) уже запущена: {address}")
        if open_browser:
            webbrowser.open(address)
        return None
    if running is None:
        stuck = _our_pids(port)
        if not stuck:
            raise SystemExit(f"Порт {port} занят другой программой — закройте её или запустите с --port 8766")
        # Наша же программа, но не ответила (занята разбором страниц) — раньше новая версия тут сдавалась и закрывалась,
        # а в браузере оставалась старая, занятая, с пустым списком.
        print(f"Старая версия программы не отвечает (занята) — закрываю её и запускаю {PROGRAM_VERSION}…")
        for pid in stuck:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
    else:
        print(f"Уже запущена {'старая версия программы' if running == 'старая' else 'версия ' + running} — закрываю её и запускаю {PROGRAM_VERSION}…")
        _stop_running(port)
    for attempt in range(30):
        time.sleep(0.5)
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), handler)
        except OSError:
            if attempt == 12:                    # не закрылась за 6 с — закрыть принудительно (только нашу программу)
                for pid in _our_pids(port):
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass
            continue
    raise SystemExit("Не удалось закрыть старую версию программы: закройте её окно Терминала (или перезагрузите компьютер) и запустите снова.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lot_analyzer.app", description="«Одно окно»: одна машина — все аукционы.")
    parser.add_argument("--watch", action="append", default=[], help="папка с сохранёнными страницами (по умолчанию «Загрузки» и samples/)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--costs", default=str(DEFAULT_COSTS_PATH))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    folders = [Path(p).expanduser() for p in args.watch]
    if not folders:
        global TIDY
        downloads = Path.home() / "Downloads"
        TIDY = (downloads, downloads / ARCHIVE_NAME)
        folders = [downloads / ARCHIVE_NAME, downloads, Path("samples")]
    # Данные — в постоянной папке (~/LotAnalyzer/data); прежние из старых папок программы копируются сюда один раз.
    from . import paths
    for line in paths.migrate():
        print("перенесено в", paths.DATA_DIR, ":", line)
    page_cache = PageCache()
    server = _take_port(args.port, make_handler(folders, Path(args.costs), page_cache), not args.no_browser)
    if server is None:
        return 0
    from . import prewarm
    prewarm.start(list_pages(find_pages(folders, 168)), page_cache)   # первый разбор страниц — в фоне, на нескольких ядрах
    threading.Thread(target=prune_page_cache, daemon=True).start()   # старые разобранные страницы — с диска
    # Кнопка Start/Stop и камера по VIN (NHTSA) — для машин списка на осмотр, в фоне, раз в 15 минут, только новые VIN.
    vin_features.warm(lambda: inspection.inspection_rows([r for r in search_rows(find_pages(folders, 168), page_cache, load_costs(Path(args.costs)), "")
                                                          if not r.get("passed")]))
    remote.keep_awake()                                       # Mac не засыпает, пока работает программа
    # Доступ с телефона (задан PIN в окне): ещё и адрес Tailscale этого Mac — только ваши устройства, вход по PIN.
    remote.start(lambda ip: ThreadingHTTPServer((ip, args.port), make_remote_handler(folders, Path(args.costs), page_cache)))
    # Отправка Claude (если включена в окне): новые файлы из «Загрузок» — в ваш закрытый репозиторий GitHub.
    inbox.start(lambda: [p for p in find_pages(folders, 72) if p.parent != Path("samples")]      # + PDF Carfax за 3 дня
                + [p for p in (sorted(carfax.PDF_DIR.glob("*.pdf")) + sorted(carfax.PDF_DIR.glob("vrp_order_page_*.html")) if carfax.PDF_DIR.is_dir() else [])
                   if _mtime(p) > time.time() - 72 * 3600]
                # + ответы агентов (CarGurus, Facebook) из «Загрузок» — открытые объявления, без ваших данных
                + [p for f in folders if Path(f).is_dir() for p in Path(f).iterdir()
                   if p.is_file() and p.suffix.lower() in (".csv", ".txt") and re.search(r"cargurus|fb_market", p.name, re.I)
                   and p.stat().st_mtime > time.time() - 72 * 3600]
                + ([ERRORS_PATH] if ERRORS_PATH.exists() and ERRORS_PATH.stat().st_mtime > time.time() - 72 * 3600 else [])   # журнал ошибок
                + ([resale.PATH] if resale.PATH.exists() and resale.PATH.stat().st_mtime > time.time() - 72 * 3600 else [])   # перепродажи (сверка)
                + ([followup.PATH] if followup.PATH.exists() and followup.PATH.stat().st_mtime > time.time() - 72 * 3600 else [])   # повторный Carfax
                # + полные отчёты Carfax (data/carfax/text) — копия в вашем закрытом репозитории
                + [p for p in (sorted(carfax.TEXT_DIR.glob("*.txt.gz")) if carfax.TEXT_DIR.is_dir() else []) if p.stat().st_mtime > time.time() - 72 * 3600])
    address = f"http://127.0.0.1:{args.port}"
    print(f"Одно окно: {address}   (папки: {', '.join(map(str, folders))}; остановить — Ctrl+C)")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(address)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


PAGE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Одно окно — аукционы</title>
<style>
:root{--bg:#f6f6f3;--fg:#1c1c1a;--muted:#62625c;--card:#fff;--line:#e2e2dc;--ok:#1f6f43;--okbg:#e3f1e8;--bad:#9b2c2c;--badbg:#f8e3e3;--mid:#8a6d00;--midbg:#fbf1d0;--acc:#2f5597}
@media (prefers-color-scheme:dark){:root{--bg:#151514;--fg:#ececea;--muted:#a2a29c;--card:#1f1f1d;--line:#34342f;--ok:#5cc28a;--okbg:#17301f;--bad:#f08b8b;--badbg:#3a1d1d;--mid:#e0c060;--midbg:#352c10;--acc:#7da2e8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1640px;margin:0 auto;padding:16px 8px 40px}b.ceil-off{color:var(--muted)}h1{font-size:22px;margin:0 0 4px}.muted{color:var(--muted);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 10px;margin:12px 0}
form{display:flex;flex-wrap:wrap;gap:10px;align-items:end}label{display:flex;flex-direction:column;font-size:12px;color:var(--muted);gap:4px}
input{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);min-width:90px}
tr.flash td{background:rgba(232,168,0,.18);transition:background 1s}.pv{display:block;font-size:12px;line-height:1.25;white-space:normal;max-width:120px;margin-top:3px}.pv b{white-space:nowrap}
.voice{margin:3px 0;padding:3px 6px;border-left:3px solid var(--acc);font-size:12px}
form.top{gap:8px}form.top input{padding:7px 8px;min-width:0}form.top .w-q{width:130px}form.top .w-y{width:58px}form.top .w-n{width:78px}form.top .w-vin{width:175px;font-variant-numeric:tabular-nums;text-transform:uppercase}form.top .brk{flex-basis:100%;height:0}
.modelbtns{display:flex;flex-wrap:wrap;gap:6px;align-self:end}.modelbtns button{font-weight:700;padding:8px 12px;background:var(--bg);color:var(--acc);border:2px solid var(--acc)}.modelbtns button.on{background:var(--acc);color:#fff}.modelbtns button.gap{margin-left:10px}
input#q{min-width:240px}button,a.btn{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--acc);background:var(--acc);color:#fff;cursor:pointer;text-decoration:none;display:inline-block}
a.btn.sec,button.btn.sec{background:transparent;color:var(--acc)}button.btn.bad{border-color:var(--bad);color:var(--bad)}button.wait{opacity:.6;cursor:progress}a.mmrlink{color:var(--acc);text-decoration:underline dotted}body.busy #rows{opacity:.55;transition:opacity .12s}div.remarks{font-size:12px;margin-top:3px;max-width:420px}div.remarks mark{background:#f6d5d5;color:inherit;padding:0 2px;border-radius:3px}th.sorth{cursor:pointer;text-decoration:underline dotted}.sortbar{display:inline-flex;flex-wrap:wrap;gap:6px;align-items:center;margin-left:12px}#notesstate.bad{color:var(--bad)}.links{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:6px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
.titlebad{display:inline-block;margin:4px 0;padding:4px 9px;border-radius:6px;background:#c0392b;color:#fff;font-weight:800;font-size:13px;letter-spacing:.2px}
.titlebad.withbid{display:block;font-size:15px;padding:7px 11px;box-shadow:0 0 0 3px #ffd400}
@media (prefers-reduced-motion:no-preference){.titlebad.withbid,.notitle-banner{animation:tbpulse 1.1s ease-in-out infinite}}
@keyframes tbpulse{50%{background:#ff1a1a;box-shadow:0 0 0 6px #ffd400}}
.notitle-banner{margin:8px 0;padding:10px 14px;border-radius:10px;background:#c0392b;color:#fff;font-size:15px;box-shadow:0 0 0 3px #ffd400}
.notitle-banner a{color:#fff;font-weight:700}.notitle-banner b{font-size:17px}
tr.titlebid td{background:rgba(192,57,43,.10)}
.vinbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:6px 0;padding:6px 8px;border:1px solid var(--line);border-radius:10px;background:var(--bg)}
.vinbar input{width:260px;max-width:100%;font-family:ui-monospace,Menlo,monospace;text-transform:uppercase;min-width:0}
th{position:sticky;top:0;z-index:3;background:var(--card);font-weight:600;box-shadow:0 1px 0 var(--line)}td.num{text-align:right;white-space:nowrap}.wrap{overflow:auto;max-height:calc(100vh - 24px);overscroll-behavior:contain}
.v-ok{background:var(--okbg);color:var(--ok)}.v-bad{background:var(--badbg);color:var(--bad)}.v-mid{background:var(--midbg);color:var(--mid)}
.pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600}details summary{cursor:pointer;color:var(--muted)}
input.kbb{width:80px;min-width:0;padding:4px 6px;text-align:right}
td.kbbcell,th.kbbcell{width:96px;max-width:96px;white-space:normal;overflow-wrap:anywhere}td.kbbcell .muted{font-size:11px;line-height:1.25}
.tabs{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px}button.tab{background:transparent;color:var(--fg);border:1px solid var(--line);font-weight:600}
button.tab.on{background:var(--acc);border-color:var(--acc);color:#fff}.takenobid-banner{margin:6px 0;padding:8px 12px;border-radius:8px;background:#fff1db;color:#8a4b00;border:1px solid #f5c26b;font-size:13px}.takenobid-banner a{color:#8a4b00}.pill.takenobid{display:inline-block;margin-top:3px;white-space:normal;background:#fff1db;color:#8a4b00;border:1px solid #f5c26b}.tab.warn{border-color:#e09400;color:#9a5a00}.nottake{margin:6px 0;padding:8px 12px;border-radius:8px;background:#fde8e8;color:#8a1c1c;border:1px solid #f3b4b4;font-size:13px}.nottake a{color:#8a1c1c}.tab.bad{border-color:#d33;color:#b11}.pill.nobid{display:inline-block;margin-top:3px;white-space:normal}.bidcalc{margin-top:2px;font-size:11px;line-height:1.3;color:var(--muted);text-align:right;white-space:nowrap}.bidcalc .eq{border-top:1px solid var(--line);color:var(--fg);font-weight:600}td.rate .stars{color:#d99a00;font-size:15px;letter-spacing:1px;white-space:nowrap}.insp{margin-top:4px}.insp button.tab{padding:2px 6px;font-size:11.5px;min-height:0;white-space:nowrap}#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:50;max-width:min(560px,92vw);padding:10px 16px;border-radius:10px;background:var(--fg);color:var(--bg);font-weight:600;box-shadow:0 6px 24px rgba(0,0,0,.25)}#toast.bad{background:#b3261e;color:#fff}.insp button.tab.on{background:var(--okbg);border-color:var(--ok);color:var(--ok);font-weight:600}.goal{margin-top:3px;font-size:12px;font-weight:600;color:var(--ok);white-space:nowrap}.acts{margin-top:4px;white-space:nowrap}.acts button.tab{padding:2px 8px;font-size:12px;margin:0}.acts button.tab.bad{color:var(--bad)}.acts button.mic.on{background:var(--bad);border-color:var(--bad);color:#fff}button.tab .cnt{font-weight:400;opacity:.8;margin-left:4px}.tabnote{flex-basis:100%}#places button.tab{font-weight:500;padding:5px 10px;font-size:13px}label.pickl{flex-direction:row;align-items:center;gap:6px;margin-left:8px;font-size:13px;color:var(--fg)}label.pickl input{min-width:auto;width:18px;height:18px}a.jump{margin-left:10px;padding:4px 12px;font-size:13px}th.w110{min-width:112px}
div.seen{font-size:11px;line-height:1.3;color:var(--mid);text-align:left;white-space:normal;min-width:110px;margin-top:2px}
img.thumb{width:96px;height:72px;object-fit:cover;border-radius:6px;display:block}a.thumbl{position:relative;display:block;width:96px;cursor:pointer;text-decoration:none}a.thumbl:hover img.thumb{outline:3px solid #2f5597;outline-offset:1px}.thumbtag{position:absolute;right:3px;bottom:3px;padding:0 4px;border-radius:4px;background:rgba(0,0,0,.6);color:#fff;font-size:11px;line-height:16px}.thumbhover{display:none;position:absolute;left:0;right:0;bottom:0;padding:3px 0;border-radius:0 0 6px 6px;background:rgba(31,56,100,.9);color:#fff;font-size:12px;font-weight:600;text-align:center}a.thumbl:hover .thumbhover{display:block}a.thumbl:hover .thumbtag{display:none}a.thumbl.nopic{height:72px;box-sizing:border-box;padding-top:18px;border:1px dashed #b7b7b7;border-radius:6px;text-align:center;font-size:12px;line-height:17px;color:#2f5597}a.lotbtn{display:inline-block;margin:3px 0;padding:3px 10px;border:1px solid #2f5597;border-radius:6px;color:#2f5597;font-weight:600;text-decoration:none}a.lotbtn:hover{background:#2f5597;color:#fff}.cmp{font-size:12px;margin:1px 0 3px}.cmp a,.cmp span{display:inline-block;min-width:16px;padding:0 3px;margin-right:2px;text-align:center;border:1px solid #c7d2e6;border-radius:4px;text-decoration:none}.cmp a:hover{background:#2f5597;color:#fff}input.mmr{width:78px;margin-top:3px;font-size:12px}.mktbar{position:fixed;left:50%;bottom:12px;transform:translateX(-50%);z-index:60;max-width:calc(100vw - 32px);box-sizing:border-box;padding:8px 12px;border:1px solid #2f5597;border-radius:10px;background:#eef3fb;color:#1d2b45;box-shadow:0 4px 16px rgba(0,0,0,.18)}button.tab.mkt.on{background:#2f5597;color:#fff;border-color:#2f5597}.filebtn{display:inline-block;margin:4px 0;padding:3px 10px;border:1px solid #2f5597;border-radius:6px;color:#2f5597;font-weight:600;cursor:pointer}.fbpanel{margin:4px 0 8px;padding:8px 10px;border:1px solid var(--line,#ccc);border-radius:8px}.fbpanel textarea{width:100%;box-sizing:border-box;font:12px/1.35 Menlo,Consolas,monospace}.cfx-svc{font-size:12px;margin:2px 0}a.cfxbtn{padding:1px 8px;margin:2px 0 2px 4px;font-size:12px}td.milescell{white-space:normal;width:96px}td.milescell .pill{white-space:normal;display:inline-block;line-height:1.25}
div.result{margin-top:6px;min-width:150px}details.calc{text-align:left;font-weight:400;margin-top:4px}details.calc table{font-size:12px;min-width:300px;margin-top:4px}
details.calc td{padding:2px 4px;border-bottom:1px dotted var(--line);white-space:normal}details.calc td.num{white-space:nowrap}details.calc tr.total td{font-weight:700;border-bottom:none}.cflogin{margin:6px 0;padding:8px 10px;border:1px solid #d33;border-radius:8px;background:#fff1f0;color:#a00}.cflogin button{margin-left:6px}.neg{color:var(--bad)}.pos{color:var(--ok)}button[hidden],.btn[hidden],.tab[hidden]{display:none!important}tr.sep td{background:var(--bg);color:var(--muted);font-weight:700;padding:12px 8px 8px;border-top:3px solid var(--line)}.lowbid{color:#b25e00}.cfx-look{margin-top:3px;font-size:12px;color:#9a3412}
/* Телефон: карточки машин вместо широкой таблицы; кнопки и поля — под палец. */
.remote .maconly,.remote #extstate{display:none!important}
@media (max-width:760px){
 body{font-size:15px}main{padding:6px!important;max-width:none!important}.card{padding:10px!important;margin:8px 0!important}
 h1{font-size:19px;line-height:1.6}h1 .btn,h1 .pill{font-size:12px!important;padding:4px 7px!important}
 .wrap{max-height:none!important;overflow:visible!important}table thead{display:none}
 #rows tr{display:grid;grid-template-columns:1fr 1fr;gap:6px 12px;border:1px solid var(--line);border-radius:14px;margin:12px 0;padding:10px;background:var(--card);box-shadow:0 1px 4px rgba(0,0,0,.06)}
 #rows td{border:0;padding:0;text-align:left!important;white-space:normal!important;min-width:0}
 #rows td:nth-child(1),#rows td:nth-child(2),#rows td:nth-child(10),#rows td:nth-child(11){grid-column:1/3}
 #rows td:nth-child(1) img{width:100%;max-width:none;height:auto;border-radius:10px}
 #rows td:nth-child(n+3)::before{display:block;font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.3px}
 #rows td:nth-child(3)::before{content:"Пробег"}#rows td:nth-child(4)::before{content:"Моя оценка"}#rows td:nth-child(5)::before{content:"Наша ставка"}
 #rows td:nth-child(6)::before{content:"KBB"}#rows td:nth-child(7)::before{content:"Средняя покупка"}#rows td:nth-child(8)::before{content:"Прибыль по средней"}
 #rows td:nth-child(9)::before{content:"Потолок"}#rows td:nth-child(10)::before{content:"Вердикт"}#rows td:nth-child(11)::before{content:"Торги / итог"}
 #rows td[colspan]::before{content:none}#rows tr.sep{border:0;box-shadow:none;background:none;padding:0;margin:18px 0 4px}#rows tr:has(td[colspan]){display:block}
 input.kbb{width:120px!important;font-size:17px!important;padding:8px!important}
 .tab,.btn,button{min-height:36px}.tabs{gap:6px}.sortbar{display:flex;flex-wrap:wrap;gap:6px}
 form label{display:inline-block;margin:4px 6px 4px 0}form input{font-size:16px}
 details.calc table{min-width:0!important}
}.winlevel{margin:6px 0;padding:6px 12px;border-radius:8px;background:#eef4ff;border:1px solid #c9d8f5;font-size:13px}
.scanbtn{font-size:20px;padding:5px 12px;line-height:1.2}
.scansheet{position:fixed;inset:0;background:rgba(10,12,18,.5);z-index:70;display:flex;align-items:flex-end;justify-content:center}
.scansheet[hidden]{display:none}
.scanbox{background:var(--card);color:var(--fg);width:100%;max-width:560px;max-height:94vh;overflow:auto;border-radius:16px 16px 0 0;padding:14px 14px 24px;box-shadow:0 -8px 30px rgba(0,0,0,.3)}
.scanhead{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;font-size:17px}
.scanphoto{display:flex;flex-direction:column;align-items:center;gap:3px;padding:18px 10px;border:2px dashed var(--acc);border-radius:12px;font-size:18px;font-weight:600;color:var(--acc);cursor:pointer;margin-bottom:10px;text-align:center}
button.scanphoto{width:100%;background:var(--card);font:inherit;font-size:18px;font-weight:600}
.scanbox form{display:flex;gap:8px;margin:8px 0;flex-wrap:nowrap}
.scanbox form input{flex:1;font-size:17px;min-width:0}
#scantext{text-transform:uppercase}
.scanpick{display:block;width:100%;text-align:left;margin:6px 0}
.scancar{border:1px solid var(--line);border-radius:12px;padding:10px 12px;margin-top:10px;display:grid;gap:6px}
.scancar .title{font-size:17px;font-weight:700}
.scancar .fix{color:var(--mid)}
.scanacts{display:flex;gap:8px;flex-wrap:wrap;margin-top:4px}
</style></head><body><main>
<h1 id="top">Одно окно <a class="btn sec jump" href="/analytics" target="_blank" title="Своя база: KBB, итоги торгов, за сколько уходят машины на каждой площадке">📊 Наша аналитика</a> <a class="btn sec jump fg" href="/review" target="_blank" title="Разбор торгов: наш прогноз до торгов (KBB, средняя цена покупки, потолок, ставки) против итогов — где ошиблись, что упустили">🔍 Разбор торгов</a> <a class="btn sec jump" href="/day_review" target="_blank" title="Разбор дня торгов — сам, по файлу записи торгов (auction_all_….csv): рынок и недельные тренды, ваши ставки с цепочкой ставок, друзья-дилеры, что ушло дешевле потолка, Carfax 1 владелец / 0 ДТП — и всё это в Excel">📋 Разбор дня</a> <a class="btn sec jump" href="/purchases" target="_blank" title="Машины, которые мы купили (с торгов — сами, остальные — по VIN), и Carfax каждой в PDF — отправлять клиентам">🧾 Мои покупки</a> <a class="btn sec jump maconly" href="/install" target="_blank" title="Установить или обновить закладку «💾 Сохранить для анализа» и расширение">🔖 Закладка</a> <button type="button" class="btn sec jump maconly" id="remotebtn" onclick="$('remotebox').hidden=!$('remotebox').hidden" title="Это же окно на телефоне, когда вы далеко от Mac: через Tailscale, вход по PIN">📱 Доступ с телефона</button> <button type="button" class="btn sec jump maconly" id="inboxbtn" onclick="$('inboxbox').hidden=!$('inboxbox').hidden">📤 Отправка Claude</button> <button type="button" class="btn sec jump maconly" hidden id="vrpbtn" onclick="$('vrpbox').hidden=!$('vrpbox').hidden" title="Логин и пароль vin-reports-pro.com для кнопки «📄 Carfax»: сайт просит войти — расширение входит само">🔑 Вход Carfax</button> <span class="muted" title="Версия программы: если она не совпадает с последней, скачайте программу заново">версия __PROG_V__</span> <span id="extstate" class="pill v-mid" title="Расширение «Lot Analyzer KBB»: ссылки и KBB открываются в фоне, вы остаётесь здесь">расширение: проверяю…</span></h1><div id="remoteline" class="muted" style="margin:4px 0"></div><div id="remotebox" class="card maconly" hidden><b>Доступ с телефона</b> — это же окно на телефоне, когда вы далеко от Mac: все машины, KBB, ставки, «Отбой», список на осмотр, и кнопки «Собрать аукцион», «Взять KBB», «Проверить фото», «Carfax», «Запись торгов» — их выполнит расширение здесь, на Mac.
<ol class="muted" style="margin:6px 0 6px 18px;padding:0"><li>Поставьте Tailscale на Mac (tailscale.com/download) и на телефон (Google Play → Tailscale), войдите в обоих одним аккаунтом. Это закрытая сеть только ваших устройств: в интернет программа не открывается.</li>
<li>Нажмите здесь «Включить доступ с телефона».</li><li>На телефоне откройте адрес ниже в Chrome (или «🖥 Программа на Mac» в приложении «Аукцион: заметки»).</li>
<li>Mac не засыпает, пока работает программа (экран гаснет как обычно). Крышку MacBook без внешнего монитора не закрывайте — тогда он уснёт.</li></ol>
<button type="button" class="btn" id="ron" onclick="remoteOn(true)">Включить доступ с телефона</button> <button type="button" class="tab" id="roff" onclick="remoteOn(false)" hidden>Выключить</button>
<details style="margin-top:8px"><summary class="muted">PIN — по желанию</summary><div class="muted">Без PIN окно открывается на любом вашем устройстве из сети Tailscale (вход в Tailscale — ваш аккаунт). PIN — ещё один замок на случай, если телефон окажется в чужих руках: телефон спросит его один раз.</div>
<form onsubmit="event.preventDefault();saveRemote()"><label>PIN<input id="rpin" type="password" inputmode="numeric" autocomplete="new-password" placeholder="6–12 цифр; пусто — без PIN"></label><button>Сохранить PIN</button></form></details>
<div id="rstate" class="muted" style="margin-top:6px">—</div></div><div id="inboxbox" class="card" hidden><b>Отправка Claude</b> — каждый файл «Сохранить для анализа» сам уходит в ваш <b>закрытый</b> репозиторий GitHub, Claude читает его оттуда.
<div class="muted">В открытый (Public) репозиторий программа не отправляет никогда. Токен хранится только на этом компьютере (~/LotAnalyzer/data/inbox.json).</div>
<form onsubmit="event.preventDefault();saveInbox()" style="margin-top:8px"><label>Репозиторий<input id="inrepo" placeholder="acctradeteam-hub/autodealer-inbox"></label>
<label>Токен GitHub<input id="intoken" type="password" placeholder="github_pat_… (пусто — оставить прежний)"></label>
<label>Включено<input id="inon" type="checkbox" style="min-width:auto;width:20px;height:20px"></label><button>Сохранить</button></form>
<div id="instate" class="muted" style="margin-top:6px">—</div></div>
<div id="vrpbox" class="card" hidden><b>Вход на vin-reports-pro.com (VinTrace)</b> — для кнопки «📄 Carfax»: если сайт попросит войти, расширение само впишет логин и пароль и продолжит заказ.
<div class="muted">Хранится только на этом компьютере (~/LotAnalyzer/data/vrp.json): в чат, в GitHub и в «Отправку Claude» не уходит. Включена проверка кодом из приложения (2FA) — код при входе введёте сами, вход потом держится неделями.</div>
<form onsubmit="event.preventDefault();saveVrp()" style="margin-top:8px"><label>Email<input id="vrpemail" type="email" autocomplete="off" placeholder="email для входа на vin-reports-pro"></label>
<label>Пароль<input id="vrppass" type="password" autocomplete="new-password" placeholder="пусто — оставить прежний"></label><button>Сохранить</button></form>
<div id="vrpstate" class="muted" style="margin-top:6px">—</div></div>
<div class="muted">Одна машина — все аукционы. Файлы из закладки «💾 Сохранить для анализа» подхватываются сами.</div>
<div id="cflogin" class="cflogin" hidden></div><div id="progerr" class="cflogin" hidden></div>
<div class="card"><form id="f" class="top" onsubmit="event.preventDefault();searchNow()">
<label title="Марка и модель («Honda Civic», «camry») — или VIN: целиком или последние 6+ знаков. VIN ищется сразу, как вставили, какие бы фильтры ни стояли; остальное — Enter">Машина или VIN<input id="q" class="w-q" placeholder="Honda Civic или VIN" autofocus autocomplete="off" spellcheck="false"></label><button type="button" class="scanbtn" onclick="scanOpen()" title="Машина на площадке: сфотографировать штрихкод VIN, ввести VIN или номер лота (B54) — машина попадёт в список, KBB и Carfax запросятся сами">📷 Скан</button>
<span id="modelbtns" class="modelbtns"></span>
<label>Год от<input id="y1" class="w-y" inputmode="numeric" placeholder="2013"></label><label>до<input id="y2" class="w-y" inputmode="numeric" placeholder="2016"></label>
<label>Пробег до<input id="miles" class="w-n" inputmode="numeric" placeholder="150000"></label>
<label title="Только машины с KBB Private Party в этих пределах (настоящий KBB, а нет его — прикидка ≈, как в колонке KBB). Enter — показать">KBB от, $<input id="kbb1" class="w-n" inputmode="numeric" placeholder="5000"></label><label title="Только машины с KBB не выше этого (настоящий или прикидка ≈). Enter — показать">KBB до, $<input id="kbb2" class="w-n" inputmode="numeric" placeholder="10500"></label>
<label>Потолок до, $<input id="maxbid" class="w-n" inputmode="numeric" placeholder="любой" title="Машины с потолком выше — не показывать. Пусто — без ограничения"></label>
<label title="Страницы аукционов за 7 дней остаются, пока торги их машин впереди: машина уходит вечером дня своих торгов. Это число — для итогов без даты и страниц KBB">Файлы, ч<input id="hours" class="w-y" inputmode="numeric" value="24"></label>
<button>Показать</button><span class="brk"></span>
<button type="button" onclick="kbbTop()" title="Откроет kbb.com и сам получит KBB Private Party для лучших машин без KBB во всех вкладках: 15 популярных, по 5 электромобилей, пикапов и остальных">KBB: 15 + 5 + 5 + 5 лучших</button><button type="button" onclick="photosRun()" title="У машин CarMax «без фото» вкладка CarMax в фоне сама по очереди откроет карточки лотов (список CarMax пишет «Check back for images» дольше, чем на карточке уже есть фото): фото появились — отметка «нет фото» снимается. Не открывшиеся карточки — перепроверка в конце. Сама — после «Собрать аукцион…» и каждые 3 часа с 8 до 20. Около 5–10 секунд на машину, вкладка закроется сама; ход — в строке под кнопками">📷 Проверить фото</button> <button type="button" onclick="ownersRun()" title="Владельцы из AutoCheck для машин CarMax, что сейчас в списке (с вашими фильтрами — например «Мои ставки»), у которых их ещё не знаем; без фильтров — для лучших машин. Расширение открывает отчёты на фоновой вкладке CarMax, вкладка закроется сама">👤 Владельцы (AutoCheck)</button><button type="button" id="soldbtn" onclick="kbbSold()" title="Своя статистика: KBB для проданных за 14 дней популярных машин и Tesla Model 3 2022–2023 (по VIN из итогов торгов). Цена продажи ÷ KBB — в вашу базу">KBB для проданных</button>
<button type="button" onclick="voicePush()" title="Машины «Списка на осмотр» — на телефон, в приложение «Голосовые заметки» (через ваш закрытый репозиторий). Надиктованное вернётся сюда само">📱 На телефон</button><button type="button" onclick="window.open('/inspection?'+params(),'_blank')" title="Все лоты «Major … Defect» и без фото — одним списком для поездки на аукцион">Список на осмотр</button></form>
<div class="links" id="links"></div>
<div id="notesstate" class="muted" style="margin-top:6px"></div><div id="notesbg" class="muted" style="margin-top:4px"></div>
<details id="soldbox" style="margin-top:8px" ontoggle="if(this.open)loadSoldAll()"><summary id="soldsum">Проданные на торгах (из файлов итогов) — популярные и Tesla Model 3 2022–2023</summary>
<div class="muted" style="margin:6px 0">Машины из файлов итогов торгов в «Загрузках» (например carmax_auction_results … .csv). Каждая стоит здесь 14 дней после торгов: до даты в колонке «В списке до» для неё можно запросить KBB кнопкой «KBB для проданных». Полученный KBB и цена продажи остаются в вашей базе навсегда.</div>
<div class="wrap" style="max-height:420px;overflow:auto"><table><thead><tr><th>Торги</th><th>Аукцион</th><th>Лот</th><th>Машина</th><th>Пробег</th><th>Продана за</th><th>KBB</th><th>Продажа ÷ KBB</th><th>В списке до</th></tr></thead><tbody id="soldrows"><tr><td colspan="9" class="muted">—</td></tr></tbody></table></div></details>
<details style="margin-top:8px"><summary>Свой сохранённый поиск для этой машины</summary>
<form onsubmit="event.preventDefault();saveLink()" style="margin-top:8px"><label>Аукцион<input id="la" placeholder="ACV"></label>
<label>Ссылка из адресной строки<input id="lu" style="min-width:420px" placeholder="https://app.acvauctions.com/marketplace?..."></label><button>Запомнить</button></form></details>
</div>
<div class="card"><div id="places" class="tabs"><input id="picked" type="checkbox" hidden></div><div id="days" class="tabs"></div><div id="auto" class="muted" style="margin:2px 0 4px"></div><div id="joinst" class="muted" style="margin:2px 0 4px"></div><div id="kbbweek" class="muted" style="margin:2px 0 4px"></div><div id="cfauto" class="muted" style="margin:2px 0 4px"></div><div id="fbm" class="muted" style="margin:2px 0 4px"></div><div id="cgm" class="muted" style="margin:2px 0 4px"></div><div id="rsl" class="muted" style="margin:2px 0 4px"></div><div id="fup" class="muted" style="margin:2px 0 4px"></div><div id="flp" class="muted" style="margin:2px 0 4px"></div><div id="mktbar" class="mktbar" hidden></div><div id="fbpanel" class="fbpanel" hidden></div><div id="tabs" class="tabs"></div><div id="filters" class="muted" style="margin:4px 0"></div><div id="stat" class="muted">—</div><form id="vinbar" class="vinbar" onsubmit="event.preventDefault();vinBarGo()" autocomplete="off"><b>🔎 VIN</b><input id="q2" placeholder="VIN или последние 6+ знаков" spellcheck="false" autocomplete="off" title="Поиск по VIN прямо над списком: вставили VIN — машина сразу здесь, ниже. То же, что поле «Машина или VIN» вверху. Клавиша / — сюда"><button>Найти</button><button type="button" id="q2x" class="tab" onclick="vinBarClear()" hidden>✕ весь список</button><span class="muted">клавиша <b>/</b> — сразу сюда</span></form><div class="wrap"><table><thead><tr>
<th>Фото</th><th style="width:290px">Машина</th><th>Пробег</th><th title="Ваша оценка машины на осмотре — из приложения «Аукцион: заметки» (1–5 звёзд), и решение «Беру» / «Не беру»">Моя оценка</th><th title="Ваша ставка (proxy bid): впишите — сохранится, попадёт в заметку на CarMax («MP …»), прибыль при ней — под полем. Ниже — текущая ставка на сайте">Наша ставка</th><th class="kbbcell">KBB</th><th class="w110 sorth" onclick="sortHead()" title="Средняя цена покупки на аукционе: за сколько такая машина обычно уходит на этом аукционе (медиана по итогам торгов). Нажмите — сортировка по ней: от низкой к высокой, ещё раз — наоборот">Средняя покупка<br>на аукционе <span id="sortmark">⇅</span></th><th class="w110 sorth" onclick="sortProfit()" title="Нажмите — сортировка по прибыли при покупке по средней цене: сверху самая большая, одним списком; ещё раз — наоборот">Прибыль при покупке<br>по средней цене <span id="sortmark2">⇅</span></th><th>Потолок</th><th style="width:230px">Вердикт</th><th>Торги / итог</th></tr></thead>
<tbody id="rows"></tbody></table></div></div>
<div class="card muted" id="files"></div>
</main><script>
const $=id=>document.getElementById(id);const money=v=>v?('$'+Number(v).toLocaleString('en-US')):'—';
const signed=v=>(v===''||v==null)?'—':(Number(v)<0?'−$':'$')+Math.abs(Number(v)).toLocaleString('en-US');
/* Из чего прибыль по рынку: каждая статья с суммой — продажа, ремонт, детейлинг, сборы, покупка по рынку… */
function resultsSummary(st){const k=Object.keys(st||{});if(!k.length)return '';
 return '<div><b>История итогов торгов</b> (~/LotAnalyzer/data/auction_results.csv): '+k.map(a=>`${esc(a)} — ${st[a].n} продаж с MMR, цена ÷ MMR ${st[a].median}`+(st[a].enough?' (рынок этой площадки считается по ней)':' (мало для своего рынка, нужно от 20)')).join('; ')+'</div>'}
function profitItems(x){if(!x.calc_profit_items)return '';let items=[];try{items=JSON.parse(x.calc_profit_items)}catch(e){return ''}
 const rows=items.map(([label,v])=>`<tr><td>${esc(label)}</td><td class="num ${v<0?'neg':''}">${signed(v)}</td></tr>`).join('');
 return `<details class="calc"><summary>из чего</summary><table>${rows}<tr class="total"><td>Прибыль при покупке по средней цене</td><td class="num">${signed(x.calc_profit_market_usd)}</td></tr></table></details>`}
/* Итог торгов: за сколько продана и как это соотносится с нашим потолком */
/* Прошедшие торги: за сколько продана — сразу рядом с пометкой «торги прошли». */
function passedPrice(x){if(x.auction_result_price)return `<span class="pill v-ok" title="${esc(x.auction_result||'')}">продана ${money(Number(x.auction_result_price))}</span> `;
 if(x.auction_result)return `<span class="pill v-mid">${esc(x.auction_result.split(' · ')[0])}</span> `;
 return '<span class="pill" title="Положите файл итогов торгов (CarMax / Velocicast CSV) в «Загрузки» — цена появится сама">итога в файлах нет</span> '}
function resultCell(x){if(!x.auction_result)return '';const p=Number(x.auction_result_price),c=Number(x.calc_max_bid_usd);
 const vs=p&&c&&/^(ПРОПУСТИТЬ|НЕВЫГОДНО)/.test(x.calc_verdict||'')?`<div class="muted">потолок ${money(c)} — если бы всё же брали</div>`:p&&c?(c>=p?`<div class="pos">потолок ${money(c)} — выиграли бы</div>`:`<div class="neg">потолок ${money(c)} — ниже на ${money(p-c)}</div>`):'';
 return `<div class="result"><b>${esc(x.auction_result.split(' · ')[0])}</b><div class="muted">${esc(x.auction_result.split(' · ').slice(1).join(' · '))}</div>${vs}</div>`}
/* CR grade Manheim (0–5): 4+ хорошо, 3–4 средне, ниже 3 — много вложений */
const crCls=g=>{const n=parseFloat(g);return isNaN(n)?'':n>=4?'v-ok':n>=3?'v-mid':'v-bad'};
let place='';try{place=localStorage.getItem('la-place')||''}catch(e){}
try{$('picked').checked=localStorage.getItem('la-picked')==='1'}catch(e){}
/* Площадки — можно выбрать одну, две, три …: place = «CarMax Chino|CarMax Oxnard»; пусто — все. */
const placeList=()=>place?place.split('|'):[];
function setPlace(p,keepNear){place=p;if(!keepNear)setNear(false);try{localStorage.setItem('la-place',p)}catch(e){}refresh()}
function togglePlace(p){const l=placeList();setPlace((l.includes(p)?l.filter(x=>x!==p):l.concat([p])).join('|'))}
/* «📍 До 100 миль»: все ближние площадки одним нажатием; выбор держится — придут новые списки (новая неделя,
   новая площадка рядом) — площадки подберутся сами. Нажать площадку или «Все» — обычный выбор. */
let nearOn=false;try{nearOn=localStorage.getItem('la-near')==='1'}catch(e){}
function setNear(on){nearOn=on;try{localStorage.setItem('la-near',on?'1':'')}catch(e){}}
function toggleNear(names){if(nearOn){setPlace('')}else{setNear(true);setPlace(names,true)}}
function nearBtn(d){const n=d.near;if(!n||!n.places||!n.places.length)return '';
 const sum=n.places.reduce((a,[,c])=>a+c,0),list=n.places.map(([p,,m])=>`${p} ~${m} миль`).join(', ');
 return `<button type="button" class="tab${nearOn?' on':''}" data-p="${esc(n.places.map(([p])=>p).join('|'))}" onclick="toggleNear(this.dataset.p)" title="Все площадки в радиусе ${n.radius} миль от ${esc(n.zip)} одним списком (мили — примерно, по дороге): ${esc(list)}. Ещё раз — все площадки. Список — config/costs.json: near_places">📍 До ${n.radius} миль от ${esc(n.zip)} <span class="cnt">${sum}</span></button>`}
function setPicked(on){try{localStorage.setItem('la-picked',on?'1':'')}catch(e){}refresh()}
let showPassed=false;try{showPassed=localStorage.getItem('la-passed')==='1'}catch(e){}
let showMhcsv=false;try{showMhcsv=localStorage.getItem('la-mhcsv')==='1'}catch(e){}
function setMhcsv(on){showMhcsv=on;try{localStorage.setItem('la-mhcsv',on?'1':'')}catch(e){}refresh()}
async function setManheimList(on){$('stat').textContent=on?'⏳ Включаю Manheim: первый раз его выгрузки разбираются дольше…':'⏳ Убираю Manheim из списка…';
 try{await fetch('/api/manheim_list',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on})})}catch(e){}refresh()}
/* Сортировка списка: '' — по выгоде (как раньше), 'market' — средняя цена покупки на аукционе по возрастанию, 'market_desc' — по убыванию. */
let sortBy='';try{sortBy=localStorage.getItem('la-sort')||''}catch(e){}
/* Фильтр «Major-дефекты» (только CarMax): '' — выкл, engine, trans, both — оба сразу, any — любой из двух. */
let defectBy='';try{defectBy=localStorage.getItem('la-defect')||''}catch(e){}
let models=[];try{models=(localStorage.getItem('la-models')||'').split(',').filter(Boolean)}catch(e){}
/* Поле «Машина или VIN»: VIN целиком или хвост 6+ знаков (5+ цифр) — поиск по VIN; иначе — по машине (как на сервере: looks_like_vin). */
const vinOf=s=>{const t=String(s||'').trim().toUpperCase();if(!/^[A-HJ-NPR-Z0-9]{6,17}$/.test(t))return '';return t.length===17||(t.match(/\d/g)||[]).length>=5?t:''};
let onlyHybrid=false;try{onlyHybrid=localStorage.getItem('la-hybrid')==='1'}catch(e){}
function setHybrid(on){onlyHybrid=on;try{localStorage.setItem('la-hybrid',on?'1':'')}catch(e){}drawModels();refresh()}
/* 15.12: по порядку слева — компактные (Civic, Corolla, Mazda 3), средние седаны (Accord, Camry, Mazda 6), кроссоверы (CR-V, RAV4, CX-5), потом Fit. */
const MODEL_NAMES={civic:'Honda Civic',corolla:'Toyota Corolla',mazda3:'Mazda 3',accord:'Honda Accord',camry:'Toyota Camry',mazda6:'Mazda 6',crv:'Honda CR-V',rav4:'Toyota RAV4',cx5:'Mazda CX-5',fit:'Honda Fit'};
const MODEL_GAP=['accord','crv','fit'];   /* с этих кнопок начинается следующая тройка — небольшой отступ */
function drawModels(){const e=$('modelbtns');if(!e)return;e.innerHTML=Object.entries(MODEL_NAMES).map(([m,t])=>`<button type="button" class="${models.includes(m)?'on':''}${MODEL_GAP.includes(m)?' gap':''}" onclick="toggleModel('${m}')" title="Только ${t}; можно нажать несколько — одним списком; ещё раз — выключить">${t}</button>`).join('')+
 `<button type="button" class="${onlyHybrid?'on':''}" onclick="setHybrid(${!onlyHybrid})" title="Только гибриды и plug-in: Prius, Camry / RAV4 / Accord / CR-V Hybrid, Lexus …h, Insight и т.п. Вместе с кнопкой модели — гибриды этой модели. Ещё раз — все машины">🔋 Гибриды</button>`}
function toggleModel(m){models=models.includes(m)?models.filter(x=>x!==m):models.concat([m]);try{localStorage.setItem('la-models',models.join(','))}catch(e){}drawModels();refresh()}
let saleDay='';try{saleDay=localStorage.getItem('la-day')||''}catch(e){}
function setDay(v){saleDay=v;try{localStorage.setItem('la-day',v)}catch(e){}refresh()}
const MON=['янв','фев','мар','апр','мая','июн','июл','авг','сен','окт','ноя','дек'];
/* Дни торгов — без дат: «Аукцион понедельника», «Аукцион вторника» (другой день — «Аукцион среды» …), плюс «сегодня» / «завтра».
   Прошедших дней в окне нет. later — второй такой же день недели в списке (списки на две недели вперёд): «через неделю». */
const WD_OF=['воскресенья','понедельника','вторника','среды','четверга','пятницы','субботы'];
function dayDate(k){const [m,d]=k.split('-').map(Number);return `${d} ${MON[m-1]}`}
function dayWd(k){const [m,d]=k.split('-').map(Number);const t=new Date();let y=t.getFullYear();if(m<t.getMonth()+1-6)y++;return new Date(y,m-1,d)}
function dayLabel(k,later){const dt=dayWd(k),t=new Date();const diff=Math.round((dt-new Date(t.getFullYear(),t.getMonth(),t.getDate()))/864e5);
 const rel=diff===0?' · сегодня':diff===1?' · завтра':'';
 return 'Аукцион '+WD_OF[dt.getDay()]+(later?' · через неделю':'')+rel}
function drawDays(d){const e=$('days');if(!e)return;const list=d.days||[];
 if(saleDay&&!list.some(([k])=>k===saleDay)){saleDay='';try{localStorage.setItem('la-day','')}catch(x){}}
 e.innerHTML=list.length>1||saleDay?`<span class="muted">День торгов:</span> <button type="button" class="tab${saleDay?'':' on'}" onclick="setDay('')">Все дни</button>`+list.map(([k,n])=>{const later=list.some(([j])=>j<k&&dayWd(j).getDay()===dayWd(k).getDay());
  return `<button type="button" class="tab${k===saleDay?' on':''}" onclick="setDay('${k}')" title="Только машины этих торгов">${dayLabel(k,later)} <span class="cnt">${n}</span></button>`}).join(''):''}
let showRejected=false;try{showRejected=localStorage.getItem('la-rejected')==='1'}catch(e){}
/* «📷 Без фото» — кнопка над списком (галочку в форме убрали 05.12: было два одинаковых переключателя). */
var onlyNoPhoto=false;function setNoPhoto(on){onlyNoPhoto=!!on;refresh()}
var onlyCfClean=false;function setCfClean(on){onlyCfClean=!!on;refresh()}
var onlyTitled=false;try{onlyTitled=localStorage.getItem('la-titled')==='1'}catch(e){}
function setTitled(on){onlyTitled=!!on;try{localStorage.setItem('la-titled',on?'1':'')}catch(e){}refresh()}   // «📄 Только с титулом»: без Title absent
function setRejected(on){showRejected=on;try{localStorage.setItem('la-rejected',on?'1':'')}catch(e){}refresh()}
/* «Моя оценка»: звёзды 1–5 и «Беру» / «Не беру» — с телефона, из приложения «Аукцион: заметки». */
function rateCell(x){const r=Number(x.phone_rating)||0,t=x.phone_take||'',s=x.phone_smog||'',cam=x.phone_camera||'',st=x.phone_start||'';if(!r&&!t&&!s&&!cam&&!st)return '<span class="muted">—</span>';
 return (r?`<div class="stars" title="Оценка на осмотре: ${r} из 5">${'★'.repeat(r)}<span class="muted">${'☆'.repeat(5-r)}</span></div>`:'')+(t?`<span class="pill ${t==='Беру'?'v-ok':'v-bad'}" title="Решение на осмотре (приложение на телефоне)">📱 ${esc(t)}</span>`:'')+
  (s?`<div><span class="pill ${s==='проходит'?'v-ok':'v-bad'}" title="Смог-чек на осмотре">смог ${s==='проходит'?'✓ проходит':'✗ не проходит'}</span></div>`:'')+
  (cam?`<div><span class="pill ${cam==='есть'?'v-ok':'v-bad'}" title="Камера заднего вида — отмечено на осмотре">📷 камера ${cam==='есть'?'есть':'нет'}</span></div>`:'')+
  (st?`<div class="muted" title="Запуск — отмечено на осмотре">запуск: ${st==='кнопка'?'кнопка Start/Stop':'ключ'}</div>`:'')+
  (t==='Не беру'&&x.my_proxy_usd&&!x.passed?`<div class="pill v-bad nobid" title="На осмотре — «Не беру», а ставка стоит: снимите её на CarMax (кнопка «Открыть лот ↗»), потом очистите поле ставки здесь">⚠ ставка ${money(x.my_proxy_usd)} — снять!</div>`:'')+
  (t==='Беру'&&!x.my_proxy_usd&&!x.passed?`<div class="pill takenobid" title="На осмотре — «Беру», а ставки нет: впишите её в поле «ставка» и поставьте на CarMax, иначе машина уйдёт без вас">⚠ Беру — ставки нет!</div>`:'')}
/* Над списком: «Беру» на осмотре, а ставки нет — не забыть поставить до торгов. */
function takeBanner(d){const b=d.take_nobid||[];if(!b.length)return '';
 return `<div class="takenobid-banner"><b>⚠ ${b.length} ${b.length===1?'машина':b.length<5?'машины':'машин'}: на осмотре «Беру», а ставки нет.</b> Поставьте ставку до торгов, иначе машина уйдёт без вас: `+
  b.map(x=>`<a href="${esc(x.url||'#')}" target="_blank" rel="noopener" class="fg" title="${esc(x.sale||'')}">${esc((x.place||'').replace(/^CarMax /,''))} ${esc(x.lot)} ${esc(x.car)}${x.ceiling?' — потолок '+money(x.ceiling):''} ↗</a>`).join(' · ')+
  `. ${onlyTake?'':`<button type="button" class="tab" onclick="setTake(true)">Показать все «Беру»</button>`}</div>`}
/* Над списком: «Не беру» на осмотре, а ставка стоит — список таких машин, чтобы снять ставки на CarMax. */
/* 07.12: нет титула (Title absent) / брендированный титул — ярко в строке; со ставкой — мигает, и баннер над списком. */
function titleBadge(x){const t=x.title_trouble;if(!t)return '';const bid=Number(x.my_proxy_usd)>0;
 const what=t==='нет титула'?'TITLE ABSENT — нет титула на руках':'БРЕНДИРОВАННЫЙ ТИТУЛ (salvage / rebuilt / branded)';
 return `<div class="titlebad${bid?' withbid':''}" title="${t==='нет титула'?'Продать нельзя, пока CarMax не пришлёт титул (в расчёте +35 дней). ':''}Такие машины стоят в самом конце списка">⛔ ${what}${bid?` · ВАША СТАВКА ${money(x.my_proxy_usd)}!`:''}</div>`}
function titleBidBanner(d){const b=d.notitle_bids||[];if(!b.length)return '';
 return `<div class="notitle-banner"><b>⛔ Ставка на машину без титула: ${b.length}</b> — `+
  b.map(x=>`<a href="${esc(x.url||'#')}" target="_blank" rel="noopener" class="fg">${esc((x.place||'').replace(/^CarMax /,''))} ${esc(x.lot)} ${esc(x.car)} — ${money(x.bid)} (${esc(x.why==='нет титула'?'Title absent':'брендированный титул')}) ↗</a>`).join(' · ')+
  `. Без титула машину не продать, пока CarMax его не пришлёт. Не берёте — снимите ставку на CarMax и очистите поле ставки здесь.</div>`}
function notTakeBanner(d){const b=d.nottake_bids||[];if(!b.length)return '';
 return `<div class="nottake"><b>⚠ ${b.length} ${b.length===1?'машина':b.length<5?'машины':'машин'}: на осмотре «Не беру», а ваша ставка стоит.</b> Снимите ставки на CarMax, иначе машина может купиться: `+
  b.map(x=>`<a href="${esc(x.url||'#')}" target="_blank" rel="noopener" class="fg">${esc((x.place||'').replace(/^CarMax /,''))} ${esc(x.lot)} ${esc(x.car)} — ${money(x.bid)} ↗</a>`).join(' · ')+
  `. Потом очистите поле ставки у машины здесь. ${onlyNotTake?'':`<button type="button" class="tab" onclick="setNotTake(true)">Показать все «Не беру»</button>`}</div>`}
/* Под прибылью при ставке — из чего она: «KBB $10,000 / − ставка $6,000 / − сбор CarMax $485 / − смог $40 / − дилер $300 / = $3,175». */
function bidCalc(s){if(!s)return '';const [lhs,res]=String(s).split(' = ');const parts=lhs.split(' − ');
 return `<div class="bidcalc">${parts.map((p,i)=>`<div>${i?'− ':''}${esc(p.replace(/^сбор \S+/,'сбор'))}</div>`).join('')}${res?`<div class="eq">= ${esc(res)}</div>`:''}</div>`}
/* «На осмотр»: кнопка зеленеет сразу (строка меняется на месте), программа сохраняет следом — без пересчёта всех машин. */
function inspTitle(x){const w=x.insp_why;
 if(w==='ставка')return 'Ставка стоит — машина в списке на осмотр и на телефоне всегда. Уберите ставку, тогда можно убрать и с осмотра';
 if(w==='вручную из программы')return `Добавлено вручную ${x.inspect_manual||''} — машина в списке на осмотр и на телефоне. Нажмите, чтобы убрать`;
 return `В списке на осмотр и на телефоне: ${w}. Нажмите, чтобы убрать`}
async function inspectAdd(el,on){const vin=el.dataset.vin,x=lastData&&lastData.rows.find(r=>r.vin===vin);
 if(!on&&x&&x.insp_why==='ставка'){toast('Машина со ставкой — в списке на осмотр всегда. Уберите ставку, тогда можно убрать и с осмотра.',true);return}
 const was=x?{inspect_manual:x.inspect_manual,inspect_off:x.inspect_off,insp_why:x.insp_why}:null,day=new Date().toLocaleDateString('sv');
 if(x){Object.assign(x,on?{inspect_manual:day,inspect_off:'',insp_why:'вручную из программы'}:{inspect_manual:'',inspect_off:day,insp_why:''});render(lastData)}
 else{el.classList.toggle('on',on);el.textContent=on?'✓ На осмотре':'На осмотр'}
 try{const r=await fetch('/api/inspect',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vin,on,car:el.dataset.car||''})});
  const d=await r.json();if(!d.ok)throw new Error('программа не сохранила');setTimeout(refresh,300)}
 catch(e){if(x&&was){Object.assign(x,was);render(lastData)}alert('Не сохранилось: '+e)}}
async function reject(el,on){el.disabled=true;
 try{await fetch('/api/reject',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vin:el.dataset.vin,on,car:el.dataset.car||''})});
  const tr=el.closest('tr');if(tr)tr.style.opacity='.35';setTimeout(refresh,400)}catch(e){el.disabled=false;alert('Не сохранилось: '+e)}}
async function saveNote(vin,text){await fetch('/api/window_note',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vin,text})})}
function noteOf(vin){const x=(lastData&&lastData.rows||[]).find(r=>r.vin===vin);return x&&x.window_note||''}
async function editNote(el){const vin=el.dataset.vin,t=prompt('Заметка к машине (пусто — удалить):',noteOf(vin));if(t===null)return;
 try{await saveNote(vin,t);refresh()}catch(e){alert('Не сохранилось: '+e)}}
/* 🎤 Голос: распознавание речи Chrome (русский) — текст дописывается к заметке машины. */
let rec=null;
function dictate(el){const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
 if(!SR){alert('Голос работает в Chrome: откройте окно программы в Chrome.');return}
 if(rec){rec.stop();return}
 const vin=el.dataset.vin;rec=new SR();rec.lang='ru-RU';rec.continuous=true;rec.interimResults=false;let said=[];
 el.classList.add('on');el.textContent='⏺ говорите…';
 rec.onresult=e=>{for(let i=e.resultIndex;i<e.results.length;i++)if(e.results[i].isFinal)said.push(e.results[i][0].transcript.trim())};
 rec.onerror=e=>{if(e.error==='not-allowed')alert('Chrome не дал доступ к микрофону: разрешите микрофон для 127.0.0.1 (значок 🎤 в адресной строке).')};
 rec.onend=async()=>{rec=null;el.classList.remove('on');el.textContent='🎤';const text=said.join('. ').trim();if(!text)return;
  const old=noteOf(vin);try{await saveNote(vin,old?old+(/[.!?]$/.test(old)?' ':'. ')+text:text);refresh()}catch(e){alert('Не сохранилось: '+e)}};
 rec.start()}
let onlyBuyable=false;try{onlyBuyable=localStorage.getItem('la-buyable')==='1'}catch(e){}
function setBuyable(on){onlyBuyable=on;try{localStorage.setItem('la-buyable',on?'1':'')}catch(e){}refresh()}
let onlyBids=false;try{onlyBids=localStorage.getItem('la-bids')==='1'}catch(e){}
let onlyNotTake=false;try{onlyNotTake=localStorage.getItem('la-nottake')==='1'}catch(e){}
let onlyTake=false;try{onlyTake=localStorage.getItem('la-take')==='1'}catch(e){}
function setNotTake(on){onlyNotTake=on;if(on)onlyTake=false;try{localStorage.setItem('la-nottake',on?'1':'');localStorage.setItem('la-take',onlyTake?'1':'')}catch(e){}refresh()}
function setTake(on){onlyTake=on;if(on)onlyNotTake=false;try{localStorage.setItem('la-take',on?'1':'');localStorage.setItem('la-nottake',onlyNotTake?'1':'')}catch(e){}refresh()}
function setBids(on){onlyBids=on;try{localStorage.setItem('la-bids',on?'1':'')}catch(e){}refresh()}
let onlyArrived=false;try{onlyArrived=localStorage.getItem('la-arrived')==='1'}catch(e){}
function setArrived(on){onlyArrived=on;try{localStorage.setItem('la-arrived',on?'1':'')}catch(e){}refresh()}
let showRemoved=false;try{showRemoved=localStorage.getItem('la-removed')==='1'}catch(e){}
function setRemoved(on){showRemoved=on;try{localStorage.setItem('la-removed',on?'1':'')}catch(e){}refresh()}
let onlyReturned=false;try{onlyReturned=localStorage.getItem('la-returned')==='1'}catch(e){}
function setReturned(on){onlyReturned=on;try{localStorage.setItem('la-returned',on?'1':'')}catch(e){}refresh()}
function setDefect(v){defectBy=v;try{localStorage.setItem('la-defect',v)}catch(e){}refresh()}
function setSort(v){sortBy=v;try{localStorage.setItem('la-sort',v)}catch(e){}refresh()}
function sortHead(){setSort(sortBy==='market'?'market_desc':'market')}
function sortProfit(){setSort(sortBy==='profit'?'profit_asc':'profit')}
/* «По выгоде»: части списка — с подписанной чертой между ними, чтобы было видно, где начинается следующая. */
const TIER_SEP={1:'▼ Ниже — что программа брать не советует: невыгодно, дороже потолка, нет оценки, «ПРОПУСТИТЬ» (рама / кузов …). Тоже по прибыли, сверху — самая большая',
 2:'▼ В самом конце — интересны меньше всего: без титула на руках (Title absent), брендированный титул (salvage / rebuilt / lemon, Title branded) и TMU — пробег не подтверждён (Not actual miles)',3:'▼ Уже проданы'};
function sepRow(x,seen){const t=Number(x.tier||0);if(sortBy||onlyBids||onlyNotTake||!t||seen[t]||vinOf($('q').value))return '';seen[t]=1;
 return `<tr class="sep"><td colspan="11">${TIER_SEP[t]||''}</td></tr>`}
const SORT_NOTE={'':'одним списком по «Прибыль по средней», сверху — самая большая (при равной прибыли, ±$250, выше — с лучшим Carfax); под чертой — что программа брать не советует',kbb:'по KBB Private Party, сверху — самый низкий (настоящий KBB, а нет его — прикидка ≈); без KBB — внизу',kbb_desc:'по KBB Private Party, сверху — самый высокий; без KBB — внизу',carfax:'сверху — лучшая история по Carfax (A — 1 владелец, без ДТП, сервис), при равной — бо́льшая прибыль; без отчёта Carfax — внизу',lane:'по линии и номеру: A/1, A/2 … затем B/1 … — каждая площадка отдельно',market:'сверху — самая низкая средняя цена покупки на аукционе',market_desc:'сверху — самая высокая средняя цена покупки на аукционе',profit:'сверху — самая большая прибыль при покупке по средней цене (одним списком, без деления по вердиктам)',profit_asc:'сверху — самая маленькая прибыль при покупке по средней цене'};
function setPassed(on){showPassed=on;try{localStorage.setItem('la-passed',on?'1':'')}catch(e){}refresh()}
const params=()=>new URLSearchParams({rejected:showRejected?'1':'',place,picked:$('picked').checked?'1':'',passed:showPassed?'1':'',mhcsv:showMhcsv?'1':'',sort:sortBy,defect:defectBy,returned:onlyReturned?'1':'',buyable:onlyBuyable?'1':'',day:saleDay,vin:vinOf($('q').value),hybrid:onlyHybrid?'1':'',removed:showRemoved?'1':'',arrived:onlyArrived?'1':'',bids:onlyBids?'1':'',nottake:onlyNotTake?'1':'',take:onlyTake?'1':'',models:models.join(','),q:vinOf($('q').value)?'':$('q').value,y1:$('y1').value,y2:$('y2').value,miles:$('miles').value,kbb1:$('kbb1').value,kbb2:$('kbb2').value,hours:$('hours').value,maxbid:$('maxbid').value,nophoto:onlyNoPhoto?'1':'',cfclean:onlyCfClean?'1':'',titled:onlyTitled?'1':''});
/* Потолок: у «ПРОПУСТИТЬ» / «НЕВЫГОДНО» — серым (если всё же брать); нет потолка — коротко почему. */
function ceilCell(x){const v=x.calc_verdict||'',off=/^(ПРОПУСТИТЬ|НЕВЫГОДНО)/.test(v);
 if(x.calc_max_bid_usd)return off?`<b class="ceil-off" title="${v.startsWith('ПРОПУСТИТЬ')?'Стоп-фактор в истории — потолок, если всё же брать':'Потолок ниже минимума — машина слишком дешёвая для оборота'}">${money(x.calc_max_bid_usd)}</b>`:`<b>${money(x.calc_max_bid_usd)}</b>`;
 if(!x.sale_estimate_usd)return '<span class="muted" title="Нет ни KBB, ни похожих машин для прикидки — нажмите «получить KBB»">нужен KBB</span>';
 if(v.startsWith('НЕВЫГОДНО'))return '<span class="muted" title="Расходы и цель прибыли больше цены продажи">нет</span>';
 return ''}
/* «РИСК: рама; МОЖНО до $X; …» — в плашке и риск, и что вышло по расчёту. */
const vParts=v=>String(v||'').split(';'),vN=v=>String(v||'').startsWith('РИСК')?2:1;
function vHead(v){return vParts(v).slice(0,vN(v)).map(x=>x.trim()).join(' · ')}
function vRest(v){return vParts(v).slice(vN(v)).join(';')}
function cls(v){if(v.startsWith('РИСК'))return 'v-mid';if(v.startsWith('ПРОДАНА'))return 'v-bad';return v.startsWith('МОЖНО')?(v.includes('вряд ли')?'v-mid':'v-ok'):(v.startsWith('ПРОПУСТИТЬ')||v.startsWith('НЕВЫГОДНО')||v.startsWith('ДОРОЖЕ'))?'v-bad':'v-mid'}
/* Свет лота Manheim: Green — с арбитражем, Yellow — оговорки (читайте объявления), Red — as-is, Blue — титул не на руках. */
const LIGHTS={Green:['🟢','v-ok','Green light: продаётся с гарантией (арбитраж по двигателю, коробке и т.п.)'],Yellow:['🟡','v-mid','Yellow light: есть оговорки — читайте объявления'],Red:['🔴','v-bad','Red light: as-is, претензии после покупки не принимаются'],Blue:['🔵','v-mid','Blue light: титул не на руках у аукциона (придёт позже)']};
function lightPill(v){if(!v)return '';return ' '+v.split(' + ').map(n=>{const l=LIGHTS[n]||['',' ','' ];return `<span class="pill ${l[1]}" title="${esc(l[2])}">${l[0]} ${esc(n)} light</span>`}).join(' ')}
function remarksCell(x){const r=(x.auction_notes||'').trim(),own=(x.site_notes||'').trim();let h='';
 if(r&&!/^no announcements?$/i.test(r))h+=`<div class="remarks" title="Замечания самого аукциона"><b>Замечания ${esc(x.auction)}:</b> ${esc(r).replace(/(not actual miles|true mileage unknown|\bTMU\b)/ig,'<mark>$1</mark>')}</div>`;
 if(own)h+=`<div class="remarks" title="Ваша заметка в Notes на сайте аукциона"><b>Заметка на сайте:</b> ${esc(own).replace(/\n/g,' · ')}</div>`;return h}
function kbbShort(s){s=String(s||'').replace(/^страница KBB: /,'');return s.length>34?s.slice(0,32)+'…':s}
function esc(s){return String(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
/* Показываем только ответ на последний запрос: опоздавший старый (без нового фильтра) не затирает таблицу. */
let refreshNo=0;
/* Вкладки: в каждой — только свои машины, сверху самые выгодные. Выбранная вкладка запоминается. */
const TABS=[['popular','★ Популярные','Corolla, Civic, Civic Hybrid, Camry, Accord, Honda Fit, Mazda3 (с 2012), CR-V, RAV4, CX-5, Mazda6, Highlander, Avalon, Tacoma, Odyssey, Sienna, Prius, Camry / CR-V / RAV4 / Avalon Hybrid, Honda Clarity, Honda Insight, Chevrolet Volt, все Lexus, Model 3 2022 SR'],
 ['ev','⚡ Электромобили','без смог-теста'],['truck','🛻 Пикапы','F-150, Silverado, Sierra, Ram, Tacoma, Tundra, Colorado, Frontier, Ranger, Ridgeline, Gladiator, Maverick …'],['other','Остальные','все прочие марки и модели']];
let tab='popular',lastData=null;try{tab=localStorage.getItem('la-tab')||'popular'}catch(e){}
function setTab(g){tab=g;try{localStorage.setItem('la-tab',g)}catch(e){}if(lastData)render(lastData);window.scrollTo({top:$('tabs').getBoundingClientRect().top+window.scrollY-10})}
/* Один пересчёт за раз: пока идёт KBB-автопилот, файлы приходят каждые 2–3 с — новые запросы не обгоняют
   и не отменяют текущий (раньше окно выбрасывало каждый ответ как устаревший и ничего не показывало). */
/* Список долго не приходит (программа разбирает сохранённые страницы — после установки или когда пришло сразу много)
   — показываем ход, а не пустое окно. */
let loadTimer=null,loadOn=false;
async function loadStatus(){try{const s=await (await fetch('/api/load_status')).json();if(!loadOn)return;   // список уже пришёл — строку не трогаем
 if(s.pending>0)$('stat').textContent=`⏳ Разбираю сохранённые страницы аукционов и KBB: осталось ${s.pending} из ${s.total}${s.parsing?' (сейчас: '+s.parsing+')':''}. Каждая страница разбирается один раз — следующие запуски и новые версии откроются за секунды.`;
 else $('stat').textContent='⏳ Считаю список…'}catch(e){}}
function loadWatch(on){loadOn=on;clearTimeout(loadTimer);loadTimer=null;if(on){const tick=()=>{loadStatus();loadTimer=setTimeout(tick,2000)};loadTimer=setTimeout(tick,2500)}}
let refreshCtl=null;
/* Новый файл в «Загрузках» (KBB-автопилот сохраняет страницу каждые 2–3 с), а список ещё считается — не отменяем пересчёт,
   а досчитываем и сразу считаем ещё раз. 30.11: после выгрузок Manheim (10 тыс. машин) пересчёт стал дольше 4 с, каждый новый
   файл KBB отменял его — и окно не показывало список вовсе. Действия в окне (фильтры, поиск) — как раньше, сразу. */
let refreshAgain=false;
async function refresh(watch){if(watch===true&&refreshCtl){refreshAgain=true;return}
 if(refreshCtl)refreshCtl.abort();const ctl=refreshCtl=new AbortController();const my=++refreshNo;loadWatch(true);
 try{const r=await fetch('/api/rows?'+params(),{signal:ctl.signal});const d=await r.json();
  if(d.error&&!d.rows){$('stat').textContent='⚠ Ошибка программы: '+d.error+' — подробности в data/errors.log (уходят Claude при «Отправке Claude»)';return}
  if(my===refreshNo){lastData=d;render(d);listJumpNow()}}catch(e){if(e&&e.name==='AbortError')return;$('stat').textContent='Нет связи с программой: '+e}
 finally{if(my===refreshNo){loadWatch(false);refreshCtl=null;document.body.classList.remove('busy');
  if(refreshAgain){refreshAgain=false;setTimeout(()=>refresh(true),300)}}}}
/* «📄 Carfax» у машины: расширение откроет отчёт на Carfax Online (carfaxonline.com/vhr/<VIN>) с вашим входом в Chrome
   на Mac, текст отчёта придёт в программу сам. Ход (открывается, нужен вход, получен, не вышло) — под машиной. */
let CF={};
function carfaxOrder(b){const vin=b.dataset.vin;
 if(!hasExt()){toast('Нужно расширение «Lot Analyzer KBB» '+EXT_V+': chrome://extensions → ⟳, затем обновите это окно.',true);return}
 // Заказ — сразу по нажатию, без окна подтверждения. Спрашиваем только повторный заказ: Carfax по машине уже есть, а отчёт платный.
 if(b.dataset.again&&!confirm(`Carfax по ${b.dataset.car} уже есть. Открыть отчёт заново?`))return;
 window.postMessage({source:'lot-analyzer',type:'carfax-order',vin},'*');CF[vin]={status:'sent',at:Date.now()/1000};b.textContent='⏳ Carfax…';b.disabled=true;
 toast(CF_LOGIN?`🔒 Carfax просит вход: ${b.dataset.car} — в очереди, откроется, когда войдёте на Carfax Online`:`📄 Carfax заказан: ${b.dataset.car} — отчёт придёт сюда сам`,CF_LOGIN)}
/* Короткое сообщение внизу окна программы — само исчезает, нажимать ничего не нужно. */
function toast(text,bad){let e=$('toast');if(!e){e=document.createElement('div');e.id='toast';document.body.appendChild(e)}
 e.textContent=text;e.className=bad?'bad':'';e.hidden=false;clearTimeout(e._t);e._t=setTimeout(()=>{e.hidden=true},5000)}
const CF_TEXT={sent:'⏳ Carfax: открываю Carfax Online…',opened:'⏳ Carfax: отчёт открывается на Carfax Online…',login:'⚠ Carfax: нужен вход на Carfax Online — отчёт откроется сам, когда войдёте',
 queued:'⏳ Carfax: в очереди — откроется после текущего отчёта',wait:'⏳ Carfax: ждёт вашего входа на Carfax Online — откроется сам',
 ordered:'⏳ Carfax: жду отчёт',manual:'⚠ Carfax: откройте отчёт на Carfax Online сами — он придёт сюда',
 error:'⚠ Carfax не получен',done:'✓ Carfax получен'};
function cfStatus(x){const s=CF[x.vin];if(!s||Date.now()/1000-s.at>3600||(s.status==='done'&&x.carfax))return'';
 return `<div class="${/^(login|manual|error)$/.test(s.status)?'neg':'muted'}">${esc(CF_TEXT[s.status]||s.status)}${s.note?': '+esc(s.note):''}</div>`}
function render(d){if(d.version&&d.version!=='__PROG_V__'){location.reload();return}
 {const e=$('progerr');if(e){const list=d.errors||[];e.hidden=!list.length;e.innerHTML=list.length?`⚠ <b>Часть расчёта не сработала</b> — программа работает дальше без неё: ${list.map(esc).join(' · ')}. Подробности — в data/errors.log (уходит Claude при «Отправке Claude»).`:''}}if(d.carfax_status){for(const k in d.carfax_status)if(!CF[k]||CF[k].at<=d.carfax_status[k].at)CF[k]=d.carfax_status[k]}shown=d.rows;drawDays(d);drawKbbWeek(d);drawCarfaxAuto(d);drawFb(d);drawMkt();drawResale(d);drawFollowup(d);drawFlip(d);setTimeout(showFilters,0);const gt=d.group_total||{};if($('sortmark'))$('sortmark').textContent=sortBy==='market'?'↑':sortBy==='market_desc'?'↓':'⇅';if($('sortmark2'))$('sortmark2').textContent=sortBy==='profit'?'↓':sortBy==='profit_asc'?'↑':'⇅';
if(nearOn&&d.near){const want=(d.near.places||[]).map(([p])=>p).join('|');if(want&&want!==place){setPlace(want,true);return}}
{const have=new Set((d.places||[]).map(([p])=>p)),keep=placeList().filter(p=>have.has(p));if(place&&have.size&&keep.join('|')!==place){setPlace(keep.join('|'),nearOn);return}}
$('places').innerHTML=`<span class="muted">Площадка:</span> <button type="button" class="tab${place?'':' on'}" onclick="setPlace('')">Все <span class="cnt">${d.all_count!==undefined?d.all_count:(d.places||[]).reduce((a,[,n])=>a+n,0)}</span></button> `+nearBtn(d)+
 (d.places||[]).map(([p,n])=>`<button type="button" class="tab${placeList().includes(p)?' on':''}" onclick="togglePlace(this.dataset.p)" title="Нажмите ещё площадки — они добавятся в список; нажмите снова — уберётся" data-p="${esc(p)}">${esc(p)} <span class="cnt">${n}</span></button>`).join('')+
 `<label class="pickl" title="Только машины, которые вы отобрали: с KBB (вы его смотрели) или с вашей ставкой"><input id="picked" type="checkbox" onchange="setPicked(this.checked)"${$('picked')&&$('picked').checked?' checked':''}> только отобранные (KBB или ставка)</label>`+
 `<label class="pickl" title="Архив: машины, чьи торги уже прошли (день торгов закончился). Для поиска и отбора они не считаются — поэтому окно быстрое; галочка — показать их с полным расчётом (дольше, 5–10 с). Для аналитики (итоги торгов, доли от KBB, «был раньше», перепродажи) они используются всегда"><input type="checkbox" onchange="setPassed(this.checked)"${showPassed?' checked':''}> 🗄 архив: прошедшие торги (${d.passed_total||0})</label>`+` <label class="pickl" title="Машины Manheim (выгрузки CSV и сохранённые страницы поиска) в общем списке. Выключено — список только CarMax (и ACV / ADESA), программа их даже не считает — так в разы быстрее. Найти машину Manheim по VIN можно всегда. «🔁 Опт на Manheim» (MMR машин CarMax), перепродажи и повторный Carfax выгрузки Manheim читают всегда"><input type="checkbox" onchange="setManheimList(this.checked)"${d.manheim_on?' checked':''}> 🅼 Manheim в общем списке${d.manheim_on?'':' (выкл — только CarMax, быстрее)'}</label>`;
if(!(gt[tab]>0)){const any=TABS.find(([g])=>gt[g]>0);if(any)tab=any[0]}
$('tabs').innerHTML=TABS.map(([g,t])=>`<button type="button" class="tab${g===tab?' on':''}" onclick="setTab('${g}')">${t} <span class="cnt">${gt[g]||0}</span></button>`).join('')+
 (d.kbb_learning&&d.kbb_learning.n?`<div class="muted" style="margin:4px 0" title="Каждая машина, у которой была прикидка, а потом пришёл настоящий KBB, — урок для прикидки">Обучение KBB: уточнено ${d.kbb_learning.n} машин; прикидка ошибалась в среднем на ${d.kbb_learning.abs}% и была ${d.kbb_learning.bias>0?'выше':'ниже'} настоящего KBB на ${Math.abs(d.kbb_learning.bias)}%${d.kbb_learning.factor?` → прикидки теперь × ${d.kbb_learning.factor}`:' (поправка — от 5 уточнённых машин)'}</div>`:'')+

 cmAccessBanner(d)+dayReviewBanner(d)+winLevelBanner(d)+titleBidBanner(d)+notTakeBanner(d)+takeBanner(d)+`<div class="sortbar" style="margin:6px 0"><button type="button" class="tab${onlyNoPhoto?' on':''}" onclick="setNoPhoto(${!onlyNoPhoto})" title="Только машины без фотографий (NO PICTURES / Check back for images): конкурентов меньше — смотреть самому на месте. Ещё раз — все машины">📷 Без фото <span class="cnt">${d.nophoto_total||0}</span></button> <button type="button" class="tab${onlyCfClean?' on':''}" onclick="setCfClean(${!onlyCfClean})" title="Только машины, у которых Carfax уже есть и в нём нет ДТП и повреждений (No accidents or damage reported), рамы, полной гибели и проблем с титулом. Carfax есть у ${d.cfx_total||0} машин этого списка — у остальных история ещё не проверена. Ещё раз — все машины">🛡 Carfax без ДТП <span class="cnt">${d.cfclean_total||0}</span></button> <button type="button" class="tab${onlyTitled?' on':''}" onclick="setTitled(${!onlyTitled})" title="Убрать из списка машины без титула на руках (Title absent / Title delay / No title в замечаниях аукциона): ${d.notitle_total||0} в этом списке${onlyTitled?' — скрыты':''}. Кнопка запоминается. Ещё раз — показать и их">📄 Только с титулом <span class="cnt">${onlyTitled?'скрыто ':'без титула '}${d.notitle_total||0}</span></button> <button type="button" class="tab${onlyBids?' on':''}" onclick="setBids(${!onlyBids})" title="Только машины, на которые вы поставили ставку (MP в заметке или ставка в окне), сверху — самая большая прибыль при вашей ставке">💰 Мои ставки <span class="cnt">${d.bids_total||0}</span></button> <button type="button" class="tab" onclick="window.open('/bids_market','_blank')" title="По машинам с вашей ставкой: сколько таких продаётся рядом на Facebook и CarGurus, почём, сколько висят, где окажется ваша цена, сколько дней продавать. Задания Muse по ставкам — сами, через 15 минут после последней ставки">📊 Рынок по ставкам</button> <button type="button" class="tab${onlyNotTake?' on':''}${(d.nottake_bids||[]).length?' bad':''}" onclick="setNotTake(${!onlyNotTake})" title="Машины, на которых вы на осмотре нажали «Не беру» в приложении на телефоне. Сверху — где ваша ставка ещё стоит: снимите её на CarMax, чтобы машина не купилась случайно">📱 Не беру <span class="cnt">${d.nottake_total||0}</span>${(d.nottake_bids||[]).length?` · ⚠ со ставкой ${d.nottake_bids.length}`:''}</button> <button type="button" class="tab${onlyTake?' on':''}${(d.take_nobid||[]).length?' warn':''}" onclick="setTake(${!onlyTake})" title="Машины, на которых вы на осмотре нажали «Беру» в приложении на телефоне. Сверху — где ставки ещё нет: поставьте её до торгов">📱 Беру <span class="cnt">${d.take_total||0}</span>${(d.take_nobid||[]).length?` · ⚠ без ставки ${d.take_nobid.length}`:''}</button> <button type="button" class="tab${showRejected?' on':''}" onclick="setRejected(${!showRejected})" title="Машины, на которые вы нажали «🚫 Отбой» после просмотра лота: в общем списке их нет. Нажмите — покажу только их (там же «↩ вернуть»)">🚫 Отбой <span class="cnt">${d.rejected_total||0}</span></button> <button type="button" class="tab${onlyBuyable?' on':''}" onclick="setBuyable(${!onlyBuyable})" title="Только машины, где наш потолок не ниже средней цены покупки на аукционе: их реально купить. Если средняя выше потолка — такую машину почти всегда забирают дороже, осмотр на неё обычно впустую">✅ Реально купить <span class="cnt">${d.buyable_total||0}</span></button> <button type="button" class="tab${onlyArrived?' on':''}" onclick="setArrived(${!onlyArrived})" title="Машины, у которых при прошлом сохранении не было фото (Wait Pictures), а на свежей странице фото появились — за последние 7 дней. Пересмотрите их">🖼 Фото появились <span class="cnt">${d.arrived_total||0}</span></button> <button type="button" class="tab${showRemoved?' on':''}" onclick="setRemoved(${!showRemoved})" title="Машины, у которых вы сняли звёздочку на CarMax: в общем списке их нет, чтобы не мешали. Нажмите — покажу только их; ещё раз — обратно к общему списку">☆ Убранные из избранного <span class="cnt">${d.removed_total||0}</span></button> <button type="button" class="tab${onlyReturned?' on':''}" onclick="setReturned(${!onlyReturned})" title="Машины, которые уже продавались на аукционе (по вашей базе итогов) и снова выставлены: покупатель вернул или перепродаёт. Видно, когда, где и за сколько продана в прошлый раз">↩ Вернулись после продажи <span class="cnt">${d.returned_total||0}</span></button></div>`+
 `<div class="sortbar" style="margin:6px 0"><span class="muted" title="Только машины CarMax с такими замечаниями аукциона">Major-дефекты (CarMax):</span> `+[['','выкл'],['engine','двигатель'],['trans','коробка'],['both','двигатель + коробка'],['any','любой из двух'],['none','без дефекта']].map(([v,t])=>`<button type="button" class="tab${defectBy===v?' on':''}" onclick="setDefect('${v}')">${t}</button>`).join('')+`</div>`+
 `<span class="sortbar"><span class="muted">Сортировка:</span> `+[['','по выгоде: сначала то, что можно брать'],['profit','прибыль ↓ (все вместе, и с прикидкой KBB)'],['carfax','⭐ Carfax: лучшая история'],['kbb','KBB ↑ (от дешёвых)'],['kbb_desc','KBB ↓'],['lane','лот: A1, A2, A3 …'],['market','средняя цена покупки ↑ (от дешёвых)'],['market_desc','средняя цена покупки ↓']].map(([v,t])=>`<button type="button" class="tab${sortBy===v?' on':''}" onclick="setSort('${v}')">${t}</button>`).join('')+`</span>`+
 `<div class="muted tabnote">${esc((TABS.find(([g])=>g===tab)||[])[2]||'')} · ${SORT_NOTE[sortBy]||'сверху самые выгодные'}${orderLock&&orderLock.key===listKey()?` · порядок закреплён до ${new Date(orderLock.at+ORDER_MIN*60e3).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'})} — пришедший KBB строки не двигает <button type="button" class="tab" onclick="resort()" title="Расставить машины заново по текущим цифрам">⇅ Пересортировать сейчас</button>`:''}</div>`;
{const order=keepOrder||lockedOrder(d);if(order){const at=new Map(order.map((v,i)=>[v,i]));d.rows=d.rows.slice().sort((a,b)=>(at.has(a.vin)?at.get(a.vin):1e9)-(at.has(b.vin)?at.get(b.vin):1e9));shown=d.rows}
 if(keepOrder)orderLock={key:listKey(),vins:d.rows.map(x=>x.vin),at:orderLock?orderLock.at:Date.now()}}
const seenTier={};$('rows').innerHTML=d.rows.map((x,i)=>x.group!==tab?'':sepRow(x,seenTier)+`<tr data-vin="${esc(x.vin||'')}"${x.title_trouble&&Number(x.my_proxy_usd)>0?' class="titlebid"':''}><td>${x.photo_main_url?`<a class="thumbl" href="${esc(x.lot_url||x.photo_main_url)}" target="_blank" rel="noopener" title="${x.lot_url?'Нажмите на фото — лот откроется в соседней вкладке: все фото, CR, ставка':'Открыть фото'}"><img class="thumb" src="${esc(x.photo_main_url)}" loading="lazy" alt=""><span class="thumbtag">${x.lot_url?'↗ лот':'↗ фото'}</span><span class="thumbhover">${x.lot_url?'Открыть лот ↗':'Открыть фото ↗'}</span></a>`:(x.lot_url?`<a class="thumbl nopic" href="${esc(x.lot_url)}" target="_blank" rel="noopener" title="Открыть лот в соседней вкладке: фото, CR, ставка">${x.no_photos?'нет фото':'фото нет в списке'}<br>открыть лот ↗</a>`:(x.no_photos?'<span class="pill v-mid">нет фото</span>':''))}</td>
<td>${esc([x.year,x.make,x.model,x.trim].join(' '))}${x.exterior_color?` <span class="muted">· ${esc(x.exterior_color)}</span>`:''}${x.inspect?` <span class="pill v-mid">осмотр: ${esc(x.inspect)}</span>`:''}
<div class="muted">${esc(x.vin)} · ${esc(x.auction)} ${esc(x.location)}${x.lot_number?' · лот '+esc(x.lot_number):''}${x.key_note?(x.key_note.startsWith('🔑?')?` <span class="pill" title="${esc(x.key_note)}">🔑? кнопка или ключ</span>`:` <span class="pill v-mid" title="${esc(x.key_note)}">🔑 нужен ключ</span>`):''}${Number(x.transport_usd)>0?` <span class="pill v-mid" title="Дальняя площадка: доставка перевозчиком ${money(x.transport_usd)} уже вычтена из прибыли и потолка. Забираете сами (без доставки): Oceanside, Murrieta, Chino. Суммы — config/costs.json: transport_by_location">🚚 доставка ${money(x.transport_usd)}</span>`:''}</div>${titleBadge(x)}${x.favorite?'<span class="pill v-ok" title="В избранном на CarMax — машина в списке на печать">★ избранное</span> ':''}${x.scanned?`<span class="pill v-ok" title="Отсканировали на площадке (кнопка 📷): машина в списке, KBB и Carfax запрошены сами">📷 скан ${esc(x.scanned)}</span> `:''}${x.voice_notes?`<div class="voice" title="Надиктовано на аукционе (приложение «Голосовые заметки»)">🎤 ${esc(x.voice_notes)}</div>`:''}${x.photo_wait?`<span class="pill v-mid" title="При сохранении списка ${esc(x.photo_wait)} фото не было — ждём: сохраните список позже, программа отметит, когда фото появятся">📷 NO PICTURES — ждём фото</span> `:''}${x.photo_arrived?`<span class="pill v-ok" title="Фото не было, теперь появились — пересмотрите машину">📷 Фото появились ${esc(x.photo_arrived.slice(5).replace('-','/'))}</span> `:''}${x.owners?`<span class="pill ${Number(x.owners)<=1?'v-ok':Number(x.owners)<=2?'v-mid':'v-bad'}" title="AutoCheck: владельцев ${esc(x.owners)}${x.owners_note?' — '+esc(x.owners_note):''}">👤 ${esc(x.owners)} ${Number(x.owners)===1?'владелец':Number(x.owners)<5?'владельца':'владельцев'}</span> `:''}${x.carfax?`<div>${x.carfax_grade?`<span class="pill ${'AB'.includes(x.carfax_grade)?'v-ok':x.carfax_grade==='C'?'v-mid':'v-bad'}" title="Оценка истории по Carfax: ${esc(x.carfax_score)} из 100 (A — 85+, B — 70+, C — 50+, D — ниже). ${esc(x.carfax_score_why)}. Влияет на порядок в списке: при равной прибыли выше — лучший Carfax">Carfax ${esc(x.carfax_grade)} · ${esc(x.carfax_score)}</span> `:''}<span class="pill ${x.carfax_flags?'v-bad':'v-ok'}" title="Carfax${x.carfax_flags?' — настораживает: '+esc(x.carfax_flags):''}">📄 Carfax: ${esc(x.carfax)}</span>${x.carfax_saved?` <a class="lotbtn cfxbtn" href="/carfax/${esc(x.vin)}?mi=${esc(String(x.odometer_miles||'').replace(/\D/g,''))}&car=${encodeURIComponent([x.year,x.make,x.model,x.trim].join(' '))}" target="_blank" rel="noopener" title="Отчёт Carfax, сохранённый в программе: итоги, сервис и календарь ТО, полный текст — на сайт заходить не нужно">Открыть Carfax ↗</a>`:x.carfax_url?` <a href="${esc(x.carfax_url)}" target="_blank" rel="noopener" title="Отчёт Carfax на Carfax Online (пришёл до версии 2026-11-21 — в программе только итоги)">Открыть Carfax ↗</a>`:''}${x.carfax_service?`<div class="cfx-svc ${x.carfax_service_warn?'neg':'muted'}" title="Сервис по Carfax и календарь ТО (config/maintenance.json): что по регламенту пора, а записи нет">🔧 ${esc(x.carfax_service)}</div>`:''}${x.carfax_checks?`<div class="cfx-svc ${x.carfax_checks_bad?'neg':'muted'}" title="Проверки истории по Carfax: пробег (и против аукциона), сколько держали владельцы, перерывы в регистрации, наводнения, перепродажи, отзывные кампании, миль в год">🔎 ${esc(x.carfax_checks)}</div>`:''}${x.carfax_copy?` <a href="/carfax/${esc(x.vin)}/copy" target="_blank" rel="noopener" title="Отчёт в том виде, как на Carfax Online, — копия в программе: входить на Carfax не нужно">Копия с сайта ↗</a>`:''}${x.carfax_pdf?` <a href="${esc(x.carfax_pdf)}" target="_blank" rel="noopener" title="PDF отчёта Carfax — хранится в программе (data/carfax) и в «Загрузки/Lot Analyzer/Carfax»">PDF Carfax ↗</a>`:''}${x.carfax_check?`<div class="cfx-look" title="Повреждения по Carfax — на что смотреть на осмотре (то же — в списке на осмотр и на телефоне)">${x.carfax_check.split('\n').map(p=>'⚠ '+esc(p)).join('<br>')}</div>`:''}</div>`:''}${cfStatus(x)}${x.accidents!==undefined&&x.accidents!==''?`<div><span class="pill ${Number(x.accidents)===0?'v-ok':Number(x.accidents)===1?'v-mid':'v-bad'}" title="AutoCheck: ${esc(x.accidents_note||'')}">💥 ${Number(x.accidents)===0?'без ДТП':esc(x.accidents)+' ДТП'}</span></div>`:''}${x.returned?`<span class="pill v-mid" title="${esc(x.seen_before||'')}">↩ уже продана ${esc(x.returned)}${Number(x.returned_times)>1?' (продавалась '+esc(x.returned_times)+' раза)':''}${x.returned_price&&x.calc_max_bid_usd?' · наш потолок '+money(Number(x.calc_max_bid_usd)):''}</span> `:''}${x.favorite_removed?'<span class="pill v-mid" title="Убрана из избранного на CarMax: в списке на печать её нет, заметку в Notes программа ей больше не пишет">☆ убрана из избранного</span> ':''}${lightPill(x.auction_light)}${x.odometer_brand==='TMU'?'<span class="pill v-bad" title="True Mileage Unknown — пробег не подтверждён (у CarMax — «Not actual miles»): цена продажи заметно ниже, многие покупатели такие не берут">TMU — пробег не подтверждён</span>':''}${remarksCell(x)}${x.condition_grade||x.cr_url?`<div>${x.condition_grade?`<span class="pill ${crCls(x.condition_grade)}" title="Condition grade">CR ${esc(x.condition_grade.split(' ')[0])}</span>`:''}${x.cr_url?` <a class="muted" href="${esc(x.cr_url)}" target="_blank" rel="noopener" title="Condition Report на Manheim: повреждения, фото дефектов, шины">CR ↗</a>`:''}</div>`:''}${x.seen_before&&!x.returned?`<div class="seen" title="${esc(x.seen_before)}">был на торгах: ${x.seen_before.split('; ').length} раз(а) — наведите</div>`:''}${x.vin?`<div class="acts"><button type="button" class="tab mic" data-vin="${esc(x.vin)}" onclick="dictate(this)" title="Надиктовать заметку к машине (что не устроило на фото, дефекты …): нажмите и говорите, текст сам допишется в заметку «🎤». Ещё раз — остановить">🎤</button> <button type="button" class="tab" data-vin="${esc(x.vin)}" onclick="editNote(this)" title="Написать или поправить заметку руками">✏</button> ${x.passed||x.today_done||x.my_proxy_usd?`<button type="button" class="tab" data-vin="${esc(x.vin)}" onclick="boughtIt(this,shownByVin('${esc(x.vin)}'))" title="Мы купили эту машину — в «🧾 Мои покупки»: Carfax придёт сам и сохранится в PDF для клиента">🧾 Купили</button> `:''}<button type="button" class="tab" data-vin="${esc(x.vin)}" data-car="${esc(x.year+' '+x.make+' '+x.model)}" ${x.carfax?'data-again="1" ':''}onclick="carfaxOrder(this)" title="Заказать Carfax на vin-reports-pro.com: расширение само откроет сайт, впишет VIN и закажет отчёт; готовый PDF придёт сюда — с разбором (ДТП, владельцы, штаты, титул) и в расчёте потолка. Отчёт платный">📄 ${x.carfax?'Carfax ещё раз':'Carfax'}</button> <button type="button" class="tab mkt${MKT.includes(x.vin)?' on':''}" data-vin="${esc(x.vin)}" data-car="${esc(x.year+' '+x.make+' '+x.model+(x.odometer_miles?' · '+Math.round(Number(x.odometer_miles)/1000)+'k mi':''))}" onclick="mktToggle(this)" title="Проверить, за сколько такие машины продаются в розницу (Facebook Marketplace, CarGurus): отметьте машины — внизу экрана появится панель «Проверка цен» с кнопками. Ещё раз — снять отметку">${MKT.includes(x.vin)?'🛒 ✓ на проверке цен':'🛒 Рынок'}</button> ${x.rejected?`<button type="button" class="tab" data-vin="${esc(x.vin)}" onclick="reject(this,false)" title="Отбой ${esc(x.rejected)} — вернуть машину в общий список">↩ вернуть</button>`:`<button type="button" class="tab bad" data-vin="${esc(x.vin)}" data-car="${esc(x.year+' '+x.make+' '+x.model)}" onclick="reject(this,true)" title="Посмотрели лот — брать не будем: машина уйдёт из списка, из списка на печать и из автозапроса KBB. Найти её — кнопкой «🚫 Отбой» над списком">🚫 Отбой</button>`}</div>`:''}</td>
<td class="num milescell">${x.odometer_miles?Number(x.odometer_miles).toLocaleString('en-US'):'—'}${x.auto_skip?`<div class="muted" title="${esc(x.auto_skip)}">170k+: KBB и Carfax — вручную</div>`:''}${x.vin?`<div class="insp">${x.insp_why?`<button type="button" class="tab on" data-vin="${esc(x.vin)}" data-car="${esc(x.year+' '+x.make+' '+x.model)}" onclick="inspectAdd(this,false)" title="${esc(inspTitle(x))}">✓ На осмотре</button>`:`<button type="button" class="tab" data-vin="${esc(x.vin)}" data-car="${esc(x.year+' '+x.make+' '+x.model)}" onclick="inspectAdd(this,true)" title="${x.inspect_off?'Убрали с осмотра '+esc(x.inspect_off)+'. ':''}В список на осмотр: посмотрели лот — машину надо осмотреть самому (повреждения, нет фото …). Сразу попадёт в список на осмотр и на телефон, с пометкой «добавлено вручную»">На осмотр</button>`}</div>`:''}${x.high_miles_value?'<div><span class="pill v-ok" title="Пробег 140–180 тыс. миль: на CarMax такие уходят дешевле всего относительно KBB (≈0,74 за октябрь). У Toyota / Honda / Lexus — хороший запас">🛣 большой пробег — дёшево</span></div>':''}</td>
<td class="rate">${rateCell(x)}</td>
<td class="num kbbcell">${x.vin?`<input class="kbb bid" data-vin="${esc(x.vin)}" value="${esc(x.my_proxy_usd)}" placeholder="ставка" inputmode="numeric" title="Ваша ставка (proxy bid). Enter — сохранить и пересчитать" oninput="previewBid(this)" onchange="saveBid(this)"><div class="muted pv" id="pv-${esc(x.vin)}"></div>`:money(x.my_proxy_usd)}${bidShare(x)}${x.profit_at_my_bid_usd?`<div class="muted" title="Прибыль при вашей ставке: ${esc(x.profit_at_my_bid_items||'')}">прибыль <b class="${Number(x.profit_at_my_bid_usd)<0?'neg':'pos'}">${signed(x.profit_at_my_bid_usd)}</b></div>${bidCalc(x.profit_at_my_bid_items)}`:''}${x.current_bid_usd?`<div class="muted">на сайте ${money(x.current_bid_usd)}</div>`:''}${x.auction==='CarMax'&&x.my_proxy_usd&&x.phone_take==='Не беру'&&/vehicledetail\/\d+/.test(x.lot_url||'')?`<div><a class="fg neg" href="${esc(x.lot_url)}" target="_blank" rel="noopener" title="На осмотре — «Не беру»: откройте лот и снимите ставку на CarMax, потом очистите поле ставки здесь">снять ставку на CarMax ↗</a></div>`:''}${x.auction==='CarMax'&&x.my_proxy_usd&&x.phone_take!=='Не беру'&&/vehicledetail\/\d+/.test(x.lot_url||'')?`<div><a class="fg" href="${esc(x.lot_url)}#la-bid=${esc(String(x.my_proxy_usd).replace(/\D/g,''))}" target="_blank" rel="noopener" title="Откроет лот на CarMax и впишет ставку в «Set early bid» (вниз до шага $50). Способ оплаты и «Place bid» — вы сами">поставить на CarMax ↗</a></div>`:''}</td><td class="num kbbcell">${x.vin?`<input class="kbb" data-vin="${esc(x.vin)}" data-miles="${esc(x.odometer_miles)}" data-year="${esc(x.year)}" data-make="${esc(x.make)}" data-model="${esc(x.model)}" data-trim="${esc(x.trim)}" value="${esc(x.kbb_private_party_usd)}" placeholder="KBB PP" inputmode="numeric" title="KBB Private Party, 92620, Good — из приложения. Enter — пересчитать" onchange="saveKbb(this)">`:money(x.kbb_private_party_usd)}
${!x.kbb_private_party_usd&&x.kbb_estimate_usd?`<div class="muted" title="${esc(x.kbb_estimate_source)}">≈ ${money(x.kbb_estimate_usd)} <span class="pill v-mid">предварительно</span></div>`:''}${x.fb_median_usd?`<div class="muted" title="${esc(x.fb_note)} — уже в цене продажи (costs.json: fb_market)">🛒 FB ${money(x.fb_median_usd)} <small>(${esc(x.fb_n)})</small></div>${cmpLinks(x.fb_links)}`:''}${x.cg_median_usd?`<div class="muted" title="${esc(x.cg_note)} — уже в цене продажи (costs.json: cargurus)">🅲 CG ${x.cg_imv_usd?'IMV '+money(x.cg_imv_usd):money(x.cg_median_usd)} <small>(${esc(x.cg_n)}${x.cg_days?', ~'+esc(x.cg_days)+' дн.':''})</small></div>${cmpLinks(x.cg_links)}`:''}${x.vin&&x.auction==='CarMax'?`<div><input class="kbb mmr" data-vin="${esc(x.vin)}" value="${x.mmr_manual?esc(x.mmr_adjusted_usd):''}" placeholder="${x.mmr_adjusted_usd&&!x.mmr_manual?'MMR '+money(x.mmr_adjusted_usd):'MMR'}" inputmode="numeric" title="MMR (Manheim Market Report) — с mmr.manheim.com или из приложения Manheim, Adjusted MMR для этого пробега. Enter — сохранить: идёт в ликвидность и в расчёт" onchange="saveMmr(this)"></div>`:x.mmr_adjusted_usd?`<div class="muted">MMR ${money(x.mmr_adjusted_usd)}</div>`:''}${x.vin&&(x.mmr_est_usd||x.mmr_adjusted_usd)?`<div class="muted mmrline">`+
  (x.mmr_est_usd&&!x.mmr_manual?`<a href="#" class="mmrlink" data-vin="${esc(x.vin)}" data-mi="${esc(x.odometer_miles)}" onclick="mmrOpen(this);return false" title="${esc(x.mmr_est_note)}. Нажмите — откроется Manheim MMR, VIN уже скопирован (вставьте ⌘V); точный MMR — впишите в поле выше">≈ MMR ${money(x.mmr_est_usd)} <small>(${esc(x.mmr_est_n)})</small> ↗</a>`:
   `<a href="#" class="mmrlink" data-vin="${esc(x.vin)}" data-mi="${esc(x.odometer_miles)}" onclick="mmrOpen(this);return false" title="Открыть Manheim MMR, VIN уже скопирован (вставьте ⌘V)">проверить на Manheim MMR ↗</a>`)+
  ` · <a href="/mmr?vin=${esc(x.vin)}" target="_blank" rel="noopener" class="fg" title="По каким машинам из ваших выгрузок Manheim посчитана прикидка, с их MMR и пробегом">как посчитано ↗</a></div>`:''}${x.flip_ceiling_usd?`<div class="muted" title="${esc(x.flip_note)}">🔁 Manheim: до ${money(x.flip_ceiling_usd)}${x.flip_profit_usd?` <b class="${Number(x.flip_profit_usd)>=500?'pos':'neg'}">${Number(x.flip_profit_usd)>=0?'+':'−'}${money(Math.abs(Number(x.flip_profit_usd)))}</b>`:''}</div>`:''}${x.liq?`<div><span class="pill ${x.liq==='высокая'?'v-ok':x.liq==='низкая'?'v-bad':'v-mid'}" title="Ликвидность: ${esc(x.liq_note)}">💧 ${esc(x.liq)}</span></div>`:''}${x.kbb_prelim_usd?`<div class="muted" title="Предварительная цена, которую программа показывала до настоящего KBB. По таким парам она учится: следующие прикидки поправляются">прикидка была ≈ ${money(x.kbb_prelim_usd)} <b class="${Math.abs(Number(x.kbb_prelim_pct))<=10?'pos':'neg'}">${esc(x.kbb_prelim_pct)}%</b></div>`:''}<div class="muted" title="${esc(x.kbb_entered)}">${x.kbb_url?`<a class="muted" href="${esc(x.kbb_url)}" target="_blank" rel="noopener" title="Открыть страницу KBB, откуда взята цена: ${esc(x.kbb_entered)}">${esc(kbbShort(x.kbb_entered))} ↗</a>`:esc(kbbShort(x.kbb_entered))}</div>${(x.vin||x.lot_number)&&x.year&&x.make&&x.odometer_miles?`<div><a class="muted" href="${esc(laUrl([x]))}" onclick="openKbb([shown[${i}]]);return false" title="Откроется kbb.com и сам получит KBB (расширение «Lot Analyzer KBB»; без него — нажмите там закладку «💾 Сохранить для анализа»): комплектация, пробег ${esc(x.odometer_miles)}, 92620, Private Party, Good">${x.kbb_private_party_usd?'обновить ↗':'получить KBB ↗'}</a></div>`:''}</td>

<td class="num" title="Средняя цена покупки на аукционе: за сколько такая машина обычно уходит (Manheim — от MMR, CarMax — от KBB; медиана по итогам торгов)">${money(x.market_estimate_usd)}${x.market_share?`<div class="muted" title="Средняя покупка — доля от ${esc(x.share_base)}: столько обычно платят победители за такую машину">${shareTxt(x.market_share)} ${esc(x.share_base)}</div>`:''}</td>
<td class="num" title="Прибыль, если купить по средней цене покупки на аукционе: продажа − расходы − (средняя цена покупки + сборы аукциона)"><b class="${Number(x.calc_profit_market_usd)<0?'neg':'pos'}">${signed(x.calc_profit_market_usd)}</b>${profitItems(x)}</td>
<td class="num" title="Потолок — предел: выше не ставить, прибыль при нём ≈ 10% от цены продажи (KBB). Ниже — ставка на 15% прибыли: с неё начинать">${ceilCell(x)}${x.calc_profit_usd?`<div class="muted">прибыль ${money(x.calc_profit_usd)}</div>`:''}${x.calc_bid_goal_usd?`<div class="goal" title="Ставка, при которой прибыль ≈ ${esc(x.calc_goal_pct)} от цены продажи (KBB)">${esc(x.calc_goal_pct)}: ${money(x.calc_bid_goal_usd)}</div>`:''}</td>
<td>${x.passed?`<span class="pill v-bad" title="Аукцион этой машины уже прошёл">⏱ ${esc(x.passed)}</span> ${passedPrice(x)}`:''}${x.today_done?`<span class="pill v-mid" title="Торги сегодня — машина в списке до конца дня, для разбора">⏱ торги сегодня прошли</span> ${passedPrice(x)}`:''}<span class="pill ${cls(x.calc_verdict||'')}">${esc(vHead(x.calc_verdict))}</span><div class="muted">${esc(vRest(x.calc_verdict))}</div>
<details><summary>расчёт</summary><div class="muted">${esc(x.calc_breakdown)}<br>${esc(x.needs_review)}</div></details></td><td class="muted">${esc(x.sale_date)}${resultCell(x)}</td></tr>`).join('')||`<tr><td colspan="11" class="muted">${d.vin_search?`По VIN «${esc(d.vin_search)}» машины нет в сохранённых страницах за 30 дней — сохраните страницу аукциона с этой машиной закладкой.`:d.rows.length?'В этой вкладке машин нет.':d.hidden_total?`Машин на торгах ${d.hidden_total}, но все скрыты фильтрами${activeFilters().length?': '+esc(activeFilters().join(' · ')):''}. <button type="button" class="tab on" onclick="resetFilters()">Показать все машины</button>`:'Пока пусто: откройте поиск на аукционах и нажмите закладку на каждой вкладке.'}</td></tr>`;keepOrder=null;setTimeout(afterRender,0);
const n=d.total,ok=d.rows.filter(x=>(x.calc_verdict||'').startsWith('МОЖНО')).length;
const inTab=d.rows.filter(x=>x.group===tab).length;
$('stat').textContent=(searchNote?`🔎 ${searchNote}: найдено ${n} · `:'')+`Всего машин: ${n} · в этой вкладке: ${gt[tab]||0}`+((gt[tab]||0)>inTab?` (показаны первые ${inTab})`:'')+` · «МОЖНО» во всех: ${ok} · ${{market:'по средней цене покупки, от низкой к высокой',market_desc:'по средней цене покупки, от высокой к низкой',profit:'по прибыли, от большой к маленькой',profit_asc:'по прибыли, от маленькой к большой'}[sortBy]||'сверху — больше прибыль при покупке по средней цене'} · обновлено ${new Date().toLocaleTimeString()}`;
$('files').innerHTML=resultsSummary(d.results_stats)+'Файлы ('+esc(d.folders.join(', '))+'): '+(d.files.map(f=>esc(f.time+' '+f.name)+(f.kbb?'':` <b class="${f.cars?'':'neg'}">(машин: ${f.cars||0})</b>`)+(f.note?` <span class="muted">${esc(f.note)}</span>`:'')+(f.old?` <span class="neg">⚠ ${esc(f.old)}</span>`:'')+(f.kbb?`<div class="${f.kbb.includes('⚠')?'v-bad':''}">${esc(f.kbb)}</div>`:'')).join(' · ')||'нет');}
/* Ставка вписана — машина остаётся на своём месте (порядок списка не меняется до смены сортировки или фильтров),
   а окно возвращается к ней и подсвечивает. */
let keepOrder=null,focusVin='';
/* Порядок закреплён: пока тот же список (фильтры, площадка, сортировка, вкладка дня), машины стоят на своих местах —
   пришёл KBB, поменялась прикидка — строка не улетает. Пересортировка — раз в 15 минут сама или кнопкой «⇅ Пересортировать». */
const ORDER_MIN=15;let orderLock=null;
const listKey=()=>{const q=params();q.delete('vin');return q.toString()};
function lockedOrder(d){const key=listKey();
 if(orderLock&&orderLock.key===key&&Date.now()-orderLock.at<ORDER_MIN*60e3)return orderLock.vins;
 orderLock={key,vins:d.rows.map(x=>x.vin),at:Date.now()};return null}
function resort(){orderLock=null;refresh()}
async function saveBid(el){const v=el.value.replace(/[$,\s]/g,'');el.disabled=true;
 keepOrder=shown.map(x=>x.vin);focusVin=el.dataset.vin;
 try{const r=await fetch('/api/bid',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vin:el.dataset.vin,usd:v,was:(shown.find(x=>x.vin===el.dataset.vin)||{}).my_proxy_usd||''})});
  const d=await r.json();
  /* Программа пересчитала только эту машину — меняем её строку сразу, без полного обновления окна. */
  const i=d.row&&lastData?lastData.rows.findIndex(x=>x.vin===d.row.vin):-1;
  if(d.row&&d.row.title_trouble&&d.row.my_proxy_usd)toast(`⛔ Ставка на машину ${d.row.title_trouble==='нет титула'?'БЕЗ ТИТУЛА (Title absent)':'С БРЕНДИРОВАННЫМ ТИТУЛОМ'} — проверьте, точно ли берёте`,true);
  if(d.row&&lastData){const nb=(lastData.notitle_bids||[]).filter(x=>x.vin!==d.row.vin);
   if(d.row.title_trouble&&d.row.my_proxy_usd)nb.push({vin:d.row.vin,car:[d.row.year,d.row.make,d.row.model].filter(Boolean).join(' '),lot:d.row.lot_number,place:(d.row.location||'').replace(/,.*$/,''),bid:d.row.my_proxy_usd,url:d.row.lot_url,why:d.row.title_trouble});
   lastData.notitle_bids=nb}
  if(i>=0){const had=!!lastData.rows[i].my_proxy_usd,now=!!d.row.my_proxy_usd;lastData.rows[i]={...lastData.rows[i],...d.row};
   if(lastData.bids_total!=null)lastData.bids_total+=(now?1:0)-(had?1:0);render(lastData);return}
  await refresh()}catch(e){alert('Не сохранилось: '+e)}}
function afterRender(){if(!focusVin)return;const tr=document.querySelector(`#rows tr[data-vin="${CSS.escape(focusVin)}"]`);focusVin='';
 if(tr){tr.scrollIntoView({block:'center'});tr.classList.add('flash');setTimeout(()=>tr.classList.remove('flash'),2500)}}
/* Пока вписываете цифру — сразу «≈ прибыль при такой цене», без пересчёта и без перестановки списка. */
function previewBid(el){const x=shown.find(r=>r.vin===el.dataset.vin),out=document.getElementById('pv-'+el.dataset.vin);if(!x||!out)return;
 const p=Number(el.value.replace(/[$,\s]/g,'')),pm=Number(x.calc_profit_market_usd),me=Number(x.market_estimate_usd);
 if(!p||!x.calc_profit_market_usd||!me){out.textContent='';return}
 const v=Math.round((pm+me-p)/10)*10,base=Number(x.kbb_private_party_usd||x.kbb_estimate_usd),sh=x.share_base==='KBB'&&base?` · ${shareTxt(p/base)} KBB`:'';
 out.innerHTML=`при $${p.toLocaleString('en-US')}${sh}:<br>прибыль <b class="${v<0?'neg':'pos'}">≈${signed(v)}</b>`}
/* 1 машина, 3 машины, 121 машина, 12 машин. */
function carsWord(n){const a=n%100,b=n%10;return a>=11&&a<=14?'машин':b===1?'машина':b>=2&&b<=4?'машины':'машин'}
/* Доля от KBB: 0.76 → «0,76». */
function shareTxt(v){const n=Number(v);return n?n.toFixed(2).replace('.',','):''}
/* Под ставкой: «= 0,70 KBB · шанс ~25%»; оранжевым — ставка ниже средней покупки (обычно такую машину забирают дороже). */
function bidShare(x){if(!x.my_bid_share)return '';const low=x.market_share&&Number(x.my_bid_share)<Number(x.market_share);
 return `<div class="muted${low?' lowbid':''}" title="Ваша ставка — доля от ${esc(x.share_base)}.${x.market_share?` Средняя покупка — ${shareTxt(x.market_share)} ${esc(x.share_base)}.`:''}${x.my_bid_win_pct?' Шанс — сколько похожих лотов уходило не дороже вашей ставки.':''}${low?' Ставка ниже средней покупки: такие машины обычно забирают дороже.':''}">= ${shareTxt(x.my_bid_share)} ${esc(x.share_base)}${x.my_bid_win_pct?` · шанс ~${x.my_bid_win_pct}%`:''}</div>`}
/* Над списком: за какую долю KBB уходили машины на последних торгах (машины с вашим KBB), сколько ждала программа, ваши MP. */
/* 27.12: нет доступа к CarMax — расширение после первой неудачи больше само туда не ходит (автосбор, заметки, фото, запись торгов). */
function cmAccessBanner(d){const c=d.carmax_access;if(!c||!c.blocked)return '';
 const when=c.at?new Date(Number(c.at)).toLocaleString('ru-RU',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):'';
 return `<div class="winlevel" style="border-color:var(--bad)">🔒 <b>Нет доступа к CarMax</b>${when?' с '+esc(when):''}${c.job?' ('+esc(c.job)+')':''}${c.title||c.why?': '+esc(c.title||c.why):''}. `+
  `Автосбор площадок, заметки фоном, проверка фото и запись торгов <b>остановлены и сами больше не пробуют</b> — окна CarMax не будут появляться. `+
  `Войдите на carmaxauctions.com в Chrome (или дождитесь, когда доступ вернут) и нажмите <button type="button" class="tab" onclick="cmRetry()" title="Снять замок: следующая задача (или кнопка «Собрать») снова попробует CarMax. Не выйдет — замок встанет снова, и снова без повторов">🔄 Попробовать снова</button></div>`}
function cmRetry(){if(REMOTE){fetch('/api/remote_cmd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:'cm-retry'})}).then(()=>toast('Отправлено на Mac: расширение снимет замок в течение 30 секунд'));setTimeout(refresh,35000);return}
 if(!hasExt()){alert('Расширение «Lot Analyzer KBB» не подключено: chrome://extensions → ⟳, потом обновите это окно.');return}
 window.postMessage({source:'lot-analyzer',type:'cm-retry'},'*');toast('Замок снят: CarMax попробуем при следующей задаче');setTimeout(refresh,1500)}
function dayReviewBanner(d){const r=d.day_review;if(!r||!r.day)return '';let seen='';try{seen=localStorage.getItem('la-dr-seen')||''}catch(e){}if(seen>=r.day)return '';
 const day=r.day.slice(5).split('-').reverse().join('.');
 return `<div class="winlevel"><a href="/day_review?day=${esc(r.day)}" target="_blank" onclick="try{localStorage.setItem('la-dr-seen','${esc(r.day)}')}catch(e){};this.parentNode.remove()" title="Файл записи торгов ${esc(r.file||'')}: рынок, ваши ставки с цепочкой ставок, друзья-дилеры, что ушло дешевле потолка, Carfax — страница и Excel">📋 Разбор торгов ${esc(day)} готов — открыть</a></div>`}
function winLevelBanner(d){const w=d.win_level;if(!w||!w.n)return '';const day=String(w.day||'').slice(5).split('-').reverse().join('.');
 const k=Math.round((w.split||10000)/1000);
 return `<div class="winlevel" title="Торги ${esc(day)}: цена продажи ÷ ваш настоящий KBB, медиана по ${w.n} машинам. Дорогие машины уходят ближе к KBB. «Программа ждала» — средняя покупка ÷ KBB у тех же машин до торгов; «ваши MP» — ваши ставки ÷ KBB">📈 Торги ${esc(day)}: победители платили <b>${shareTxt(w.median)} от KBB</b> (${w.n} ${carsWord(w.n)} с вашим KBB`+
  (w.lo&&w.hi?`; KBB до $${k}k — ${shareTxt(w.lo.median)}, от $${k}k — ${shareTxt(w.hi.median)}`:'')+`)`+
  (w.program?` · программа ждала ${shareTxt(w.program.median)}`:'')+(w.mp?` · ваши MP — <b class="${w.mp.median<w.median?'lowbid':''}">${shareTxt(w.mp.median)}</b> (${w.mp.n})`:'')+`</div>`}
/* «KBB на неделю»: с четверга 18:00 до пятницы 9:00 расширение берёт KBB всех кандидатов (популярные без дефектов). */
function drawKbbWeek(d){const e=$('kbbweek'),k=d.kbb_week;if(!e||!k)return;const s=k.status||{};
 const t=x=>x?new Date(x).toLocaleString('ru-RU',{weekday:'short',hour:'2-digit',minute:'2-digit'}):'';
 const now=new Date(),late=now.getDay()===5&&now.getHours()>=9||now.getDay()===6||now.getDay()===0;
 let line=`кандидатов ${k.pool}: KBB есть у <b>${k.have}</b>, осталось <b>${k.left}</b>`+(k.failed?`, <span title="${esc((k.failed_cars||[]).join('; '))}">на KBB не нашлось ${k.failed} — впишите вручную</span>`:'');
 if(s.busy)line+=` · <b>идёт</b>: пачек ${s.batches||0}, спрошено машин ${s.asked||0}`;else if(s.finished)line+=` · готово ${t(s.finished)}`;else if(s.started)line+=` · начато ${t(s.started)}`;
 if(s.note)line+=` — ${esc(s.note)}`;
 if(late&&k.left>0)line+=` · <b class="neg">⚠ к пятнице 9:00 не успели: осталось ${k.left}</b>`;
 e.innerHTML=`🔎 KBB на неделю (чт 18:00 → пт 9:00): ${line} <button type="button" class="tab" onclick="kbbWeekRun()" title="Взять KBB для всех кандидатов сейчас: популярные машины с торгами впереди, без стоп-факторов и Major Engine/Transmission (Civic, Corolla, Accord, Camry, CT 200h — все, и в любой день — сразу, как появились в списках). Вкладка kbb.com в фоне, по 25 машин, закрывается сама">▶ Взять KBB сейчас</button>`}
/* «📄 Carfax сам»: каждой машине с KBB (любым, при любой цене) расширение по очереди открывает отчёт на Carfax Online. */
let CF_LOGIN=false;
function drawCarfaxAuto(d){const e=$('cfauto'),c=d.carfax_auto,L=d.carfax_login||{},b=$('cflogin');CF_LOGIN=!!L.need;
 // Carfax просит вход / код по телефону: заказы на паузе (ни одной новой вкладки), программа работает без Carfax — видно сверху.
 if(b){b.hidden=!L.need;b.innerHTML=L.need?`🔒 <b>Carfax: нужен вход</b> — ${esc(L.note||'')}. Заказы Carfax на паузе, программа работает без Carfax; войдёте — отчёты пойдут сами, по одному (вкладка закрывается сама). <button type="button" onclick="carfaxLogin()">🔑 Открыть Carfax</button>`:''}
 if(!e)return;const login=L.need?'<b class="neg">🔒 пауза: нужен вход на Carfax (см. вверху)</b> · ':'';
 if(!c||!c.kbb){e.innerHTML=L.need?login:'';return}
 let line=`машин с KBB ${c.kbb}: Carfax есть у <b>${c.have}</b>`+(c.left?`, в очереди <b>${c.left}</b>`:'')+(c.failed?`, <span title="${esc((c.failed_cars||[]).join('; '))}">не вышло ${c.failed} — закажите кнопкой «📄 Carfax»</span>`:'');
 if(c.why&&!(c.why==='login'&&L.need))line+=` · <b class="${/^(login|errors)$/.test(c.why)?'neg':''}">${/^(login|errors)$/.test(c.why)?'⚠ ':''}${esc(c.note)}</b>`;
 e.innerHTML=login+`📄 Carfax сам (каждой машине с KBB, по одной, в фоне): ${line} · <a href="/carfax_stats" target="_blank" rel="noopener" title="Влияет ли Carfax на цену продажи на ваших торгах: по оценке A–D, ДТП, владельцам, аренде, сервису">📊 Carfax и цена продажи ↗</a>`}
/* «🔑 Открыть Carfax»: расширение показывает вкладку входа Carfax (или открывает Carfax Online) — войти можете только вы. */
function carfaxLogin(){if(!hasExt()){toast('Войдите на Carfax Online в Chrome на Mac (там, где расширение «Lot Analyzer KBB»).',true);return}
 window.postMessage({source:'lot-analyzer',type:'carfax-login',id:'cfl'+Date.now()},'*')}
/* Объявления: Facebook Marketplace (Muse) и CarGurus (Claude в Chrome) — задание редко и коротко (только группы без свежих
   цен), ответ (CSV) — сюда или файлом в «Загрузки/Lot Analyzer». */
const SRC={fb:{key:'fb_market',title:'🛒 Facebook Marketplace (Muse)',agent:'Muse',task:'📋 Задание для Muse (вручную)',ans:'📥 Ответ Muse',file:'fb_market'},
 cg:{key:'cargurus',title:'🅲 CarGurus',agent:'Muse или Claude в Chrome (CarGurus.com)',task:'📋 Задание для CarGurus',ans:'📥 Ответ CarGurus',file:'cargurus'}};
const TASKS={};
/* «🔁 Опт на Manheim»: MMR у машин CarMax и потолок перепродажи (купить на CarMax → сдать на Manheim); страница /flip. */
function drawFlip(d){const e=$('flp'),f=d.flip;if(!e||!f)return;const rows=(d.rows||[]).filter(x=>x.auction==='CarMax');
 const withMmr=rows.filter(x=>x.flip_mmr_usd).length,good=rows.filter(x=>Number(x.flip_profit_usd)>=500).length;
 const link=` · <a href="/flip" target="_blank" rel="noopener">есть ли смысл ↗</a>`;
 e.innerHTML=f.obs?`🔁 <b>Опт на Manheim:</b> MMR есть у ${withMmr} из ${rows.length} машин CarMax (прикидка по ${Number(f.obs).toLocaleString('ru-RU')} машинам из выгрузок Manheim, ±15%; точный — впишите в поле MMR) · перепродажа на Manheim с прибылью от $500 при средней цене — у ${good}`+link:
  `🔁 Опт на Manheim: для MMR у машин CarMax нужна выгрузка поиска Manheim (CSV) в «Загрузках» — та же, что для «Перепродаж»`+link}
/* «🔎 Повторный Carfax»: машины дилеров из списка через 21 день после CarMax — что с ними стало (страница /followup). */
function drawFollowup(d){const e=$('fup'),f=d.followup;if(!e||!f)return;const who=(f.buyers||[]).map(esc).join(', ');
 const link=` · <a href="/followup" target="_blank" rel="noopener">${f.new?'посмотреть':'открыть'} ↗</a>`;
 if(!f.cars){e.innerHTML=`🔎 Повторный Carfax (${who}): машин этих дилеров пока нет — появятся с итогами торгов, где записан покупатель`+link;return}
 const when=s=>s?new Date(s+'T12:00').toLocaleDateString('ru-RU',{day:'2-digit',month:'2-digit'}):'';
 e.innerHTML=(f.new?`<span class="pill v-ok">🆕 Повторный Carfax: новое — ${f.new}</span> `+((f.latest||[])[0]?`${esc(f.latest[0].car)} (${esc(f.latest[0].buyer)}): <b>${esc(f.latest[0].verdict)}</b> · `:''):'🔎 <b>Повторный Carfax</b> · ')+
  `следим: ${who} · машин ${f.cars}: проверено ${f.done}`+(f.due?`, в очереди сейчас ${f.due}`:'')+(f.later?`, ждут ${f.later} (первые с ${when(f.next)})`:'')+link}
/* «🔁 Перепродажи»: машины с торгов CarMax в выгрузках Manheim — кто купил, где выставил, наценка (страница /resale). */
function drawResale(d){const e=$('rsl'),r=d.resale;if(!e||!r)return;const link=t=>` · <a href="/resale" target="_blank" rel="noopener">${t} ↗</a>`;
 if(r.cars){e.innerHTML=`🔁 <b>Перепродажи:</b> на Manheim нашлось машин с торгов CarMax: ${r.cars}`+(r.by_buyer.length?` (${r.by_buyer.slice(0,4).map(b=>esc(b.buyer)+' — '+b.found).join(', ')})`:'')+
  (r.markup!=null?` · наценка ≈ ${money(r.markup)}`:'')+link('открыть');return}
 e.innerHTML=r.files?`🔁 Перепродажи: в выгрузках Manheim (${r.files}) машин с торгов CarMax пока нет`+link('подробнее'):
  `🔁 Перепродажи: выгрузите поиск Manheim в CSV (кнопка экспорта в результатах поиска) в «Загрузки» — программа сверит VIN с покупками на CarMax`+link('как')}
/* «🛒 Рынок» у машины: отобранные машины (помнит этот браузер) — задание для Muse и CarGurus только по ним. */
let MKT=[],MKT_CAR={};try{MKT=JSON.parse(localStorage.getItem('la-mkt')||'[]');MKT_CAR=JSON.parse(localStorage.getItem('la-mkt-car')||'{}')}catch(e){}
function mktSave(){try{localStorage.setItem('la-mkt',JSON.stringify(MKT));localStorage.setItem('la-mkt-car',JSON.stringify(MKT_CAR))}catch(e){}drawMkt()}
function mktToggle(b){const v=b.dataset.vin;if(MKT.includes(v)){MKT=MKT.filter(x=>x!==v);delete MKT_CAR[v];b.classList.remove('on');b.textContent='🛒 Рынок';toast('Снято с проверки цен: '+(b.dataset.car||v))}
 else{MKT.push(v);MKT_CAR[v]=b.dataset.car;b.classList.add('on');b.textContent='🛒 ✓ на проверке цен';toast(`🛒 ${b.dataset.car||v} — на проверке цен. Панель «Проверка цен» — внизу экрана: «🤖 Facebook — сам» или «🅲 CarGurus»`)}mktSave()}
function mktClear(){MKT=[];MKT_CAR={};document.querySelectorAll('button.mkt.on').forEach(b=>{b.classList.remove('on');b.textContent='🛒 Рынок'});mktSave()}
function drawMkt(){const e=$('mktbar');if(!e)return;e.hidden=!MKT.length;if(!MKT.length){e.innerHTML='';return}
 e.innerHTML=`🛒 <b>Проверка цен продажи</b> (Facebook Marketplace, CarGurus) — отмечено машин: ${MKT.length}: ${MKT.map(v=>esc(MKT_CAR[v]||v)).join(', ')}<br>`+
  `<button type="button" onclick="agentRun('fb',MKT)" title="Автоматически: расширение само вставит задание по этим машинам на muse.ai (Facebook Marketplace), дождётся ответа (5–20 мин) и загрузит цены сюда — ничего копировать не нужно">🤖 Facebook — сам</button> `+
  (cgMuse()?`<button type="button" onclick="agentRun('cg',MKT)" title="Автоматически: расширение отдаст задание CarGurus по этим машинам в Muse (после Facebook, если оно идёт), дождётся таблицы и загрузит цены сюда">🤖 CarGurus — сам (Muse)</button> `:
   `<button type="button" onclick="agentRun('cg',MKT)" title="CarGurus проверяет Claude в Chrome: задание по этим машинам готовится в программе — затем запустите ярлык /cargurus в Claude в Chrome, ответ придёт сюда сам">🅲 CarGurus — подготовить для Claude</button> `)+
  `<span class="muted">вручную:</span> <button type="button" onclick="srcTask('fb',MKT)" title="Показать текст задания — скопировать и вставить в Muse самому; ответ — кнопкой «📥 Ответ Muse»">📋 текст для Muse</button> <button type="button" onclick="srcTask('cg',MKT)" title="Показать текст задания для CarGurus — скопировать самому">📋 текст для CarGurus</button> `+
  `<button type="button" onclick="mktClear()" title="Снять отметку «🛒» со всех машин — панель закроется">✕ Снять все отметки</button>`}
let AGENTS={};const cgMuse=()=>((AGENTS.cg||{}).via||'muse')!=='claude';   // CarGurus через Muse (с 05.12) или через Claude в Chrome
function drawFb(d){AGENTS=d.agents||{};for(const s of ['fb','cg']){const e=$(s+'m'),f=d[SRC[s].key];if(!e||!f)continue;
 const last=f.last_answer?new Date(f.last_answer*1000).toLocaleDateString('ru-RU',{day:'2-digit',month:'2-digit'}):'';
 e.innerHTML=`${SRC[s].title}: ${f.listings?`объявлений ${f.listings}${last?', последний ответ '+last:''}`:'цен пока нет'}`+
  (f.due?` · <b>пора обновить групп: ${f.due}</b> <button type="button" onclick="srcTask('${s}')">${SRC[s].task}</button>`:' · свежие')+
  ` <button type="button" onclick="srcAnswerOpen('${s}')">${SRC[s].ans}</button>`+agentBlock(s,(d.agents||{})[s]||{})}}
/* «🤖 сам»: Muse — расширение само вставит задание на muse.ai, дождётся таблицы и загрузит её; CarGurus — ярлык Claude в Chrome
   открывает страницу программы /agent/cg (задание + поле ответа). */
function agentState(s,A){const viaClaude=s==='cg'&&A.via==='claude';const who=s==='fb'?'Muse':viaClaude?'Claude в Chrome':'Muse (CarGurus)';const j=A.job,l=A.last;
 const tm=t=>t?new Date(t*1000).toLocaleString('ru-RU',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}):'';
 if(j){const what=j.kind==='bids'?`по вашим ставкам: машин ${j.cars}`:j.cars?`по ${j.cars} отмеченным машинам`:`групп: ${j.groups}`;
  if(viaClaude)return ` · 🤖 <b>задание для ${who} готово</b> (${what}) — запустите ярлык /cargurus в Claude в Chrome`;
  return ` · 🤖 <b>${who}: ${j.state==='queued'?'задание ждёт расширение (до минуты)':j.state==='taken'?'открываю muse.ai…':'отправлено, жду таблицу (обычно 5–20 мин)'}</b> (${what})`}
 if(l)return ` · ${l.state==='done'?'✅':'⚠'} ${who} ${tm(l.at)}: ${esc(l.note||'')}`;return ''}
function agentBlock(s,A){if(s==='cg'&&A.via!=='claude')return ` · <button type="button" onclick="agentRun('cg')" title="Пробуем (05.12): расширение отдаст задание CarGurus в Muse так же, как Facebook — после Facebook, по одному заданию за раз; дождётся таблицы и загрузит её сюда">🤖 CarGurus — сам (Muse)</button>`+
  ` <label class="muted" style="display:inline-flex;flex-direction:row;align-items:center;gap:4px" title="Раз в день после ${A.hour||19}:00 — если есть группы без свежих цен CarGurus"><input type="checkbox" style="min-width:0" ${A.auto?'checked':''} onchange="agentAuto('cg',this.checked)"> авто раз в день</label>`+
  ` <button type="button" class="tab" onclick="agentVia('claude')" title="Если Muse не умеет CarGurus (ответ без таблицы или не те цены) — CarGurus будет делать Claude в Chrome по ярлыку">↪ через Claude в Chrome</button>`+agentState(s,A);
 if(s==='fb')return ` · <button type="button" onclick="agentRun('fb')" title="Автоматически: расширение само откроет muse.ai, вставит задание (все группы без свежих цен), дождётся таблицы и загрузит её сюда. «📋 Задание для Muse» — то же задание текстом, чтобы вставить вручную">🤖 Muse — сам (авто)</button>`+
  ` <label class="muted" style="display:inline-flex;flex-direction:row;align-items:center;gap:4px" title="Раз в день после ${A.hour||19}:00 — если есть группы без свежих цен (то же правило, что у задания: не чаще раза в 14 дней на группу)"><input type="checkbox" style="min-width:0" ${A.auto?'checked':''} onchange="agentAuto('fb',this.checked)"> авто раз в день</label>`+agentState(s,A);
 return ` · <button type="button" onclick="agentHelp()" title="Claude в Chrome по расписанию сам берёт задание со страницы программы и загружает ответ">🤖 CarGurus сам — настроить</button>`+
  ` <button type="button" class="tab" onclick="agentVia('muse')" title="CarGurus снова через Muse (расширение, как Facebook)">↪ через Muse</button>`+agentState(s,A)}
async function agentVia(v){await fetch('/api/agent_auto',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src:'cg',via:v})});refresh()}
async function agentRun(s,vins){let d={};try{const r=await fetch('/api/agent_run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src:s,vins:vins||[]})});d=await r.json()}catch(e){d={note:'нет связи с программой'}}
 if(d.ok){window.postMessage({source:'lot-analyzer',type:'agent-tick',id:String(Date.now())},'*');if(s==='cg'&&!cgMuse())agentHelp(true)}
 else{const p=$('fbpanel');p.hidden=false;p.innerHTML=`🤖 ${esc(d.note||'не вышло')} <button type="button" onclick="$('fbpanel').hidden=true">Закрыть</button>`;p.scrollIntoView({behavior:'smooth',block:'start'})}
 refresh()}
async function agentAuto(s,on){await fetch('/api/agent_auto',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src:s,on})});refresh()}
const CG_SHORTCUT='Open http://127.0.0.1:8765/agent/cg in a new tab and follow the instructions on that page. Use CarGurus.com only to look at listings: do not contact dealers, do not fill forms or buy anything there, do not share any personal info. When done, paste the CSV into the answer box on that page and press "Load answer". If the page says there is nothing to do, stop.';
function agentHelp(ready){const p=$('fbpanel');p.hidden=false;
 p.innerHTML=(ready?'<b>🤖 Задание для CarGurus готово.</b> Запустите в Claude в Chrome ярлык <b>/cargurus</b> — Claude сам возьмёт задание и загрузит ответ сюда.<br><br>':'')+
  '<b>CarGurus сам — настройка один раз:</b> откройте Claude в Chrome → создайте ярлык (shortcut) с именем <b>cargurus</b> и текстом ниже → значок часов — расписание, например каждый день в 20:00 (Mac не спит, Chrome открыт). '+
  'Claude откроет страницу программы <a href="/agent/cg" target="_blank">/agent/cg</a>, сделает задание на CarGurus и сам вставит ответ. Если спрашивать нечего — сразу закончит (лимит не тратится). '+
  'Отметили машины «🛒 Рынок» → «🤖 CarGurus сам» → запустите ярлык /cargurus.<br>'+
  `<textarea id="fbtext" rows="5" readonly>${esc(CG_SHORTCUT)}</textarea><br><button type="button" onclick="agentCopy()">📋 Скопировать текст ярлыка</button> <button type="button" onclick="$('fbpanel').hidden=true">Закрыть</button> <span id="fbst" class="muted"></span>`;
 setTimeout(()=>{try{p.scrollIntoView({behavior:'smooth',block:'start'})}catch(e){}},0)}
async function agentCopy(){const t=$('fbtext');t.select();let ok=false;try{await navigator.clipboard.writeText(t.value);ok=true}catch(e){try{ok=document.execCommand('copy')}catch(e2){}}
 $('fbst').textContent=ok?'Скопировано.':'Выделите текст и скопируйте (⌘C).'}
async function srcTask(s,vins){const r=await fetch(`/api/${s}_task`+(vins&&vins.length?`?vins=${vins.join(',')}`:''));const t=TASKS[s]=await r.json();const p=$('fbpanel');p.hidden=false;
 setTimeout(()=>{try{p.scrollIntoView({behavior:'smooth',block:'start'})}catch(e){}},0);
 if(!t.text){p.innerHTML=vins&&vins.length?'Выбранных машин нет в текущем списке (торги прошли или скрыты фильтром) — снимите отметку ✕ и выберите заново.':'Все группы свежие — задание не нужно. <button type="button" onclick="$(\'fbpanel\').hidden=true">Закрыть</button>';return}
 p.innerHTML=`<b>${SRC[s].task.slice(3)}</b> — групп: ${t.groups.length} (машин: ${t.groups.reduce((a,g)=>a+g.cars,0)}). Скопируйте и отдайте: ${esc(SRC[s].agent)}; ответ (CSV) — кнопкой «${SRC[s].ans}».<br>`+
  `<textarea id="fbtext" rows="9" readonly>${esc(t.text)}</textarea><br><button type="button" onclick="srcCopy('${s}')">📋 Скопировать задание</button> <button type="button" onclick="$('fbpanel').hidden=true">Закрыть</button> <span id="fbst" class="muted"></span>`}
async function srcCopy(s){const t=$('fbtext');t.select();let ok=false;try{await navigator.clipboard.writeText(t.value);ok=true}catch(e){try{ok=document.execCommand('copy')}catch(e2){}}
 await fetch(`/api/${s}_task`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids:TASKS[s].ids})});
 $('fbst').textContent=ok?'Скопировано. Эти группы не попросим снова 3 дня.':'Выделите текст и скопируйте (⌘C).'}
function srcAnswerOpen(s){const p=$('fbpanel');p.hidden=false;
 p.innerHTML=`<b>${SRC[s].ans.slice(3)}</b> — <b>файл</b>: «📂 Выбрать файл» или перетащите его в поле ниже; <b>текст</b>: вставьте CSV целиком (можно с текстом вокруг) и нажмите «📥 Загрузить». `+
  `Файл в «Загрузках» со словом ${SRC[s].file==='cargurus'?'CarGurus':'fb_market'} в имени программа найдёт и сама.<br>`+
  `<label class="filebtn">📂 Выбрать файл<input type="file" accept=".csv,.txt,text/csv,text/plain" hidden onchange="srcFile('${s}',this.files[0])"></label> `+
  `<textarea id="fbans" rows="9" placeholder="group,year,make,model,… — или перетащите сюда файл .csv" ondragover="event.preventDefault()" ondrop="event.preventDefault();srcFile('${s}',event.dataTransfer.files[0])"></textarea><br>`+
  `<button type="button" onclick="srcAnswer('${s}')">📥 Загрузить</button> <button type="button" onclick="$('fbpanel').hidden=true">Закрыть</button> <span id="fbst" class="muted"></span>`}
/* Файл ответа (CSV от агента): прочитать в браузере, показать в поле и сразу загрузить. */
function srcFile(s,f){if(!f)return;const rd=new FileReader();rd.onload=()=>{$('fbans').value=String(rd.result||'');$('fbst').textContent='Файл «'+f.name+'» прочитан, загружаю…';srcAnswer(s)};
 rd.onerror=()=>{$('fbst').textContent='Файл не прочитался: '+f.name};rd.readAsText(f)}
async function srcAnswer(s){$('fbst').textContent='Загружаю и пересчитываю…';
 const r=await fetch(`/api/${s}_answer`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:$('fbans').value})});const d=await r.json();
 if(!d.ok){$('fbst').textContent='Не загружено: '+(d.error||'ошибка');return}
 $('fbst').innerHTML=`✓ В ответе объявлений: <b>${d.found}</b> (групп ${d.groups}) — новых ${d.added}`+(d.dup?`, уже были загружены раньше ${d.dup}`:'')+
  `. Всего в программе: ${d.total}. <b>Цены ${s==='cg'?'CarGurus':'Facebook'} сейчас у машин: ${d.cars}</b>`+
  (d.cars?` — у машины «${s==='cg'?'🅲 CG':'🛒 FB'}» под KBB, и цена продажи учитывает их.`:` — похожих не нашлось (та же модель, год ±1, пробег ±40 тыс., хотя бы 3 объявления). Пришлите файл ответа — посмотрю.`);
 setTimeout(refresh,800)}
function kbbWeekRun(){if(!hasExt()||extV()<2.23){alert('Нужно расширение «Lot Analyzer KBB» 2.23 или новее: chrome://extensions → ⟳, потом обновите это окно.');return}
 window.postMessage({source:'lot-analyzer',type:'kbbweek-run'},'*');setTimeout(refresh,3000)}
/* Конкуренты (CarGurus / Facebook): номера 1, 2, 3 … — каждый открывает своё объявление; наведите — год, пробег, цена. */
function cmpLinks(raw){let list=[];try{list=JSON.parse(raw||'[]')}catch(e){}if(!list.length)return'';
 return `<div class="cmp">${list.map((l,i)=>l.u?`<a href="${esc(l.u)}" target="_blank" rel="noopener" title="${esc(l.t)}">${i+1}</a>`:`<span title="${esc(l.t)} — ссылки нет">${i+1}</span>`).join(' ')}</div>`}
/* «≈ MMR» у машины: VIN — в буфер, Manheim MMR — в новой вкладке (вход ваш; сайт программа не заполняет — правила Manheim). */
async function mmrOpen(a){const vin=a.dataset.vin,mi=Math.round(Number(String(a.dataset.mi||'').replace(/\D/g,''))||0);let ok=false;
 try{await navigator.clipboard.writeText(vin);ok=true}catch(e){}
 window.open('https://mmr.manheim.com/','_blank');
 toast(ok?`VIN ${vin} скопирован — вставьте его в поле VIN на Manheim MMR (⌘V), пробег ${mi.toLocaleString('en-US')}. Точный MMR — впишите в поле «MMR» у машины`:`Скопируйте VIN ${vin} и вставьте на Manheim MMR; пробег ${mi.toLocaleString('en-US')}`)}
async function saveMmr(el){const v=el.value.replace(/[$,\s]/g,'');el.disabled=true;
try{await fetch('/api/mmr',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vin:el.dataset.vin,usd:v})});await refresh()}catch(e){alert('Не сохранилось: '+e)}}
async function saveKbb(el){const v=el.value.replace(/[$,\s]/g,'');el.disabled=true;
try{await fetch('/api/kbb',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vin:el.dataset.vin,usd:v,miles:el.dataset.miles})});await refresh()}catch(e){alert('Не сохранилось: '+e)}}
let shown=[];
/* Адрес kbb.com для закладки-автопилота: страница модели первой машины + машины лотов в #la=… */
function laUrl(list){const cars=list.map(x=>({v:x.vin,y:x.year,mk:x.make,md:x.model,t:x.trim,mi:String(x.odometer_miles).replace(/\D/g,'')}));
 return list[0].kbb_open.split('#')[0]+'#la='+encodeURIComponent(JSON.stringify(cars))}
let soldList=[],soldReady=null;
/* Первый подсчёт после запуска программы читает все файлы «Загрузок» — до минуты. Кнопка ждёт его, а не говорит «нет». */
function loadSold(){if(soldReady)return soldReady;
 if(!soldList.length)$('soldbtn').textContent='KBB для проданных (считаю…)';
 soldReady=(async()=>{try{const r=await fetch('/api/sold_for_kbb');if(!r.ok)throw new Error('программа ответила '+r.status);
  soldList=await r.json();$('soldbtn').textContent='KBB для проданных ('+soldList.length+')';if($('soldbox').open)loadSoldAll();return true}
  catch(e){$('soldbtn').textContent='KBB для проданных (ошибка)';$('soldbtn').title='Не удалось получить список: '+e;return false}
  finally{soldReady=null}})();
 return soldReady}
async function loadSoldAll(){if($('soldrows').textContent.trim()==='—')$('soldrows').innerHTML='<tr><td colspan="9" class="muted">Считаю… (первый раз после запуска — до минуты)</td></tr>';try{const d=await (await fetch('/api/sold_for_kbb?all=1')).json();const m=v=>v?'$'+Number(v).toLocaleString('en-US'):'—';
 $('soldsum').textContent=`Проданные на торгах за 14 дней — ${d.length} популярных, из них без KBB: ${d.filter(x=>!x.kbb).length}`;
 $('soldrows').innerHTML=d.length?d.map(x=>`<tr><td>${esc(x.date)}</td><td>${esc(x.auction)}</td><td>${esc(x.lot)}</td><td>${esc(x.year+' '+x.make+' '+x.model+' '+(x.trim||''))}</td><td>${Number(x.odometer_miles).toLocaleString('en-US')}</td><td>${m(x.price)}</td><td>${x.kbb?m(x.kbb):'<span class="muted">нет</span>'}</td><td>${esc(x.share||'—')}</td><td>${esc(x.until)}</td></tr>`).join(''):'<tr><td colspan="9" class="muted">Итогов торгов за 14 дней нет — скачайте с сайта аукциона файл итогов (он попадёт в «Загрузки»)</td></tr>'}catch(e){}}
async function kbbSold(){const btn=$('soldbtn');
 if(!soldList.length){btn.disabled=true;$('stat').textContent='Считаю проданные машины из файлов итогов в «Загрузках» — первый раз после запуска это до минуты…';
  const ok=await loadSold();btn.disabled=false;
  if(!ok){alert('Не удалось получить список проданных: '+btn.title.replace('Не удалось получить список: ','')+'. Проверьте, что окно программы (терминал) запущено.');return}
  if(!soldList.length){alert('Проданных без KBB за 14 дней нет: у всех популярных проданных машин KBB уже есть, или в «Загрузках» нет файла итогов торгов за последние 14 дней.');return}
  /* без расширения Chrome не даст открыть вкладку не сразу после нажатия — просим нажать ещё раз */
  if(!hasExt()){$('stat').textContent=`Список готов: ${soldList.length} проданных машин без KBB. Нажмите «KBB для проданных» ещё раз.`;return}}
 openKbb(soldList);$('stat').textContent=`KBB для ${soldList.length} проданных машин: вкладка kbb.com работает в фоне, цены попадут в вашу базу итогов (цена продажи ÷ KBB).`;setTimeout(loadSold,60000)}
/* Что сейчас сужает список — видно сразу (фильтры запоминаются между запусками). */
function activeFilters(){const f=[];const v=id=>($(id)&&$(id).value||'').trim();
 if(place)f.push((placeList().length>1?'площадки: ':'площадка: ')+placeList().join(', '));if($('picked')&&$('picked').checked)f.push('только отобранные (KBB или ставка)');
 if(onlyNoPhoto)f.push('без фото');if(onlyCfClean)f.push('Carfax без ДТП');if(onlyTitled)f.push('только с титулом (без Title absent)');if(vinOf($('q').value))f.push('VIN: '+vinOf($('q').value)+' (остальные фильтры не действуют)');if(onlyHybrid)f.push('только гибриды');if(saleDay)f.push('день торгов: '+dayLabel(saleDay));if(onlyBids)f.push('только мои ставки (по прибыли)');if(onlyNotTake)f.push('только «📱 Не беру»');if(onlyTake)f.push('только «📱 Беру»');if(onlyArrived)f.push('только «фото появились»');if(showRemoved)f.push('только убранные из избранного CarMax');if(onlyReturned)f.push('только вернувшиеся после продажи');if(onlyBuyable)f.push('реально купить (потолок ≥ средней цены)');if(showRejected)f.push('только «🚫 Отбой»');if(models.length)f.push('модели: '+models.map(m=>({civic:'Honda Civic',corolla:'Toyota Corolla'}[m])).join(' + '));if(defectBy)f.push('Major-дефекты: '+({engine:'двигатель',trans:'коробка',both:'двигатель + коробка',any:'любой из двух',none:'без дефекта'}[defectBy]||defectBy));
 if(v('q')&&!vinOf(v('q')))f.push('машина: «'+v('q')+'»');if(v('y1')||v('y2'))f.push('годы '+(v('y1')||'…')+'–'+(v('y2')||'…'));if(v('miles'))f.push('пробег до '+v('miles'));
 if(v('kbb1')||v('kbb2'))f.push('KBB'+(v('kbb1')?' от $'+v('kbb1'):'')+(v('kbb2')?' до $'+v('kbb2'):''));if(v('maxbid'))f.push('потолок до $'+v('maxbid'));return f}
function resetFilters(){place='';onlyHybrid=false;try{localStorage.setItem('la-hybrid','')}catch(e){}setNear(false);defectBy='';onlyReturned=false;onlyBuyable=false;showRejected=false;try{localStorage.setItem('la-buyable','');localStorage.setItem('la-rejected','')}catch(e){}showRemoved=false;onlyArrived=false;onlyBids=false;onlyNotTake=false;onlyTake=false;models=[];saleDay='';try{localStorage.setItem('la-day','');localStorage.setItem('la-bids','');localStorage.setItem('la-nottake','');localStorage.setItem('la-take','');localStorage.setItem('la-arrived','');localStorage.setItem('la-removed','');localStorage.setItem('la-models','');localStorage.setItem('la-place','');localStorage.setItem('la-defect','');localStorage.setItem('la-returned','');localStorage.setItem('la-picked','')}catch(e){}
 ['q','y1','y2','miles','vin','kbb1','kbb2'].forEach(id=>{if($(id))$(id).value=''});if($('maxbid'))$('maxbid').value='';if($('picked'))$('picked').checked=false;onlyNoPhoto=false;onlyCfClean=false;onlyTitled=false;try{localStorage.setItem('la-titled','')}catch(e){}refresh()}
function showFilters(){drawModels();const e=$('filters');if(!e)return;const f=activeFilters();
 e.innerHTML=f.length?`<b>Включены фильтры:</b> ${esc(f.join(' · '))} — в списке не все машины. <button type="button" class="tab" onclick="resetFilters()">сбросить фильтры</button>`:''}
/* Уже запрошенные машины (VIN → когда): повторное нажатие, пока KBB ещё идёт, не запрашивает их снова, а берёт следующие. */
const ASKED_HOURS=3;
function askedKbb(){let a={};try{a=JSON.parse(localStorage.getItem('la-kbb-asked')||'{}')}catch(e){}const since=Date.now()-ASKED_HOURS*3600e3;for(const k in a)if(a[k]<since)delete a[k];return a}
function rememberAsked(list){const a=askedKbb();const now=Date.now();list.forEach(x=>{a[x.vin||x.lot_number]=now});try{localStorage.setItem('la-kbb-asked',JSON.stringify(a))}catch(e){}}
/* Популярные без фото — KBB сам: раз в 5 минут окно спрашивает программу, для каких ещё не запрошен (помним 2 дня). */
let autoKbbAt=0;
/* С телефона — нет: KBB для машин без фото берёт окно на Mac и «KBB на неделю» (иначе запросы двоились бы). */
async function autoKbb(){if(REMOTE||!hasExt()||Date.now()-autoKbbAt<5*60e3)return;autoKbbAt=Date.now();
 let a={};try{a=JSON.parse(localStorage.getItem('la-kbb-auto')||'{}')}catch(e){}const since=Date.now()-2*864e5;for(const k in a)if(a[k]<since)delete a[k];
 let cars=[];try{cars=(await (await fetch('/api/auto_kbb')).json()).cars||[]}catch(e){return}
 const asked=askedKbb(),list=cars.filter(x=>!a[x.vin||x.lot_number]&&!asked[x.vin||x.lot_number]).slice(0,15);if(!list.length)return;
 openKbb(list);rememberAsked(list);list.forEach(x=>{a[x.vin||x.lot_number]=Date.now()});try{localStorage.setItem('la-kbb-auto',JSON.stringify(a))}catch(e){}
 $('stat').textContent=`📷 Популярные без фото: KBB запрошен сам для ${list.length} машин — вкладка kbb.com работает в фоне, цены появятся здесь.`}
setInterval(autoKbb,60e3);setTimeout(autoKbb,15e3);
function kbbTop(){const asked=askedKbb();let skipped=0;
let overMiles=0;const fresh=x=>{if(!((x.vin||x.lot_number)&&x.year&&x.make&&x.odometer_miles&&!x.kbb_private_party_usd&&!(x.calc_verdict||'').startsWith('ПРОПУСТИТЬ')))return false;if(x.auto_skip){overMiles++;return false}return true};
const need=x=>{if(!fresh(x))return false;if(asked[x.vin||x.lot_number]){skipped++;return false}return true};
/* Лучшие без KBB: 15 популярных, по 5 электромобилей, пикапов и остальных. */
const quota=[['popular',15,'популярных'],['ev',5,'электромобилей'],['truck',5,'пикапов'],['other',5,'остальных']];
/* Civic, Corolla, Accord, Camry, CT 200h считаем все: KBB — каждой, сверх квоты. */
const allIn=shown.filter(x=>x.all_in&&need(x));
const picked=quota.map(([g,n])=>shown.filter(x=>x.group===g&&!x.all_in&&need(x)).slice(0,n));const list=allIn.concat(picked.flat());
const skippedNote=(skipped?` Пропущено ${skipped}: KBB для них уже запрошен за последние ${ASKED_HOURS} ч — цены придут сами.`:'')+(overMiles?` Не взято ${overMiles} с пробегом больше 170 000 миль — им KBB только кнопкой у машины.`:'');
const f=activeFilters();
if(!list.length){alert('У всех машин на экране, кроме «ПРОПУСТИТЬ», KBB уже есть или уже запрошен.'+skippedNote+(f.length?'\nВключены фильтры: '+f.join(' · ')+' — сбросьте их, чтобы взять остальные машины.':''));return}
openKbb(list);rememberAsked(list);
const why='Взято: '+(allIn.length?`Civic, Corolla, Accord, Camry, CT 200h — все ${allIn.length}, `:'')+quota.map(([g,n,t],i)=>`${t} ${picked[i].length} из ${n}`).join(', ')+(list.length<30?` — меньше 30, потому что у остальных машин${f.length?' на экране (фильтры: '+f.join(' · ')+')':''} KBB уже есть, уже запрошен или вердикт «ПРОПУСТИТЬ»`:'')+'.'+skippedNote+' ';
$('stat').textContent=why+`KBB для ${list.length} машин: на вкладке kbb.com всё идёт само (с расширением «Lot Analyzer KBB»; без него — нажмите там закладку «💾 Сохранить для анализа»). Около 5 секунд на машину, цены появятся здесь сами. Если Chrome спросит «Разрешить скачивание нескольких файлов» — разрешите.`}
/* Машины передаются и в адресе (#la=…), и в имени вкладки — на случай, если kbb.com при переадресации потеряет хвост адреса. */
/* С расширением «Lot Analyzer KBB» ссылки открываются соседней вкладкой в фоне — вы остаётесь в окне программы. */
/* Расширение подключено, только если оно отвечает (pong) — после его обновления старая связь в окне молчит,
   и тогда ссылки открываются обычной вкладкой, а не «пропадают». */
let extPong=0;
window.addEventListener('message',e=>{if(e.source===window&&e.data&&e.data.source==='lot-analyzer-ext'&&e.data.type==='pong'){const first=!extPong;extPong=Date.now();if(e.data.v)document.documentElement.dataset.laExtV=e.data.v;if(first)extState()}});
/* Автосбор CarMax (расширение, с четверга 18:00 и ещё раз в пятницу 7:00): что собрано для аукционов понедельника и вторника. */
const AUTO_WHY={empty:'машин пока нет',short:'загрузилось не всё',login:'войдите на CarMax в Chrome',noaccess:'нет доступа к CarMax',error:'ошибка'};
function drawAuto(a){const e=$('auto');if(!e)return;if(!a||!a.state){e.innerHTML='';return}
 if(a.busy)setTimeout(()=>window.postMessage({source:'lot-analyzer',type:'auto-status'},'*'),5000);
 const t0=new Date(),today=`${t0.getFullYear()}-${String(t0.getMonth()+1).padStart(2,'0')}-${String(t0.getDate()).padStart(2,'0')}`;
 const st=a.state,days=Object.keys(st).filter(k=>/^\d{4}-\d\d-\d\d$/.test(k)&&k>=today).sort().slice(0,2);   // прошедшие торги — не показываем
 const inWin=k=>((lastData&&lastData.days)||[]).reduce((n,[j,c])=>j===k.slice(5)?n+c:n,0);
 const parts=days.map(k=>{const d=st[k],pl=a.places[d.which]||[],got=pl.filter(p=>d.places[p]&&d.places[p].status==='ok');
  const cars=got.reduce((n,p)=>n+(d.places[p].cars||0),0),bad=pl.filter(p=>!d.places[p]||d.places[p].status!=='ok').map(p=>d.places[p]?`${p} — ${AUTO_WHY[d.places[p].status]||d.places[p].status}${d.places[p].note?': '+d.places[p].note:''}`:`${p} — не собрано`);
  const seen=inWin(k),lost=cars&&seen<cars*0.5?(activeFilters().length?` — <b>в окне их не видно: включены фильтры</b> <button type="button" class="tab" onclick="resetFilters()">показать все машины</button>`
   :` — <b>⚠ в окне их нет:</b> программа не нашла эти файлы. Она смотрит папки: ${esc(((lastData&&lastData.folders)||[]).join('; '))}. Проверьте, куда Chrome сохраняет скачанное (Настройки → Загрузки)`):'';
  return `<b>${dayLabel(k.slice(5))}</b>: площадок ${got.length} из ${pl.length}, машин ${cars}`+(seen?` (в окне ${seen})`:'')+lost+(bad.length?` <span title="Ещё попытка — ночью с четверга на пятницу через час, иначе через 3 часа, пока не начались торги">(${esc(bad.join('; '))})</span>`:'')});
 e.innerHTML=`🤖 Автосбор CarMax (четверг с 18:00, ещё раз пятница 7:00): `+(a.busy?'<b>идёт сбор…</b> ':'')+(parts.join(' · ')||'аукционы этой недели ещё не собраны')+`<div style="margin-top:4px">`+[['mon','понедельника'],['tue','вторника']].map(([w,t])=>`<button type="button" class="tab" onclick="autoRun('${w}')"${a.busy?' disabled':''} title="Одна кнопка — все площадки аукциона ${t} (${esc((a.places[w]||[]).join(', '))}): расширение само откроет поиск каждой, дождётся всех машин и сохранит в «Загрузки», программа подхватит. Окна Chrome открываются и закрываются сами, 3–6 минут. Нужен вход на carmaxauctions.com">⬇ Собрать аукцион ${t}</button>`).join(' ')+`</div>`}
/* Запись торгов CarMax: понедельник 7:55 — Join Auction, все линии Velocicast, логгер; итоги — файлом в программу. */
const JOIN_STEP={open:'открываю CarMax…',join:'нажал «Join Auction», жду Velocicast…',lanes:'выбираю все линии Velocicast…',logging:'идёт запись',done:'записано',lost:'вкладку Velocicast закрыли',error:'не вышло'};
function drawJoin(a){const e=$('joinst');if(!e)return;const s=a&&a.state;if(!s){e.innerHTML='';return}
 const t=x=>x?new Date(x).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'}):'',st=s.stats||{};
 const next=s.next?new Date(s.next).toLocaleString('ru-RU',{weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):'';
 const today=s.date===new Date().toLocaleDateString('sv-SE');
 let line=s.step&&today?`<b>${JOIN_STEP[s.step]||s.step}</b>`+(['logging','done','lost'].includes(s.step)&&st.lots!=null?`: лотов ${st.lots}, продано ${st.sold}, ставок ${st.bids}`:'')+
  (s.saved?` · файл итогов ${esc(s.saved)} сохранён в ${t(s.exported)} (в «Загрузки/Lot Analyzer»)`:s.step==='logging'?' · файл итогов — один, в 16:00'+(s.backup?` (резервная копия ${t(s.backup)})`:''):'')+(s.note?` — ${esc(s.note)}`:''):(s.date?`последняя запись ${esc(s.date)}${s.step?' — '+(JOIN_STEP[s.step]||s.step):''}`:'ещё не запускалась');
 e.innerHTML=`🎙 Запись торгов CarMax (пн 7:55${s.enabled===false?' — <b>выключена</b>':next?' · следующая: '+esc(next):''}): ${line} `+
  `<button type="button" class="tab" onclick="joinRun()" title="Открыть CarMax, нажать «Join Auction», выбрать все линии Velocicast и начать запись сейчас. Итоги всех торгов дня — одним файлом в 16:00. Ставок программа не делает">▶ Запустить сейчас</button> `+
  `<button type="button" class="tab" onclick="joinEnable(${s.enabled===false})">${s.enabled===false?'включить':'выключить'}</button>`;
 if(['open','join','lanes','logging'].includes(s.step))setTimeout(()=>window.postMessage({source:'lot-analyzer',type:'join-status'},'*'),15000)}
function joinRun(){if(!hasExt()||extV()<2.2){alert('Нужно расширение «Lot Analyzer KBB» 2.20 или новее: chrome://extensions → ⟳, потом обновите это окно.');return}
 window.postMessage({source:'lot-analyzer',type:'join-run'},'*');setTimeout(()=>window.postMessage({source:'lot-analyzer',type:'join-status'},'*'),2000)}
function joinEnable(on){window.postMessage({source:'lot-analyzer',type:'join-enable',on},'*');setTimeout(()=>window.postMessage({source:'lot-analyzer',type:'join-status'},'*'),800)}
window.addEventListener('message',e=>{if(e.source===window&&e.data&&e.data.source==='lot-analyzer-ext'&&e.data.type==='join-status')drawJoin(e.data.answer)});
setInterval(()=>{if(hasExt()&&extV()>=2.2)window.postMessage({source:'lot-analyzer',type:'join-status'},'*')},60000);setTimeout(()=>{if(extV()>=2.2)window.postMessage({source:'lot-analyzer',type:'join-status'},'*')},3000);
function autoRun(w){window.postMessage({source:'lot-analyzer',type:'auto-run',which:w||''},'*');setTimeout(()=>window.postMessage({source:'lot-analyzer',type:'auto-status'},'*'),1500)}
window.addEventListener('message',e=>{if(e.source===window&&e.data&&e.data.source==='lot-analyzer-ext'&&e.data.type==='auto-status')drawAuto(e.data.answer)});
setInterval(()=>{if(hasExt())window.postMessage({source:'lot-analyzer',type:'auto-status'},'*')},20000);setTimeout(()=>window.postMessage({source:'lot-analyzer',type:'auto-status'},'*'),2500);
/* Окно с телефона (через Tailscale): расширения Chrome здесь нет — кнопки, которые выполняет расширение
   (собрать аукцион, KBB, проверка фото, Carfax, запись торгов), уходят программе, а расширение на Mac забирает их
   раз в 30 секунд. Состояние автосбора и записи торгов — тоже от расширения на Mac. Обычные ссылки — на телефоне. */
const REMOTE=!/^(127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname);
if(REMOTE)document.documentElement.classList.add('remote');
let remoteSt=null;
async function loadRemote(){try{remoteSt=await (await fetch('/api/remote_status')).json()}catch(e){return}showRemote(remoteSt)}
function showRemote(s){const ext=s.ext||{};
 if(REMOTE){const e=$('remoteline');if(e)e.innerHTML=`📱 Вы с телефона. Mac: `+(ext.fresh?`<span class="pos">расширение на связи — кнопки выполнит за 30 секунд</span>`:`<b class="neg">расширение не на связи</b> — на Mac закрыт Chrome или он спит; список и ставки работают, кнопки сбора/KBB/Carfax — нет`)+(s.queued?` · в очереди команд: ${s.queued}`:'');return}
 if(!$('remotebtn'))return;$('remotebtn').textContent='📱 Доступ с телефона: '+(s.enabled?(s.bound?((s.checks||[]).length?'вкл ⚠':'вкл ✓'):'нет Tailscale'):'выкл');
 $('ron').hidden=!!s.enabled;$('roff').hidden=!s.enabled;
 $('rstate').innerHTML=[s.enabled?(s.bound?`Адрес для телефона: <b>${esc(s.bound)}</b> (только в вашей сети Tailscale)${s.pin?' · с PIN':' · без PIN'}`:'⚠ '+esc(s.error||'жду Tailscale…')):'Выключен.',
  s.phones?`телефонов вошло: ${s.phones}`:'',s.awake?esc(s.awake):'',
  s.enabled&&s.bound?(s.seen?`последний запрос с телефона: ${new Date(s.seen*1000).toLocaleString('ru-RU',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'})}`:'<b>с телефона запросов ещё не было</b> — телефон нажал, а здесь пусто: его не пускает Mac (см. ⚠ ниже) или Tailscale на телефоне выключен'):'',
  ...(s.checks||[]).map(c=>'<b class="neg">⚠ '+esc(c)+'</b>'),
  ext.fresh?'расширение на связи: кнопки с телефона выполнит за 30 секунд':'расширение ещё не на связи (нужно 2.24: chrome://extensions → ⟳)'].filter(Boolean).join(' · ')}
async function remoteOn(on){const r=await fetch('/api/remote_settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on})});
 showRemote(await r.json());setTimeout(loadRemote,3000)}
async function saveRemote(){const r=await fetch('/api/remote_settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pin:$('rpin').value})});
 const d=await r.json();if(!d.ok){alert(d.pin_error||'Не сохранилось');return}$('rpin').value='';showRemote(d);setTimeout(loadRemote,1500)}
loadRemote();setInterval(loadRemote,REMOTE?15000:30000);
if(REMOTE)window.addEventListener('message',async e=>{if(e.source!==window||!e.data||e.data.source!=='lot-analyzer')return;const m=e.data,t=m.type;
 const reply=(type,answer,extra)=>window.postMessage({source:'lot-analyzer-ext',type,answer,...(extra||{})},'*');
 if(t==='ping'){const ext=(remoteSt&&remoteSt.ext)||{};if(ext.fresh)reply('pong',null,{v:ext.version});return}
 if(t==='auto-status'||t==='join-status'){const ext=(remoteSt&&remoteSt.ext)||{};const a=t==='auto-status'?ext.auto:ext.join;if(a)reply(t,a);return}
 if(t==='open-bg'&&!/^https:\/\/www\.(kbb|carmaxauctions)\.com\/.*#la(=|-owners|-photos)/.test(m.url||'')){window.open(m.url,'_blank');return}
 if(!['auto-run','kbbweek-run','photos-start','notes-bg','carfax-order','join-run','join-enable','open-bg','cm-retry'].includes(t))return;
 try{const r=await fetch('/api/remote_cmd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:t,which:m.which||'',on:!!m.on,vin:m.vin||'',url:m.url||'',cars:m.cars||''})});
  const d=await r.json();toast(d.ok?'Отправлено на Mac: расширение выполнит в течение 30 секунд':'Не отправилось: '+(d.error||r.status),!d.ok);setTimeout(loadRemote,2000)}catch(err){toast('Нет связи с Mac: '+err,true)}});
function pingExt(){window.postMessage({source:'lot-analyzer',type:'ping'},'*');if(extPong&&Date.now()-extPong>4000){extPong=0;extState()}}
pingExt();setInterval(pingExt,1500);
const hasExt=()=>extPong>0&&Date.now()-extPong<4000;
const EXT_V='__EXT_V__',extOld=()=>{const v=document.documentElement.dataset.laExtV||'0';const a=v.split('.').map(Number),b=EXT_V.split('.').map(Number);return a[0]<b[0]||(a[0]===b[0]&&(a[1]||0)<b[1])};
function extState(){const e=$('extstate');if(!e)return;if(hasExt()&&extOld()){e.className='pill v-bad';e.textContent='расширение устарело ('+(document.documentElement.dataset.laExtV||'1.4')+' → '+EXT_V+'): chrome://extensions → ⟳ у «Lot Analyzer KBB», затем обновите страницы CarMax'}
 else if(hasExt()){e.className='pill v-ok';e.textContent='расширение '+EXT_V+' подключено — ссылки и KBB в фоне'}
 else{e.className='pill v-bad';e.textContent='расширение не подключено — вкладки откроются поверх: обновите его (⟳ на chrome://extensions) и эту страницу'}}
window.addEventListener('la-ext',()=>pingExt());setTimeout(extState,1500);
function showInbox(st){$('inboxbtn').textContent='📤 Отправка Claude: '+(st.enabled&&st.status==='включена'?'вкл ✓ ('+st.sent+')':st.enabled?st.status:'выкл');
 $('inboxbtn').className='btn sec jump maconly'+(st.error?' bad':'');if(!$('inrepo').value)$('inrepo').value=st.repo||'';$('inon').checked=!!st.enabled;
 $('instate').textContent=(st.enabled?'Включено':'Выключено')+(st.repo?' · '+st.repo:'')+(st.has_token?' · токен сохранён':' · токена нет')+' · отправлено файлов: '+(st.sent||0)+(st.error?' · ⚠ '+st.error:'')}
async function loadNotesReport(){try{const all=await (await fetch('/api/notes_report')).json();const e=$('notesstate');if(!e)return;
 const line=(site,r)=>{if(!r)return '';const field=site==='CarMax'?'полей Notes':'машин с кнопкой «Add Note»';
  return r.note?`Заметки ${site} (${r.at}): ${r.note}`:`Заметки ${site} (${r.at}): на странице ${field} ${r.fields}, машин, которым есть что вписать (KBB, ставка, прошлые торги), здесь ${r.ready}: `+(r.busy?'записываю… ':'')+`записано сейчас ${r.written}, уже было ${r.already}`+(r.busy?` (не уходите с вкладки ${site}, пока идёт запись)`:'')+(r.failed?`, не записалось ${r.failed} — обновите страницу ${site}`:'')};
 const lines=['CarMax','Manheim'].map(s=>line(s,all[s])).filter(Boolean);
 e.innerHTML=lines.length?lines.map(esc).join('<br>'):'Заметки на аукционах: KBB с датой пишется сам в Notes на открытой странице CarMax (вид «Detailed») — и фоном, без открытой страницы (строка ниже), — и в «Add Note» машин в результатах поиска Manheim';
 e.className='muted'+(['CarMax','Manheim'].some(s=>all[s]&&(all[s].failed||all[s].note))?' bad':'')}catch(e){}}
/* «✍ Заметки на CarMax фоном»: расширение само открывает карточки лотов в фоновой вкладке и вписывает заметку —
   сидеть на странице CarMax не нужно. Строка: сколько записано, сколько ждут, как идёт запись сейчас. */
async function loadNotesBg(){const e=$('notesbg');if(!e)return;try{const d=await (await fetch('/api/notes_bg',{cache:'no-store'})).json(),s=d.status||{};
 const t=s.at?new Date(s.at*1000).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'}):'';
 const run=s.state==='running'&&Date.now()/1000-s.at<180;
 const now=run?` · <b>идёт запись: ${s.done||0} из ${s.total||0}</b>${s.current?' ('+esc(s.current)+')':''} — вкладка CarMax в фоне, закроется сама`:
  s.state==='blocked'?` · <b class="neg">CarMax не пустил (${t}): ${esc(s.title||s.why||'')}</b> — войдите на carmaxauctions.com в этом Chrome`:
  s.state==='done'&&s.total?` · последний проход ${t}: записано ${s.written||0}, уже было ${s.same||0}${s.failed?`, не вышло ${s.failed}`:''}`:
  s.state==='error'?` · ${esc(s.note||'ошибка')} (${t})`:'';
 e.innerHTML=`✍ <b>Заметки на CarMax фоном:</b> `+(d.enabled===false?'выключены (costs.json → notes_bg)':`записано ${d.written||0}, ждут ${d.pending||0}${d.failed?`, не вышло ${d.failed}`:''}`)+now+
  (run?'':` <button type="button" class="btn sec" onclick="notesBgRun()" title="Расширение откроет карточки лотов CarMax в фоновой вкладке, впишет KBB, ставку (MP) и замечания в Notes и нажмёт Save — по одной машине, вкладка закроется сама. Машины — ваши: в избранном CarMax, со ставкой, «На осмотр», «Беру», с голосом (всем с KBB — costs.json → notes_bg.all_cars). Само — каждые 30 минут с 7 до 22, если есть что вписать. Ставок не ставит">✍ записать сейчас</button>`)}catch(err){}}
function notesBgRun(){if(!hasExt()&&!REMOTE){toast('Расширение не подключено — обновите его (⟳) и эту страницу',true);return}
 window.postMessage({source:'lot-analyzer',type:'notes-bg',id:Date.now()+'-'+Math.random()},'*');toast('Заметки: расширение открывает карточки CarMax в фоне');setTimeout(loadNotesBg,4000)}
loadNotesBg();setInterval(loadNotesBg,15000);
async function loadInbox(){try{showInbox(await (await fetch('/api/inbox')).json())}catch(e){}}
function showVrp(d){$('vrpemail').value=$('vrpemail').value||d.email||'';$('vrpstate').textContent=d.saved?`Сохранено: ${d.email} · пароль сохранён`:'Не сохранено — при входе на сайт кнопка «📄 Carfax» попросит войти вас';
 $('vrpbtn').textContent=d.saved?'🔑 Вход Carfax ✓':'🔑 Вход Carfax'}
async function loadVrp(){try{showVrp(await (await fetch('/api/vrp')).json())}catch(e){}}
async function saveVrp(){const r=await fetch('/api/vrp',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:$('vrpemail').value,password:$('vrppass').value})});
 $('vrppass').value='';showVrp(await r.json())}
loadVrp();
async function saveInbox(){const r=await fetch('/api/inbox',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({repo:$('inrepo').value,token:$('intoken').value,enabled:$('inon').checked})});
 const d=await r.json();if(d.error){alert(d.error);return}$('intoken').value='';showInbox(d)}
loadInbox();setInterval(loadInbox,15000);loadNotesReport();setInterval(loadNotesReport,10000);loadSold();setInterval(loadSold,120000);
function openBg(url,cars){if(!hasExt())return false;window.postMessage({source:'lot-analyzer',type:'open-bg',id:Date.now()+'-'+Math.random(),url,cars:cars||''},'*');return true}
/* «поставить на CarMax» (a.fg) открывается обычно — там вы сами нажимаете «Place bid». */
document.addEventListener('click',e=>{const a=e.target.closest&&e.target.closest('a[target="_blank"]:not(.fg)');
 if(!a||REMOTE||e.metaKey||e.ctrlKey||e.shiftKey||e.button!==0||!/^https:/.test(a.href)||!hasExt())return;e.preventDefault();openBg(a.href)},true);
async function voicePush(){$('stat').textContent='Отправляю список на осмотр на телефон…';
 /* Тот же список, что на печать: фильтры окна и машины, убранные кнопкой ✕ в списке на осмотр. */
 const removed=new Set();try{for(let i=0;i<localStorage.length;i++){const k=localStorage.key(i);if(k&&k.startsWith('la-inspection2:')){const st=JSON.parse(localStorage.getItem(k)||'{}');(st.removed||[]).forEach(v=>removed.add(v))}}}catch(e){}
 try{const r=await fetch('/api/voice_push',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({params:params().toString(),removed:[...removed]})});const d=await r.json();
  $('stat').textContent=d.ok?`На телефоне: ${d.cars} машин из списка на осмотр. Откройте приложение «Голосовые заметки» и нажмите «Обновить список». Надиктованное появится здесь у машин («🎤 …») через 1–2 минуты.`:('Не отправлено: '+(d.error||'ошибка'))}catch(e){$('stat').textContent='Не отправлено: окно программы не отвечает'}}
/* Владельцы — для машин CarMax, что сейчас в списке окна (с вашими фильтрами: «Мои ставки», площадки, модели …),
   у которых владельцев ещё не знаем. Без фильтров — лучшие машины, как раньше. */
/* «📷 Проверить фото»: фон расширения (2.18+) сам открывает на фоновой вкладке CarMax карточки лотов «без фото»
   по очереди, не открывшиеся — перепроверяет вторым проходом; ход — здесь, в строке под кнопками. */
const extV=()=>parseFloat(document.documentElement.dataset.laExtV||'0')||0;
let photosTimer=null,photosSeen=0;
function photosRun(){
 if(!hasExt()){alert('Нужно расширение «Lot Analyzer KBB»: оно открывает карточки лотов на CarMax с вашим входом. Обновите его на chrome://extensions и обновите это окно.');return}
 if(extV()<2.18){openBg('https://www.carmaxauctions.com/#la-photos','');$('stat').textContent='📷 Проверяю фото… Обновите расширение «Lot Analyzer KBB» до 2.18 (chrome://extensions → ⟳): с ним вкладка сама идёт по карточкам лотов и ход проверки виден здесь.';return}
 photosSeen=Date.now()/1000-2;window.postMessage({source:'lot-analyzer',type:'photos-start',id:Date.now()+'-'+Math.random()},'*');
 $('stat').textContent='📷 Проверка фото: спрашиваю у программы, у каких машин нет фото…';photosWatch()}
function photosLine(s){const left=Math.max(0,(s.total||0)-(s.done||0)-(s.failed||0));
 if(s.state==='blocked')return `📷 Проверка фото остановлена: CarMax вместо карточки лота открывает «${s.title||s.url||'другую страницу'}». Откройте вкладку CarMax, войдите на carmaxauctions.com (или выберите аукцион), потом нажмите «📷 Проверить фото» ещё раз.`;
 if(s.state==='error'||s.state==='closed')return '📷 Проверка фото прервалась: '+(s.note||'ошибка')+'. Нажмите «📷 Проверить фото» ещё раз.';
 if(s.state==='done')return s.total?`📷 Проверка фото${s.why==='авто'?' (сама, раз в 3 часа)':''} готова: открыто ${s.done} из ${s.total} карточек, фото появились у ${s.found}`+(s.failed?`; не открылись ${s.failed} — даже со второй попытки`:'')+'.':'📷 Машин «без фото» с торгами впереди нет — проверять нечего.';
 return `📷 Проверка фото${s.pass>1?' — перепроверка не открывшихся':''}: открыто ${s.done} из ${s.total}, фото появились у ${s.found}${s.failed?`, не открылись ${s.failed} (повторю в конце)`:''}, осталось ${left}. Вкладка CarMax в фоне закроется сама.`}
async function photosWatch(){clearTimeout(photosTimer);
 try{const s=await (await fetch('/api/photos_status',{cache:'no-store'})).json();
  if(s&&s.at&&s.at>=photosSeen){$('stat').textContent=photosLine(s);if(['done','blocked','error','closed'].includes(s.state)){if(s.found)refresh();return}}}catch(e){}
 photosTimer=setTimeout(photosWatch,3000)}
async function ownersRun(){
 const f=activeFilters();
 const rows=((lastData&&lastData.rows)||[]).filter(x=>x.auction==='CarMax'&&x.vin);
 const need=rows.filter(x=>!x.owners||x.accidents===undefined||x.accidents==='').map(x=>x.vin);
 if(f.length&&!need.length){$('stat').textContent=rows.length?`Владельцы уже известны у всех ${rows.length} машин CarMax в этом списке.`:'В этом списке нет машин CarMax.';return}
 try{await fetch('/api/owners_scope',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({vins:f.length?need:[]})})}catch(e){}
 if(!openBg('https://www.carmaxauctions.com/#la-owners','')){alert('Нужно расширение «Lot Analyzer KBB» (версия 2.2 или новее): оно открывает AutoCheck на CarMax с вашим входом. Обновите его на chrome://extensions и обновите это окно.');return}
 const n=f.length?Math.min(need.length,OWNERS_MAX):OWNERS_MAX;
 $('stat').textContent=(f.length?`Владельцы для машин этого списка (${f.join(' · ')}): ${n} без известных владельцев`+(need.length>OWNERS_MAX?` — сейчас первые ${OWNERS_MAX}, остальные — следующим нажатием`:''):`Владельцы для ${OWNERS_MAX} лучших машин CarMax`)+'. На фоновой вкладке CarMax отчёты AutoCheck открываются по очереди (~3 секунды на машину); пометки «👤 N владельцев» появятся здесь сами, вкладка закроется, когда закончит.'}
const OWNERS_MAX=60;
function openKbb(list){const url=laUrl(list),cars=url.split('#la=')[1];if(openBg(url,cars))return;window.open(url,'la='+cars)}
async function loadLinks(){const r=await fetch('/api/links?'+params());const d=await r.json();
/* Кнопки аукционов — класс fg: открываются сразу на экране (туда вы и идёте), а не фоновой вкладкой, как лоты. */
$('links').innerHTML=d.map(x=>`<a class="btn sec fg" href="${esc(x.url)}" target="_blank" rel="noopener" title="${esc(x.kind)}">${esc(x.auction)} ↗</a>`).join('')+
'<span class="muted" style="align-self:center">затем на каждой вкладке — закладка «💾 Сохранить для анализа»</span>'}
async function saveLink(){await fetch('/api/links',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({q:$('q').value,auction:$('la').value,url:$('lu').value})});loadLinks()}
let seenFiles='';
async function watchFiles(){try{const r=await fetch('/api/files?hours='+encodeURIComponent($('hours').value));const t=await r.text();if(t!==seenFiles){seenFiles=t;refresh(true)}}catch(e){}}
drawModels();loadLinks();watchFiles();setInterval(watchFiles,4000);
/* «Машина или VIN»: вставили VIN — ищем сразу; стёрли всё — обратно к списку; марка / модель, год, пробег — Enter. */
let vinTimer=null,qWasVin=false;$('q').addEventListener('input',()=>{const v=vinOf($('q').value);clearTimeout(vinTimer);
 if(v){$('stat').innerHTML=`<b>🔎 Ищу VIN ${esc(v)}…</b>`;listJump=true;vinTimer=setTimeout(refresh,250)}
 else if(qWasVin||!$('q').value.trim()){searchNote='';vinTimer=setTimeout(refresh,250)}qWasVin=!!v;if(v)searchNote='VIN '+v});
/* 🔎 VIN прямо над списком (05.12): то же, что «Машина или VIN» вверху, но рядом со списком — не надо крутить вверх-вниз.
   Нашли по VIN (здесь или вверху) — окно само прокручивается к списку. Клавиша / — в это поле. */
let listJump=false;
function listJumpNow(){const b=$('vinbar'),q=$('q2'),vin=vinOf($('q').value);if(!b||!q)return;
 if(document.activeElement!==q)q.value=vin?$('q').value.trim():'';$('q2x').hidden=!vin;
 if(listJump&&vin){listJump=false;const w=b.nextElementSibling;if(w)w.scrollTop=0;b.scrollIntoView({behavior:'smooth',block:'start'})}}
function vinBarGo(){const v=$('q2').value.trim();$('q').value=v;listJump=!!vinOf(v);searchNow()}
function vinBarClear(){$('q2').value='';$('q').value='';searchNote='';qWasVin=false;listJump=false;$('q2x').hidden=true;refresh()}
$('q2').addEventListener('input',()=>{const raw=$('q2').value.trim();if(raw&&!vinOf(raw))return;$('q').value=raw;$('q').dispatchEvent(new Event('input'))});
document.addEventListener('keydown',e=>{if(e.key!=='/'||e.ctrlKey||e.metaKey||e.altKey)return;const t=e.target;
 if(t&&(/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)||t.isContentEditable))return;const q=$('q2');if(!q)return;
 e.preventDefault();$('vinbar').scrollIntoView({behavior:'smooth',block:'start'});q.focus();q.select()});
/* Enter в любом поле — «Показать» сразу (не дожидаясь прежнего обновления списка). */
let searchNote='';
function searchNow(){const v=$('q').value.trim(),vin=vinOf(v);searchNote=vin?'VIN '+vin:(v?'«'+v+'»':'');
 $('stat').innerHTML=`<b>🔎 Ищу${searchNote?' '+esc(searchNote):''}…</b>`;clearTimeout(vinTimer);refresh();loadLinks()}
$('f').addEventListener('keydown',e=>{if((e.key==='Enter'||e.keyCode===13)&&e.target.tagName==='INPUT'&&e.target.type!=='checkbox'&&!e.isComposing){e.preventDefault();searchNow()}});
/* «📷 Машина на площадке» (телефон): фото штрихкода VIN со стойки двери, VIN / его хвост или номер лота с наклейки (B54) →
   машина в списке (как со звёздочкой), KBB — расширением на Mac, Carfax — автозаказом Carfax Online, первой в очереди. */
let scanPlace='',scanTimer=null,scanLast=null;try{scanPlace=localStorage.getItem('la-scan-place')||''}catch(e){}
function scanSetPlace(p){scanPlace=p||'';try{localStorage.setItem('la-scan-place',scanPlace)}catch(e){}const h=$('scanplace');if(h)h.innerHTML=scanPlaceHtml()}
function scanPlaceHtml(){return scanPlace?`Площадка: <b>${esc(scanPlace)}</b> (номер лота ищу сначала здесь) · <a href="#" onclick="scanSetPlace('');return false">сбросить</a>`:''}
function scanOpen(){let s=$('scansheet');if(!s){s=document.createElement('div');s.id='scansheet';s.className='scansheet';s.addEventListener('click',e=>{if(e.target===s)scanClose()});document.body.appendChild(s)}
 s.innerHTML=`<div class="scanbox"><div class="scanhead"><b>📷 Машина на площадке</b><button type="button" class="sec" onclick="scanClose()">✕</button></div>
${NATIVE_SCAN?`<button type="button" class="scanphoto" onclick="scanCamera()">📷 Навести камеру на штрихкод VIN<span class="muted">наклейка на стойке водительской двери — номер считается сам</span></button>`:`<label class="scanphoto">📷 Сфотографировать штрихкод VIN<span class="muted">наклейка на стойке водительской двери — снимите ближе и ровно</span><input id="scanfile" type="file" accept="image/*" capture="environment" hidden onchange="scanPhoto(this)"></label>`}
<form onsubmit="event.preventDefault();scanSend({text:$('scantext').value})"><input id="scantext" placeholder="VIN, хвост VIN или лот B54" autocomplete="off" autocapitalize="characters" spellcheck="false"><button>Найти</button></form>
<div class="muted">Табличка VIN под лобовым стеклом: Google Lens → выделите VIN → «Копировать» → вставьте сюда.</div><div id="scanplace" class="muted">${scanPlaceHtml()}</div>
<div id="scanout"></div></div>`;s.hidden=false}
function scanClose(){const s=$('scansheet');if(s)s.hidden=true;clearInterval(scanTimer)}
/* Фото — как есть, без пережатия (тонкие штрихи при сжатии сливаются); больше 9 МБ — уменьшаем до 4000 точек, сглаживание «high». */
function scanRead(file){return new Promise((ok,bad)=>{const r=new FileReader();r.onload=()=>ok(r.result);r.onerror=()=>bad(new Error('фото не открылось'));r.readAsDataURL(file)})}
function scanShrink(file,max){return new Promise((ok,bad)=>{const u=URL.createObjectURL(file),im=new Image();
 im.onload=()=>{const k=Math.min(1,max/Math.max(im.naturalWidth,im.naturalHeight)),c=document.createElement('canvas');c.width=Math.round(im.naturalWidth*k);c.height=Math.round(im.naturalHeight*k);
  const g=c.getContext('2d');g.imageSmoothingQuality='high';g.drawImage(im,0,0,c.width,c.height);URL.revokeObjectURL(u);ok(c.toDataURL('image/jpeg',0.95))};
 im.onerror=()=>{URL.revokeObjectURL(u);bad(new Error('это не картинка'))};im.src=u})}
async function scanPhoto(inp){const f=inp.files&&inp.files[0];inp.value='';if(!f)return;$('scanout').innerHTML='<p><b>⏳ Читаю штрихкод…</b></p>';
 let img;try{img=f.size<=9e6&&/^image\/(jpeg|png|webp)$/.test(f.type)?await scanRead(f):await scanShrink(f,4000)}catch(e){$('scanout').innerHTML=`<p class="neg">Фото не открылось: ${esc(e.message||e)}</p>`;return}
 scanSend({image:img})}
async function scanSend(p){const out=$('scanout');if(!p.image)out.innerHTML='<p><b>⏳ Ищу…</b></p>';
 let a;try{const r=await fetch('/api/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...p,place:scanPlace})});a=await r.json()}
 catch(e){out.innerHTML='<p class="neg">Нет связи с программой на Mac</p>';return}
 scanShow(a)}
function scanState(s,have){return have?'':s==='есть'?'✓ есть':/^(запрошен|в очереди)/.test(s||'')?'⏳ '+esc(s):esc(s||'—')}
function scanRender(a){const out=$('scanout');if(!out)return;
 if(a.choices&&a.choices.length){out.innerHTML=`<p>${esc(a.note)}</p>`+a.choices.map((c,i)=>`<button type="button" class="sec scanpick" data-i="${i}"><b>${esc(c.place)} · ${esc(c.lot)}</b> ${esc(c.title)}${c.miles?' · '+Number(c.miles).toLocaleString('en-US')+' mi':''}</button>`).join('');
  out.querySelectorAll('.scanpick').forEach(b=>b.onclick=()=>{const c=a.choices[Number(b.dataset.i)];scanSetPlace(c.place);scanSend({vin:c.vin})});return}
 if(!a.ok){out.innerHTML=`<p class="neg">${esc(a.error||a.note||'не нашёл')}</p>${a.decoded&&a.decoded.length?`<p class="muted">На фото: ${esc(a.decoded.join(', '))}</p>`:''}`;return}
 const c=a.car||{},mi=c.miles?Number(c.miles).toLocaleString('en-US')+' mi':'',ceil=Number(c.ceiling)||0;
 out.innerHTML=`<div class="scancar"><div class="title">${esc(c.title||a.vin)}</div>
<div class="muted">${c.place?esc(c.place)+' · лот '+esc(c.lot)+(c.sale?' · '+esc(c.sale):'')+(mi?' · ':''):(a.found?'':'нет среди сохранённых лотов'+(a.decoded_by?' · модель — по VIN ('+esc(a.decoded_by)+')':'')+(mi?' · ':''))}${mi}</div>
${a.note?`<div class="fix">${esc(a.note)}</div>`:''}${c.notes&&c.notes!=='no announcements'?`<div>📋 ${esc(c.notes)}</div>`:''}
${c.verdict?`<div><span class="pill ${cls(c.verdict)}">${esc(vHead(c.verdict))}</span>${ceil?` потолок <b>${money(ceil)}</b>`:''}${c.market?` · рынок ${money(c.market)}`:''}${c.bid?` · ваша ставка ${money(c.bid)}`:''}</div>`:''}
<div>KBB: ${c.kbb?'<b>'+money(c.kbb)+'</b>':scanState(a.kbb)}${!c.kbb&&c.kbb_est?' · прикидка ≈'+money(c.kbb_est):''}</div>
<div>Carfax: ${c.carfax?`<b>${esc(c.carfax)} · ${esc(c.carfax_score)}</b>${c.carfax_flags?' — '+esc(c.carfax_flags):''}`:scanState(a.carfax)}</div>
${a.need_miles?`<form onsubmit="event.preventDefault();scanSend({vin:'${esc(a.vin)}',miles:$('scanmiles').value})"><input id="scanmiles" inputmode="numeric" placeholder="пробег, например 125000"><button>KBB</button></form>`:''}
<div class="muted">${a.listed?'✓ в списке (как со звёздочкой) · ':''}VIN ${esc(a.vin)}${a.mac?'':' · <b class="neg">расширение на Mac сейчас не на связи</b> — KBB выполнит, когда Chrome на Mac снова заработает (команда ждёт 15 минут)'}</div>
<div class="scanacts"><button type="button" onclick="scanCamera()">📷 Следующая машина</button><button type="button" class="sec" onclick="scanToList('${esc(a.vin)}')">Показать в списке</button></div></div>`}
function scanShow(a){scanLast=a;scanRender(a);clearInterval(scanTimer);
 if(a.ok&&a.listed&&(!(a.car||{}).kbb&&/^запрошен/.test(a.kbb||'')||!(a.car||{}).carfax&&/^в очереди/.test(a.carfax||''))){let n=0;scanTimer=setInterval(()=>scanPoll(++n),20000)}}
async function scanPoll(n){const a=scanLast;if(!a||n>18||$('scansheet').hidden){clearInterval(scanTimer);return}
 try{const d=await (await fetch('/api/rows?q='+encodeURIComponent(a.vin))).json(),x=(d.rows||[])[0];if(!x)return;
  const c=a.car||{};Object.assign(c,{kbb:x.kbb_private_party_usd||'',kbb_est:x.kbb_estimate_usd||'',carfax:x.carfax_grade||(x.carfax?'есть':''),carfax_score:x.carfax_score||'',
   carfax_flags:x.carfax_flags||'',verdict:x.calc_verdict||c.verdict,ceiling:x.calc_max_bid_if_defect_usd||x.calc_max_bid_usd||c.ceiling,market:x.market_estimate_usd||c.market});
  a.car=c;scanRender(a);if(c.kbb&&c.carfax)clearInterval(scanTimer)}catch(e){}}
function scanToList(vin){scanClose();$('q').value=vin;searchNow()}
/* «🧾 Купили» у машины: в «Мои покупки» (машина, площадка, лот, пробег, цена итога) — Carfax и PDF для клиента придут сами. */
function shownByVin(v){return ((lastData&&lastData.rows)||[]).find(x=>x.vin===v)||{vin:v}}
async function boughtIt(b,x){const price=x.auction_result_price||x.my_proxy_usd||'';
 try{const r=await (await fetch('/api/purchases',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({add:x.vin,car:[x.year,x.make,x.model,x.trim].filter(Boolean).join(' '),
  auction:[x.auction,x.location].filter(Boolean).join(' '),lot:x.lot_number||'',miles:x.odometer_miles||'',price})})).json();
  if(r.ok){b.textContent='🧾 ✓ в моих покупках';b.disabled=true;toast('В «Мои покупки»: Carfax придёт сам и сохранится в PDF')}else toast(r.error||'Не вышло',true)}catch(e){toast('Нет связи с программой',true)}}
/* Приложение «Аукцион: заметки» (Android): живой сканер штрихкодов Google вместо фото (window.Native.scan → onScan),
   а его кнопка «📷 Скан VIN» открывает это окно с #scan=<штрихкод> (сразу карточка) или #scan (ввести VIN / лот). */
const NATIVE_SCAN=!!(window.Native&&window.Native.scan);
function scanCamera(){if(NATIVE_SCAN)window.Native.scan();else{const f=$('scanfile');if(f)f.click()}}
window.onScan=t=>{if(!t)return;scanOpen();$('scantext').value=t;scanSend({text:t})};
window.onScanError=m=>{if(!m)return;const o=$('scanout');if(o)o.innerHTML=`<p class="neg">${esc(m)}</p>`};
function scanFromHash(){const m=/^#scan(?:=(.*))?$/.exec(location.hash||'');if(!m)return;history.replaceState(null,'',location.pathname+location.search);
 scanOpen();let t='';try{t=m[1]?decodeURIComponent(m[1]):''}catch(e){t=m[1]||''}if(t){$('scantext').value=t;scanSend({text:t})}else $('scantext').focus()}
window.addEventListener('hashchange',scanFromHash);scanFromHash();
/* Кнопки фильтров (мои ставки, Беру, без фото, модели …) — отзываются сразу: нажатая подсвечивается, список приглушён до ответа. */
document.addEventListener('click',e=>{const b=e.target.closest('.sortbar button.tab,#modelbtns button,button.tab[onclick^="set"]');if(!b)return;
 b.classList.toggle('on');b.classList.add('wait');document.body.classList.add('busy')},true);
</script></body></html>"""


if __name__ == "__main__":
    raise SystemExit(main())
