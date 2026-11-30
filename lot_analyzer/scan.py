"""Скан машины на площадке с телефона: увидели интересную машину — она в списке, KBB и Carfax запрошены сами.

Как узнать машину (одна кнопка «📷» в окне программы на телефоне):
  * фото штрихкода VIN на стойке водительской двери — фото уходит на Mac, программа читает штрихкод (zxing-cpp);
  * текстом: VIN целиком или его хвост (с таблички под стеклом — Google Lens → «Копировать» → вставить);
  * номер лота с наклейки CarMax на стекле: «B54», «B-54», «B/54».
Ошибки распознавания исправляются: буквы, которых в VIN не бывает (O, Q, I), — на 0 и 1; девятый знак VIN —
контрольный, и если он не сходится, программа ищет лот, VIN которого отличается одним-двумя знаками
(0/D, 5/S, 8/B, 2/Z, 6/G, U/V — частые путаницы). Штрихкод импортных машин бывает с лишней «I» впереди — её убираем.

Если машины нет среди лотов (страницы этой площадки не сохранены, машина не с CarMax), VIN расшифровывает
бесплатный сервис NHTSA (vpic.nhtsa.dot.gov — год, марка, модель, комплектация); пробег вводите сами.
"""

from __future__ import annotations

import io
import json
import re
import time
import urllib.request

from .paths import DATA_DIR

SCANS_PATH = DATA_DIR / "scans.json"          # {VIN: {at, how, place, lot, title, miles}} — что сканировали на площадке
VPIC_PATH = DATA_DIR / "vpic.json"            # расшифровки VIN от NHTSA (кэш: один VIN — один запрос)
VPIC_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json"
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
_VAL = {**{str(d): d for d in range(10)}, **dict(zip("ABCDEFGH", range(1, 9))), **dict(zip("JKLMN", range(1, 6))), "P": 7, "R": 9,
        **dict(zip("STUVWXYZ", range(2, 10)))}
_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
# Частые путаницы распознавания текста и плохого штрихкода: знак → чем он мог быть на самом деле.
CONFUSE = {"0": "D", "D": "0", "5": "S", "S": "5", "8": "B", "B": "8", "2": "Z", "Z": "2", "6": "G", "G": "6", "U": "V", "V": "U"}
LOT_RE = re.compile(r"^\s*(?:LOT\s*|RUN\s*)?([A-Z])\s*[-/#. ]?\s*(\d{1,4})\s*$", re.I)


def check_ok(vin: str) -> bool:
    """Контрольный (девятый) знак VIN сходится. Так у всех машин для США и Канады с 1981 года."""
    if not VIN_RE.fullmatch(vin or ""):
        return False
    total = sum(_VAL[c] * w for c, w in zip(vin, _WEIGHTS)) % 11
    return vin[8] == ("X" if total == 10 else str(total))


def clean(text: str) -> str:
    """Только буквы и цифры, заглавные; O и Q → 0, I → 1 (в VIN этих букв не бывает)."""
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper()).translate(str.maketrans("OQI", "001"))


def vins_in(text: str) -> list[str]:
    """VIN из строки (штрихкод, вставленный текст): сначала те, у которых сходится контрольный знак."""
    raw = re.sub(r"[^A-Z0-9]", "", str(text or "").upper())
    if raw.startswith("I") and len(raw) == 18:        # штрихкод на стойке у импортных машин: «I» + VIN
        raw = raw[1:]
    found: list[str] = []
    for s in (raw, clean(raw)):
        for i in range(0, max(0, len(s) - 16)):
            part = s[i:i + 17]
            if VIN_RE.fullmatch(part) and part not in found:
                found.append(part)
    return sorted(found, key=lambda v: not check_ok(v))


def fixes(vin: str) -> list[str]:
    """VIN с одной исправленной путаницей, у которых сходится контрольный знак (если сам VIN не сходится)."""
    if check_ok(vin):
        return [vin]
    out = []
    for i, c in enumerate(vin):
        alt = CONFUSE.get(c)
        if alt:
            v = vin[:i] + alt + vin[i + 1:]
            if check_ok(v):
                out.append(v)
    return out


def lot_ref(text: str) -> str:
    """Номер лота с наклейки CarMax: «B54», «b-54», «B/54» → «B/54»; не номер лота — ""."""
    m = LOT_RE.match(str(text or ""))
    return f"{m.group(1).upper()}/{int(m.group(2))}" if m else ""


def _lot_key(lot: str) -> str:
    m = re.match(r"^\s*([A-Z])\s*[-/ ]?\s*0*(\d+)\s*$", str(lot or "").upper())
    return f"{m.group(1)}/{m.group(2)}" if m else str(lot or "").upper().strip()


def _place_ok(row: dict, place: str) -> bool:
    """Лот на этой площадке: «Murrieta», «CarMax Murrieta» и «Murrieta, CA» — одно и то же."""
    want = re.sub(r"^(carmax|manheim)\s+", "", str(place or "").strip().lower()).split(",")[0].strip()
    return not want or want in f"{row.get('location', '')} {row.get('auction', '')}".lower()


