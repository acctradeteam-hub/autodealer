"""«🔑 Нужен ключ» (Oceanside) и камера заднего вида — по VIN и по отметкам с осмотра.

На Oceanside CarMax забирает ключи у машин с кнопкой Start/Stop (бесключевой запуск): на осмотре ключ нужно попросить.
Узнаём, у какой машины кнопка:
1. Отметка на осмотре в приложении на телефоне: «Кнопка Start/Stop» / «Ключ в замке» — для этой машины, и запоминается
   для такой же машины (год, марка, модель, комплектация): следующие такие на Oceanside получат пометку сами.
2. Бесплатный расшифровщик VIN NHTSA (vPIC, vpic.nhtsa.dot.gov): поле «Keyless Ignition: Standard». Он знает не все
   машины: пусто — значит «неизвестно», а не «нет» (2014 Mazda6 Grand Touring — пусто, а кнопка есть).
3. Отметки на осмотре похожих машин (05.12): та же модель и комплектация ±2 года (решает ближайший год), или та же модель
   ±1 год, если все отметки одинаковые.
4. Справочник программы — модели, где кнопка стоит всегда (START_RULES): гибриды Toyota / Lexus (кнопка POWER), Prius,
   Mazda6 с 2014, электромобили (Tesla — ключ-карта, Leaf, Volt / Bolt) и т.д.
Ничего не знаем, а машина 2010 года и новее — пишем «🔑? не знаю, кнопка или ключ»: раньше молчали, и это выглядело
как «ключ в замке».
Камера заднего вида: отметка на осмотре («Камера есть» / «Камера нет»); подсказка — по VIN (vPIC) или по году
(с мая 2018 камера обязательна на всех новых машинах в США).
VIN уходят в NHTSA (это номера машин с торгов, не ваши данные); ответы хранятся в data/vin_features.json.
"""

from __future__ import annotations

import json
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .paths import DATA_DIR

CACHE_PATH = DATA_DIR / "vin_features.json"       # VIN → {"keyless": "Standard" | "", "camera": …, "at": …}
START_PATH = DATA_DIR / "start_types.json"         # «год марка модель комплектация» → {VIN: "push" | "key"} — с осмотра
VPIC_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVINValuesBatch/"
KEY_PLACES = ("Oceanside",)                         # где CarMax забирает ключи у машин с кнопкой Start/Stop
BATCH = 50                                          # VIN за один запрос (предел vPIC)
PUSH_TAG, KEY_TAG = "Кнопка Start/Stop", "Ключ в замке"
UNKNOWN_FROM_YEAR = 2010                            # с этого года кнопка Start/Stop встречается часто — «не знаю» пишем
# Кнопка Start/Stop стоит у модели всегда: (марка, модель — regex по «модель комплектация», годы от–до, почему).
START_RULES = (
    (("toyota", "lexus"), r"hybrid|prius|\b(?:ct|es|gs|hs|is|ls|nx|rx|ux)\s?\d{3}h\b", 2004, 9999, "гибрид Toyota / Lexus — кнопка POWER"),
    (("mazda",), r"^mazda\s?6\b", 2014, 9999, "Mazda6 с 2014 — кнопка у всех комплектаций"),
    (("mazda",), r"^mazda\s?3\b", 2014, 9999, "Mazda3 с 2014 — кнопка"),
    (("mazda",), r"^cx-?5\b.*\b(?:touring|grand|signature|carbon)", 2013, 9999, "Mazda CX-5 Touring / Grand Touring — кнопка"),
    (("lexus",), r"^is\b", 2006, 9999, "Lexus IS с 2006 — кнопка"),
    (("lexus",), r"^gs\b", 2006, 9999, "Lexus GS с 2006 — кнопка"),
    (("lexus",), r"^rx\b", 2010, 9999, "Lexus RX с 2010 — кнопка"),
    (("lexus",), r"^es\b", 2007, 9999, "Lexus ES с 2007 — кнопка"),
    (("lexus",), r".", 2013, 9999, "Lexus с 2013 — кнопка"),
    (("toyota",), r"^avalon\b", 2013, 9999, "Toyota Avalon с 2013 — кнопка"),
    (("honda",), r"^accord\b(?!\s*crosstour)", 2018, 9999, "Honda Accord с 2018 — кнопка у всех комплектаций"),
    (("tesla",), r".", 2008, 9999, "Tesla — ключ-карта / брелок, без них не открыть и не поехать"),
    (("nissan",), r"^leaf\b", 2011, 9999, "Nissan Leaf — кнопка POWER"),
    (("chevrolet",), r"^(?:volt|bolt)\b", 2011, 9999, "Chevrolet Volt / Bolt — кнопка POWER"),
    (("honda",), r"^clarity\b", 2017, 9999, "Honda Clarity — кнопка POWER"),
)
CAMERA_YES, CAMERA_NO = "Камера есть", "Камера нет"
_lock = threading.Lock()
_mem: dict[str, tuple[float, dict]] = {}