def match(texts: list[str], rows: list[dict], place: str = "") -> dict:
    """Найти машину среди лотов. Ответ: how — vin / vin-fixed / tail / lot / "" (не нашли);
    row — строка лота; choices — несколько подходящих лотов (выбрать на телефоне); vin — VIN для Carfax и NHTSA;
    note — что исправили."""
    by_vin = {str(r.get("vin", "")).upper(): r for r in rows if r.get("vin")}
    texts = [t for t in (str(x or "").strip() for x in texts) if t]
    # 1. Номер лота с наклейки на стекле.
    for t in texts:
        lot = lot_ref(t)
        if lot:
            same = [r for r in rows if _lot_key(r.get("lot_number", "")) == lot]
            here = [r for r in same if _place_ok(r, place)] or same
            if len(here) == 1:
                return {"how": "lot", "row": here[0], "vin": str(here[0].get("vin", "")).upper(), "choices": [], "note": ""}
            if here:
                return {"how": "", "row": None, "vin": "", "choices": here[:12], "note": f"лот {lot} есть на нескольких площадках — выберите"}
            return {"how": "", "row": None, "vin": "", "choices": [], "note": f"лота {lot} нет среди сохранённых лотов"}
    # 2. VIN целиком.
    candidates: list[str] = []
    for t in texts:
        candidates += [v for v in vins_in(t) if v not in candidates]
    for v in candidates:
        if v in by_vin:
            return {"how": "vin", "row": by_vin[v], "vin": v, "choices": [], "note": ""}
    for v in candidates:
        for f in fixes(v):
            if f in by_vin:
                return {"how": "vin-fixed", "row": by_vin[f], "vin": f, "choices": [], "note": f"исправлено распознавание: {v} → {f}"}
    for v in candidates:                       # отличается одним-двумя знаками от VIN лота (в пределах площадки — надёжнее)
        near = [k for k in by_vin if sum(a != b for a, b in zip(k, v)) <= 2 and _place_ok(by_vin[k], place)]
        if len(near) == 1:
            return {"how": "vin-fixed", "row": by_vin[near[0]], "vin": near[0], "choices": [], "note": f"исправлено распознавание: {v} → {near[0]}"}
    if candidates:
        best = next((v for v in candidates if check_ok(v)), "") or next(iter(fixes(candidates[0])), "") or candidates[0]
        return {"how": "", "row": None, "vin": best, "choices": [], "note": "" if check_ok(best) else "VIN не сходится по контрольному знаку — проверьте"}
    # 3. Хвост VIN (6–16 знаков, цифр не меньше четырёх).
    for t in texts:
        tail = clean(t)
        if 6 <= len(tail) <= 16 and sum(c.isdigit() for c in tail) >= 4:
            hit = [r for k, r in by_vin.items() if k.endswith(tail)]
            here = [r for r in hit if _place_ok(r, place)] or hit
            if len(here) == 1:
                return {"how": "tail", "row": here[0], "vin": str(here[0].get("vin", "")).upper(), "choices": [], "note": ""}
            if here:
                return {"how": "", "row": None, "vin": "", "choices": here[:12], "note": f"…{tail} — несколько машин, выберите"}
            return {"how": "", "row": None, "vin": "", "choices": [], "note": f"…{tail} — нет среди сохранённых лотов"}
    return {"how": "", "row": None, "vin": "", "choices": [], "note": "не похоже ни на VIN, ни на номер лота"}


def decode_image(data: bytes) -> tuple[list[str], str]:
    """Штрихкоды на фото (1D — Code 39 / 128 на стойке двери, 2D — QR / Data Matrix). (тексты, ошибка)."""
    try:
        import zxingcpp
        from PIL import Image, ImageOps
    except ImportError:
        return [], "на Mac нет библиотеки для штрихкодов — перезапустите программу (start_window.command поставит её сам)"
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img).convert("L")
        if max(img.size) > 4200:
            img.thumbnail((4200, 4200))
        found = zxingcpp.read_barcodes(img)
        # Штрихкод мелкий (сфотографировали издалека или телефон сжал фото): тонкие штрихи слились —
        # увеличенное фото читается (проверено: 2 px на штрих не читается, после ×1.5 — читается).
        for k in (1.5, 2.0):
            if found or max(img.size) * k > 6400:
                break
            found = zxingcpp.read_barcodes(img.resize((int(img.width * k), int(img.height * k)), Image.LANCZOS))
    except Exception as err:  # битое фото, не картинка
        return [], f"фото не прочиталось: {err}"
    return [b.text for b in found if getattr(b, "text", "")], ""


def _load(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def _save(path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(path)


def vpic(vin: str, timeout: float = 8.0) -> dict:
    """Год, марка, модель, комплектация по VIN (NHTSA, бесплатно). {} — не расшифровался или нет связи."""
    cache = _load(VPIC_PATH)
    if vin in cache:
        return cache[vin]
    try:
        with urllib.request.urlopen(VPIC_URL.format(vin=vin), timeout=timeout) as resp:
            res = (json.loads(resp.read().decode("utf-8")).get("Results") or [{}])[0]
    except Exception:  # нет связи, сервис не ответил
        return {}
    out = {"year": str(res.get("ModelYear") or "").strip(), "make": str(res.get("Make") or "").strip().title(),
           "model": str(res.get("Model") or "").strip(), "trim": str(res.get("Trim") or res.get("Series") or "").strip()}
    if not (out["year"] and out["make"] and out["model"]):
        return {}
    cache[vin] = out
    _save(VPIC_PATH, cache)
    return out


def load_scans() -> dict:
    return _load(SCANS_PATH)


def save_scan(vin: str, info: dict) -> None:
    data = load_scans()
    data[vin] = {**data.get(vin, {}), **info, "at": time.time()}
    _save(SCANS_PATH, data)