def _ctx() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _read(path: Path) -> dict:
    """JSON-файл с кэшем по времени изменения (читается при каждой строке окна — должно быть быстро)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    hit = _mem.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    _mem[str(path)] = (mtime, data if isinstance(data, dict) else {})
    return _mem[str(path)][1]


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def decode(vins: list[str], fetch=None, timeout: float = 40) -> int:
    """Расшифровать VIN в NHTSA (по 50 за запрос) и запомнить кнопку Start/Stop и камеру. → сколько VIN записано."""
    wanted = [v.upper() for v in dict.fromkeys(vins) if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", str(v).upper())]
    if not wanted:
        return 0

    def http(batch: list[str]) -> list[dict]:
        body = urllib.parse.urlencode({"DATA": ";".join(batch), "format": "json"}).encode()
        req = urllib.request.Request(VPIC_URL, data=body, headers={"User-Agent": "lot-analyzer"})
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as resp:
            return json.loads(resp.read() or b"{}").get("Results") or []
    get = fetch or http
    done = 0
    for i in range(0, len(wanted), BATCH):
        try:
            results = get(wanted[i:i + BATCH])
        except Exception:  # нет сети / NHTSA не ответил — в следующий раз
            break
        with _lock:
            cache = dict(_read(CACHE_PATH))
            for d in results:
                vin = str(d.get("VIN") or "").upper()
                if not vin:
                    continue
                cache[vin] = {"keyless": str(d.get("KeylessIgnition") or ""), "camera": str(d.get("RearVisibilitySystem") or d.get("BackupCamera") or ""),
                              "engine": _engine_text(d), "at": time.time()}
                done += 1
            _write(CACHE_PATH, cache)
    return done


def _engine_text(d: dict) -> str:
    """Двигатель из NHTSA одной строкой, как в Carfax: «3.5L V6» (ремень ГРМ или цепь — config/maintenance.json)."""
    if re.search(r"electric", str(d.get("FuelTypePrimary") or ""), re.I) and not d.get("DisplacementL"):
        return "Electric"
    try:
        litres = float(d.get("DisplacementL") or 0)
    except ValueError:
        litres = 0.0
    cyl = str(d.get("EngineCylinders") or "").strip()
    conf = str(d.get("EngineConfiguration") or "").lower()
    letter = "V" if conf.startswith("v") else "H" if "opposed" in conf or "boxer" in conf else "I" if conf else ("I" if cyl in ("3", "4", "5") else "V" if cyl else "")
    text = f"{litres:.1f}L {letter}{cyl}".strip() if litres and cyl else ""
    model = str(d.get("EngineModel") or "").strip()
    return f"{text} {model}".strip() if text else model


def engine(row: dict) -> str:
    """Двигатель машины по VIN (NHTSA): «2.4L I4 K24Z7»; '' — ещё не расшифровали."""
    return str(_read(CACHE_PATH).get(str(row.get("vin") or "").upper(), {}).get("engine") or "")


def model_key(row: dict) -> str:
    return " ".join(" ".join(str(row.get(k, "")) for k in ("year", "make", "model", "trim")).lower().split())


def learn(row: dict, tags: list[str]) -> None:
    """Отметка с осмотра «Кнопка Start/Stop» / «Ключ в замке» — запомнить для такой же машины."""
    kind = "push" if PUSH_TAG in tags else "key" if KEY_TAG in tags else ""
    vin, key = str(row.get("vin") or "").upper(), model_key(row)
    if not vin or not key.strip():
        return
    with _lock:
        data = _read(START_PATH)
        current = (data.get(key) or {}).get(vin, "")
        if current == kind:
            return
        data = json.loads(json.dumps(data))
        votes = data.setdefault(key, {})
        if kind:
            votes[vin] = kind
        else:
            votes.pop(vin, None)
        _write(START_PATH, data)


def _year(row: dict) -> int:
    try:
        return int(str(row.get("year") or "0")[:4])
    except ValueError:
        return 0


def _similar(row: dict) -> tuple[str, str]:
    """Отметки на осмотре похожих машин: та же модель и комплектация ±2 года — решает ближайший год (ничья — кнопка:
    лишний раз попросить ключ дешевле, чем приехать и не завести); та же модель ±1 год — только если все отметки одинаковые."""
    year, key = _year(row), model_key(row)
    if not year or len(key) < 6:
        return "", ""
    rest = key[5:] if key[:4].isdigit() else key                     # «mazda mazda6 i grand touring»
    words = rest.split()
    family = " ".join(words[:2])                                      # марка + первое слово модели: «mazda mazda6»
    same_trim: dict[int, list[str]] = {}
    same_model: list[tuple[str, str]] = []
    for k, votes in _read(START_PATH).items():
        if not (k[:4].isdigit() and isinstance(votes, dict) and votes):
            continue
        dy = abs(int(k[:4]) - year)
        if k[5:] == rest and 0 < dy <= 2:
            same_trim.setdefault(dy, []).extend(votes.values())
        if dy <= 1 and k != key and k[5:].split()[:2] == family.split() and ("hybrid" in k) == ("hybrid" in key):
            same_model += [(v, k) for v in votes.values()]
    if same_trim:
        votes = same_trim[min(same_trim)]
        return ("push" if votes.count("push") * 2 >= len(votes) else "key"), "по осмотру такой же машины соседнего года"
    kinds = {v for v, _ in same_model}
    if len(kinds) == 1:
        return kinds.pop(), "по осмотру похожей машины (" + ", ".join(sorted({k for _, k in same_model}))[:80] + ")"
    return "", ""


def _rule(row: dict) -> tuple[str, str]:
    make, year = str(row.get("make") or "").strip().lower(), _year(row)
    text = f"{row.get('model', '')} {row.get('trim', '')}".strip().lower()
    for makes, rx, y1, y2, why in START_RULES:
        if make in makes and y1 <= year <= y2 and re.search(rx, text):
            return "push", f"справочник программы: {why}"
    return "", ""


def start_type(row: dict) -> tuple[str, str]:
    """Запуск: ("push" | "key" | "", откуда знаем). Порядок: отметка на осмотре этой машины → такой же машины → NHTSA
    по VIN → похожих машин → справочник моделей."""
    mark = row.get("phone_start", "")
    if mark:
        return ("push" if mark == "кнопка" else "key"), "отмечено на осмотре"
    votes = list((_read(START_PATH).get(model_key(row)) or {}).values())
    if votes:
        push = votes.count("push")
        return ("push" if push * 2 >= len(votes) else "key"), "по осмотру такой же машины"
    if (_read(CACHE_PATH).get(str(row.get("vin") or "").upper()) or {}).get("keyless", "").lower() == "standard":
        return "push", "по VIN (NHTSA)"
    kind, why = _similar(row)
    if kind:
        return kind, why
    return _rule(row)


def at_key_place(row: dict) -> bool:
    text = f"{row.get('place', '')} {row.get('location', '')}".lower()
    return any(p.lower() in text for p in KEY_PLACES)


def key_note(row: dict) -> str:
    """«🔑 Нужен ключ …» — только для Oceanside и только у машин с кнопкой Start/Stop. Не знаем, а машина 2010+ —
    «🔑? …»: проверить на месте (раньше молчали — выглядело как «ключ в замке»)."""
    if not at_key_place(row):
        return ""
    kind, source = start_type(row)
    if kind == "push":
        return f"🔑 Нужен ключ: кнопка Start/Stop — попросите ключ у CarMax ({source})"
    if not kind and _year(row) >= UNKNOWN_FROM_YEAR:
        return "🔑? Кнопка или ключ — не знаю: если кнопка Start/Stop — попросите ключ у CarMax; отметьте на осмотре"
    return ""


def camera(row: dict) -> str:
    """Камера заднего вида: отметка с осмотра, иначе подсказка (по VIN или по году)."""
    mark = row.get("phone_camera", "")
    if mark:
        return mark
    if (_read(CACHE_PATH).get(str(row.get("vin") or "").upper()) or {}).get("camera", "").lower() == "standard":
        return "есть (по VIN)"
    try:
        if int(str(row.get("year") or "0")[:4]) >= 2019:
            return "есть (с 2018 обязательна)"
    except ValueError:
        pass
    return ""


def warm(get_rows, every: int = 900, first: int = 60) -> threading.Thread:
    """В фоне: VIN машин, которые вы будете смотреть (торги впереди), — в NHTSA, раз в 15 минут, только новые."""
    def loop() -> None:
        time.sleep(first)
        while True:
            try:
                cache = _read(CACHE_PATH)
                vins = [str(r.get("vin") or "").upper() for r in get_rows()]
                todo = [v for v in dict.fromkeys(vins) if v and (v not in cache or "engine" not in cache[v])][:500]   # + двигатель у старых
                if todo:
                    decode(todo)
            except Exception:  # нет сети, файл занят — в следующий раз
                pass
            time.sleep(every)
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread
