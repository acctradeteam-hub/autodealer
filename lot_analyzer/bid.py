"""Расчёт максимальной ставки по лоту.

Идея: от ожидаемой цены продажи отнимаем всё, что машина будет стоить сверх
ставки (сборы аукциона, ремонт, детейлинг, смог, доставка, содержание, резерв)
и целевую прибыль. Остаток — сколько можно заплатить «всё включено». Потолок
ставки — наибольшая ставка, при которой ставка + сборы аукциона в него влезают
(сбор зависит от ставки ступенями, поэтому потолок ищется перебором).

Все суммы и проценты — в config/costs.json. Отдельный запуск для одной машины:
    python3 -m lot_analyzer.bid --sale 8500 --auction Manheim --carfax "1 accident, 3 owners"
"""

from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from .market import HEAVY as _HEAVY
from .normalize import parse_money, squeeze

DEFAULT_COSTS_PATH = Path("config/costs.json")

# Ключи строки таблицы, которые этот модуль заполняет.
CALC_KEYS = ("sale_estimate_usd", "calc_max_bid_usd", "calc_costs_usd", "calc_profit_usd", "calc_verdict", "calc_breakdown")


def load_costs(path: Path = DEFAULT_COSTS_PATH) -> dict:
    """Читает настройки расходов; пояснения (ключи с «_») отбрасываются."""
    with Path(path).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return {key: value for key, value in data.items() if not key.startswith("_")}


# ---------------------------------------------------------------- история машины

# Слова перед находкой, которые её отменяют: «No accidents reported», «без ДТП».
_NEGATION = re.compile(r"(\bno\b|\bnot\b|\bnone\b|\bwithout\b|\bzero\b|\b0\b|\bбез\b|\bнет\b|\bне\b)[\w\s/-]{0,20}$", re.I)

_SKIP_PATTERNS = {
    "branded_title": r"salvage|rebuilt|reconstructed|total loss|\bjunk\b|lemon|buy\s*back|non[\s-]*repairable|certificate of destruction|restored title|спасён|восстановленн",
    "odometer_problem": r"odometer (rollback|problem|discrepancy|tamper)|mileage (inconsistency|discrepancy)|rollback|скрут",
    "structural_damage": r"structural (damage|alteration)|frame damage|unibody damage|frame/unibody damage|повреждени[ея] рамы|\bрам[аы]\b",
    "airbag_deployed": r"airbags? deployed|подушк\w* (безопасности )?сработал",
    # «LR Tail Lamp: Water Damage» — влага в фонаре, не затопление машины.
    "flood": r"\bflood\b|(?<!lamp: )(?<!light: )water damage|water intrusion|затоплен|утоплен",
    "mechanical_severe": r"engine does not crank|cranks,? does not start|does not stay running|vehicle inop|does not move|coolant intermix|не заводится",
}
_SKIP_TEXT = {
    "branded_title": "брендированный титул (salvage/rebuilt/lemon…)",
    "odometer_problem": "проблема с пробегом (скрутка / расхождение)",
    "structural_damage": "повреждение рамы / кузова",
    "airbag_deployed": "срабатывали подушки безопасности",
    "flood": "затопление",
    "mechanical_severe": "не заводится / не едет / антифриз в масле",
}

# TMU (True Mileage Unknown / Not actual miles): не стоп-фактор — бывают интересные лоты, но пометка обязательна.
_TMU = r"not[\s-]*actual(\s*mile)?|\btmu\b|true mileage unknown|mileage unknown"
# Не стоп-фактор, но продать машину нельзя, пока нет титула.
_TITLE_ABSENT = r"title absent|title (delay|missing)|no title(?!\s*(issues?|problems?))|титул отсутств"
# «Title branded - not actual miles / miles exempt»: брендированный титул, как его пишет CarMax в замечаниях.
_TITLE_BRANDED = r"title\s*branded|branded\s*title|title\s*brand\b"
# Калифорния: для оформления понадобится форма REG 227 (дубликат титула).
_POSSIBLE_227 = r"(possible|app) 227|\breg[\s-]?227\b"
# Продавец пишет «не на ходу», даже если отчёт говорит обратное.
_NON_RUNNER = r"non[\s-]*runner|no runner|does not run"


def _positive_hits(text: str, pattern: str) -> list[re.Match]:
    """Находки шаблона, перед которыми нет отрицания («no», «без», «0»)."""
    hits = []
    for match in re.finditer(pattern, text, re.I):
        before = text[max(0, match.start() - 30):match.start()]
        if not _NEGATION.search(before):
            hits.append(match)
    return hits


def title_absent(text: str) -> bool:
    """«Title absent» / «Title delay» / «No title» в замечаниях аукциона (без отрицания перед ним) — титула на руках нет."""
    return bool(_positive_hits(squeeze(text or ""), _TITLE_ABSENT))


def title_trouble(row: dict[str, str], history_text: str | None = None) -> str:
    """Титул, который вам интересен меньше всего: «нет титула» (Title absent / delay / No title) или «брендированный титул»
    (salvage / rebuilt / lemon …, Title branded). Такие машины — в самом конце списка в окне. Иначе ''."""
    if history_text is None:
        history_text = input_from_row(row).history_text
    text = _words_to_digits(squeeze(" | ".join(str(x) for x in (history_text, row.get("auction_notes", ""), row.get("defects", ""),
                                                                 row.get("site_notes", "")) if x)))
    if _positive_hits(text, _TITLE_ABSENT):
        return "нет титула"
    if _positive_hits(text, _SKIP_PATTERNS["branded_title"]) or _positive_hits(text, _TITLE_BRANDED):
        return "брендированный титул"
    return ""


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "один": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5}


def _words_to_digits(text: str) -> str:
    """«Two owners, three accidents» -> «2 owners, 3 accidents»."""
    return re.sub(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b", lambda m: str(_NUMBER_WORDS[m.group(1).lower()]), text, flags=re.I)


@dataclass
class HistoryFlags:
    skip: list[str] = field(default_factory=list)          # причины «пропустить»
    discounts: dict[str, float] = field(default_factory=dict)  # название -> доля скидки
    notes: list[str] = field(default_factory=list)
    extra_days: int = 0                                     # лишние дни до продажи (оформление титула)


def title_policy(costs: dict) -> str:
    """strict — только с титулом; allow_227 — REG 227 можно, «Title Absent» нельзя; allow_all — всё, с лишними днями."""
    if costs.get("title_policy"):
        return str(costs["title_policy"])
    return "strict" if costs.get("title_required") else "allow_all"


def _title_rules(text: str, costs: dict, flags: "HistoryFlags") -> None:
    policy = title_policy(costs)
    absent = bool(_positive_hits(text, _TITLE_ABSENT))
    reg227 = bool(_positive_hits(text, _POSSIBLE_227))
    days_227 = int(costs.get("reg227_extra_days", 10))
    days_absent = int(costs.get("title_absent_extra_days", 35))
    if policy == "strict" and (absent or reg227):
        flags.skip.append("нет титула / REG 227 — режим «только с титулом»")
    elif absent and policy == "allow_227":
        flags.skip.append("нет титула на руках (Title Absent) — продать нельзя, пока его не пришлют")
    elif absent:
        flags.extra_days += days_absent
        flags.notes.append(f"нет титула на руках — продать нельзя, пока не пришлют (+{days_absent} дн. в расчёте)")
    elif reg227:
        flags.extra_days += days_227
        flags.notes.append(f"REG 227 вместо титула — продажа через дилера с REG 227, +{days_227} дн. на оформление")


def assess_history(text: str, costs: dict) -> HistoryFlags:
    """Разбирает текст истории (титул, Carfax/AutoCheck, CR, повреждения) по ключевым словам."""
    flags = HistoryFlags()
    text = _words_to_digits(squeeze(text))
    if not text:
        flags.notes.append("истории нет — проверьте Carfax")
        return flags

    if _positive_hits(text, _TMU):
        flags.notes.append("⚠ TMU — пробег не подтверждён (Not actual miles): KBB считает с этим пробегом, а покупатели платят меньше — проверьте историю пробега (Carfax) и закладывайте торг")
    skip_enabled = set(costs.get("history_skip", _SKIP_PATTERNS))
    for name, pattern in _SKIP_PATTERNS.items():
        if name in skip_enabled and _positive_hits(text, pattern):
            flags.skip.append(_SKIP_TEXT[name])

    rates = costs.get("history_discounts", {})
    count_match = re.search(r"(\d+)\s*(accidents?|дтп|аварi?\w*)", text, re.I)
    accident_hits = _positive_hits(text, r"accident|damage reported|damage history|\bдтп\b|авари")
    accident_count = 0
    if count_match:
        accident_count = int(count_match.group(1))
    elif accident_hits:
        accident_count = 1
    if accident_count >= 2:
        flags.discounts["2+ ДТП"] = rates.get("accidents_multiple", 0.15)
    elif accident_count == 1:
        if re.search(r"accidents?\s+(severe|functional|disabling)\b", text, re.I):     # Carfax: «Damage Severity: Severe»
            flags.discounts["сильное ДТП"] = rates.get("accident_severe", 0.15)
        elif re.search(r"minor|незначительн|мелк", text, re.I):
            flags.discounts["мелкое ДТП"] = rates.get("accident_minor", 0.05)
        else:
            flags.discounts["ДТП"] = rates.get("accident", 0.10)

    owners = re.search(r"(\d+)\s*(owners?|владельц\w*|влад\.)", text, re.I)
    if owners and int(owners.group(1)) >= 4:
        flags.discounts[f"{owners.group(1)} владельцев"] = rates.get("owners_4_plus", 0.03)

    if _positive_hits(text, r"rental|fleet|\btaxi\b|police|non-?personal use|аренд|такси|прокат"):
        flags.discounts["аренда/флит"] = rates.get("rental_fleet", 0.03)
    if _positive_hits(text, r"recovered theft|theft recovery|theft history|stolen vehicle|угон"):
        flags.discounts["был в угоне"] = rates.get("theft_recovery", 0.10)
    _title_rules(text, costs, flags)
    if _positive_hits(text, _NON_RUNNER):
        flags.notes.append("продавец пишет «не на ходу» — заложен резерв, проверьте на месте")
    return flags


# ---------------------------------------------------------------- сборы и ремонт


def resolve_auction(name: str, costs: dict) -> str:
    """Название аукциона из таблицы -> ключ в costs['auctions'] (или '' если нет)."""
    name = squeeze(name)
    auctions = costs.get("auctions", {})
    aliases = costs.get("auction_aliases", {})
    if name in auctions:
        return name
    if name in aliases:
        return aliases[name]
    lowered = name.lower()
    for key in auctions:
        if key.lower() in lowered:
            return key
    for alias, key in aliases.items():
        if alias.lower() in lowered:
            return key
    return ""


def _tier_fee(bid: float, tiers: list) -> float:
    """Сбор по ступенчатой сетке.

    Ступень: [до цены включительно, сбор] или [до, сбор, +за каждую $1000, свыше].
    Сбор может быть строкой с процентом: "1.25%" — доля от цены.
    """
    if not tiers:
        return 0.0
    tier = next((t for t in tiers if bid <= t[0]), tiers[-1])
    raw = tier[1]
    if isinstance(raw, str) and raw.strip().endswith("%"):
        fee = bid * float(raw.strip().rstrip("%")) / 100
    else:
        fee = float(raw)
    if len(tier) >= 4 and bid > tier[3]:
        # «$445 + $10 за каждую $1K свыше $7K». Неполную тысячу считаем целой —
        # лучше переоценить сбор на $10, чем недооценить.
        fee += float(tier[2]) * math.ceil((bid - tier[3]) / 1000)
    return fee


def auction_fee(bid: float, auction: str, costs: dict) -> float:
    """Сборы покупателя при данной ставке: основная сетка + доп. сетки + фиксированные сборы."""
    config = costs.get("auctions", {}).get(auction)
    if not config:
        return 0.0
    fee = _tier_fee(bid, config.get("fee_tiers") or [])
    fee += sum(_tier_fee(bid, tiers) for tiers in config.get("extra_fee_tiers", {}).values())
    return fee + sum(float(v) for v in config.get("extra_fees_usd", {}).values())


def grade_recon(grade: float | None, auction: str, costs: dict) -> float:
    """Надбавка к ремонту по CR grade (шкала 0–5): чем ниже оценка, тем больше вложений."""
    cfg = costs.get("recon_by_grade") or {}
    if grade is None or not cfg.get("steps"):
        return 0.0
    names = [a.lower() for a in cfg.get("auctions", [])]
    if names and not any(n in (auction or "").lower() for n in names):
        return 0.0
    for floor, amount in sorted(cfg["steps"], key=lambda x: -float(x[0])):
        if grade >= float(floor):
            return float(amount)
    return 0.0


def estimate_recon(text: str, costs: dict) -> tuple[float, list[str]]:
    """Ремонт по умолчанию: базовый резерв + надбавки за найденные неисправности.

    recon_keywords — регулярные выражения (ищутся с начала слова), каждое
    считается один раз. Отдельно: коды OBD и протектор шин из отчёта ACV.
    """
    total = float(costs.get("recon_default_usd", 0))
    found: list[str] = []
    for pattern, amount in costs.get("recon_keywords", {}).items():
        if _positive_hits(text, r"\b(?:" + pattern + ")"):
            total += float(amount)
            found.append(f"{pattern.split('|')[0]} +{amount:g}")

    codes = sorted(set(re.findall(r"\b[PBCU][0-3][0-9A-F]{3}\b", text)))
    per_code = float(costs.get("obd_code_usd", 0))
    if codes and per_code:
        total += per_code * len(codes)
        found.append(f"коды OBD ×{len(codes)} +{per_code * len(codes):g}")

    worn = [int(d) for d in re.findall(r"(\d{1,2})\s*/\s*32", text) if int(d) <= int(costs.get("tire_min_32nds", 4))]
    tire_usd = float(costs.get("tire_usd", 0))
    if worn and tire_usd:
        total += tire_usd * len(worn)
        found.append(f"шины ×{len(worn)} +{tire_usd * len(worn):g}")
    return total, found


def target_profit(sale: float, costs: dict) -> float:
    """Цель прибыли: ступени profit_tiers [[цена продажи до, $ или доля]], иначе большее из $ и %."""
    for upto, value in costs.get("profit_tiers") or []:
        if sale <= float(upto):
            value = float(value)
            return sale * value if value < 1 else value
    return max(float(costs.get("profit_min_usd", 0)), sale * float(costs.get("profit_min_pct_of_sale", 0)))


def win_chance(bid: float, base: float, points: list) -> float | None:
    """Доля лотов, ушедших не дороже bid, по точкам распределения [[цена ÷ база, накопленная доля], …]."""
    if not base or not points:
        return None
    ratio = bid / base
    pts = sorted((float(r), float(q)) for r, q in points)
    if ratio <= pts[0][0]:
        return pts[0][1] * ratio / pts[0][0] if pts[0][0] else 0.0
    for (r1, q1), (r2, q2) in zip(pts, pts[1:]):
        if ratio <= r2:
            return q1 + (q2 - q1) * (ratio - r1) / (r2 - r1)
    return pts[-1][1]


def transport_cost(location: str, costs: dict) -> float:
    """Доставка: по площадке из transport_by_location (дальние аукционы), иначе transport_usd."""
    lowered = (location or "").lower()
    for place, amount in (costs.get("transport_by_location") or {}).items():
        if place.lower() in lowered:
            return float(amount)
    state = re.search(r",\s*([A-Z]{2})\b", location or "")
    if state and state.group(1) != costs.get("home_state", "CA"):
        return float(costs.get("transport_out_of_state_usd", 0))   # другой штат, цена не задана — оценка
    return float(costs.get("transport_usd", 0))


def dmv_fees(text: str) -> float:
    """Долги DMV из объявлений CarMax: «Dmv $71», «Dmv fee $144» — платит покупатель."""
    amounts = {int(m) for m in re.findall(r"\bdmv(?:\s*fees?)?\s*\$\s?(\d{1,5})", text, re.I)}
    return float(sum(amounts))


def market_config(auction: str, costs: dict, location: str = "") -> dict:
    """Доли рынка для аукциона: общие costs["market"] + поправки costs["market_by_auction"][аукцион].

    На Manheim MMR — это и есть средняя цена его же торгов, поэтому там база — MMR
    («prefer": "mmr"), а не KBB, как у CarMax. Если у площадки накоплены свои итоги торгов
    (costs["market_by_location"], считает окно по data/auction_results.csv) — берутся они.
    """
    market = dict(costs.get("market") or {})
    overrides = costs.get("market_by_auction") or {}
    key = resolve_auction(auction, costs) or squeeze(auction)
    for name, extra in overrides.items():
        if name.startswith("_"):
            continue
        if name == key or name.lower() in (auction or "").lower():
            market.update(extra)
            break
    place = (location or "").lower()
    for name, own in (costs.get("market_by_location") or {}).items():
        # «CA - Manheim California» не должна совпасть с «Manheim Southern California» — сравниваем концовку;
        # CarMax: «Chino, CA» ↔ площадка «Chino».
        low = name.lower()
        if place and (place.endswith(low) or place == low or place.startswith(low + ",")):
            if "median" in own:
                market.update({"mmr_clean": own["median"], "mmr_bands": own["bands"], "mmr_clean_curve": own["curve"],
                               "note": f"по итогам торгов {name}: {own['n']} продаж"})
            for kind in ("clean", "heavy"):
                if own.get(f"kbb_{kind}"):
                    market[f"kbb_{kind}"] = own[f"kbb_{kind}"]
                    market[f"kbb_{kind}_curve"] = own[f"kbb_{kind}_curve"]
                    market["kbb_note"] = f"по вашим итогам {name}: {own.get('n_kbb_clean', 0)} продаж без тяжёлых дефектов"
            break
    return market


def kbb_share(kbb: float, kind: str, market: dict, costs: dict) -> tuple[float, float, str]:
    """Доля от KBB для машины такой цены (costs: kbb_price_bands): дешёвые на торгах уходят дешевле относительно KBB,
    дорогие — дороже. → (доля, во сколько раз она отличается от одной доли market[kbb_kind] — для кривой шанса, пояснение).
    Своя доля площадки (по вашим итогам) — поправляется во столько же раз, во сколько диапазон отличается от средней."""
    flat = float(market.get(f"kbb_{kind}") or 0)
    cfg = costs.get("kbb_price_bands") or {}
    band = next((float(share) for upper, share in cfg.get(kind) or [] if kbb < float(upper)), None)
    if not flat or band is None or not kbb:
        return flat, 1.0, ""
    upper = next(float(u) for u, _ in cfg[kind] if kbb < float(u))
    where = f"KBB до {_usd(upper)}" if upper < 9_000_000 else "дорогие"
    if market.get("kbb_note") and cfg.get(f"base_{kind}"):
        share = round(flat * band / float(cfg[f"base_{kind}"]), 3)
        note = f"доля площадки с поправкой по цене ({where})"
    else:
        share = band
        note = f"по цене машины ({where})"
    return share, share / flat, note


def _kbb_curve(points: list, kbb: float, kind: str, market: dict, costs: dict) -> list:
    """Кривая шанса выиграть — сдвинута так же, как доля от KBB по цене машины."""
    _, factor, _ = kbb_share(kbb, kind, market, costs)
    return [[float(r) * factor, q] for r, q in points] if factor != 1.0 else points


def _market_base(data: "BidInput", market: dict) -> str:
    """Какая база у доли рынка: «kbb» или «mmr»."""
    if market.get("prefer") == "mmr" and data.mmr and market.get("mmr_clean"):
        return "mmr"
    return "kbb" if data.kbb_private_party and market.get("kbb_clean") else "mmr"


def expected_market_price(data: "BidInput", costs: dict) -> tuple[float | None, str]:
    """Сколько обычно платят на торгах за такую машину: KBB (или MMR) × доля из истории результатов.

    Доли — в costs["market"], их пересчитывает `python3 -m lot_analyzer.market … --update-config`.
    Машины с тяжёлыми дефектами (коробка, мотор, рама, титул) уходят дешевле — для них своя доля.
    """
    market = market_config(data.auction, costs, data.location)
    heavy = bool(_HEAVY.search(f"{data.history_text} {data.defects_text}"))
    kind = "heavy" if heavy else "clean"
    label = "с тяжёлыми дефектами" if heavy else "без тяжёлых дефектов"
    note = f"; {market['note']}" if market.get("note") else ""
    if _market_base(data, market) == "mmr" and data.mmr and market.get(f"mmr_{kind}"):
        share = float(market[f"mmr_{kind}"])
        # Доля по цене машины: дешёвые на торгах уходят заметно выше MMR, дорогие — около MMR.
        for upper, band_share in market.get("mmr_bands", []) if kind == "clean" else []:
            if data.mmr < float(upper):
                share = float(band_share)
                break
        return data.mmr * share, f"MMR × {share:g} — {label}{note}"
    if data.kbb_private_party and market.get(f"kbb_{kind}"):
        # По цене машины — только с настоящим KBB: у прикидки своя поправка (kbb_estimate.market_factor), подобранная
        # под одну долю; вместе с диапазонами она занижала цену (торги 17.11: +10% к прогнозу).
        share, _, band_note = (float(market[f"kbb_{kind}"]), 1.0, "") if data.kbb_source else kbb_share(data.kbb_private_party, kind, market, costs)
        hybrid_note = f"; {band_note}" if band_note else ""
        if data.kbb_source and "по вашим уточнениям" not in data.kbb_source:   # уже поправлена обучением — не дважды
            # Предварительный KBB (по похожим) выше настоящего: на торгах CarMax 19–20.10 цена продажи таких машин
            # была на 10–13% ниже нашей оценки рынка (162 продажи), с настоящим KBB — в пределах ±3%.
            factor = float((costs.get("kbb_estimate") or {}).get("market_factor", 0.88))
            share = round(share * factor, 3)
            hybrid_note += f"; KBB — прикидка: × {factor:g} (по итогам торгов прикидка выше настоящего KBB)"
        if hybrid_high_miles(data, costs):
            cfg = hybrid_cfg(costs)
            factor = float(cfg.get("market_factor") or cfg.get("market_factor_default") or 1)
            share = round(share * factor, 3)
            hybrid_note = (f"; гибрид с пробегом от {int(cfg.get('high_miles', 130000)):,} миль: × {factor:g} "
                           + (f"(по вашим итогам: {cfg['market_factor_n']} гибридов)" if cfg.get("market_factor") else "(по умолчанию, своих итогов пока мало)"))
        return data.kbb_private_party * share, f"KBB × {share:g} — медиана торгов {label}" + (f"; {market['kbb_note']}" if market.get("kbb_note") else "") + hybrid_note
    if data.mmr and market.get(f"mmr_{kind}"):
        share = float(market[f"mmr_{kind}"])
        return data.mmr * share, f"MMR × {share:g} — медиана торгов {label}"
    return None, ""


# ---------------------------------------------------------------- расчёт


@dataclass
class BidInput:
    auction: str = ""
    location: str = ""                   # площадка / город — для стоимости доставки
    no_photos: bool = False              # лот без фотографий: осматривать самому, конкурентов меньше
    sale_price: float | None = None      # своя оценка цены продажи
    fb_price: float | None = None        # Facebook Marketplace: медиана цен похожих объявлений (Muse, fb_market.py)
    fb_note: str = ""
    cg_price: float | None = None        # CarGurus: медиана IMV похожих объявлений (или их цен) — Claude в Chrome, cargurus.py
    kbb_private_party: float | None = None
    kbb_source: str = ""                 # пусто — KBB из заметки; иначе — своя оценка (откуда)
    auction_retail: float | None = None  # розничная оценка самого аукциона (Manheim, ADESA)
    mmr: float | None = None             # MMR или оптовая оценка аукциона
    recon: float | None = None           # своя оценка ремонта
    grade: float | None = None           # CR grade аукциона (0–5), если есть
    current_bid: float | None = None
    history_text: str = ""               # титул, Carfax, CR, повреждения — одной строкой
    defects_text: str = ""               # описание дефектов для оценки ремонта
    electric: bool = False               # электромобиль: смог-тест не нужен
    hybrid: bool = False                 # гибрид (и plug-in): батарея — свой риск и своя цена торгов
    miles: float | None = None           # пробег — для гибридов с большим пробегом
    consider: bool = False               # вы посмотрели KBB — считаем и при стоп-факторах (рама, титул), вердикт «РИСК»


@dataclass
class BidResult:
    sale_price: float | None = None
    sale_source: str = ""
    max_bid: int | None = None
    costs_over_bid: float | None = None  # всё сверх ставки при потолке, включая сборы
    profit_at_max: float | None = None
    profit_at_market: float | None = None  # прибыль, если купить по обычной цене торгов («рынку»)
    profit_items: list = field(default_factory=list)  # статьи этой прибыли: [[подпись, сумма со знаком], …]
    market_price: float | None = None    # сколько обычно платят на торгах (по истории результатов)
    market_source: str = ""
    win_chance: float | None = None      # доля похожих лотов, ушедших не дороже потолка
    inspect: list[str] = field(default_factory=list)   # почему нужен личный осмотр
    max_bid_if_defect: int | None = None  # потолок, если объявленный дефект подтвердится
    discount: float = 0.0                  # скидка за историю (Carfax, замечания) к цене продажи
    fixed_total: float | None = None       # расходы, не зависящие от ставки (дилер, смог, ремонт …) — для прибыли при вашей ставке
    fixed_parts: dict = field(default_factory=dict)   # те же расходы по статьям (ненулевые)
    verdict: str = ""
    lines: list[str] = field(default_factory=list)  # расчёт по статьям

    def breakdown(self) -> str:
        return "; ".join(self.lines)


def _usd(value: float) -> str:
    return f"${value:,.0f}"


# Объявления CarMax о тяжёлом дефекте, которые на деле часто не подтверждаются (опыт владельца:
# Civic 2015 и Kia Sportage с «Major Engine Defect» оказались исправны). Такие лоты — в «личный осмотр».
MAJOR_DEFECT_RE = re.compile(r"major\s+(engine|transmission)\s+defect", re.I)


def soft_risks(costs: dict) -> set[str]:
    """Стоп-факторы, с которыми машину всё равно считаем (costs: history_risk) — «РИСК: …» в общем списке."""
    return {_SKIP_TEXT[name] for name in (costs.get("history_risk") or []) if name in _SKIP_TEXT}


def calculate(data: BidInput, costs: dict) -> BidResult:
    """Потолок ставки. Стоп-фактор (рама, титул …) у машины, по которой вы смотрели KBB, не обрывает расчёт:
    всё считается как обычно, а вердикт начинается с «РИСК: …» — решаете сами. «Мягкие» стоп-факторы (history_risk:
    рама / кузов) — так у всех машин, и без KBB."""
    risks = assess_history(data.history_text, costs).skip
    if risks and not data.consider and all(r in soft_risks(costs) for r in risks):
        data = BidInput(**{**data.__dict__, "consider": True})       # только рама / кузов — считаем, вердикт «РИСК»
    if risks and not data.consider:
        # Стоп-фактор (рама, нет титула …): вердикт — «ПРОПУСТИТЬ», но средняя цена покупки, прибыль по ней и потолок
        # всё равно считаются — видно, сколько такая машина стоит на торгах и до скольких её можно брать, если всё же брать.
        result = _calculate_scenarios(BidInput(**{**data.__dict__, "consider": True}), costs)
        result.verdict = "ПРОПУСТИТЬ: " + ", ".join(risks)
        if result.max_bid:
            result.verdict += f"; если всё же брать — до {_usd(result.max_bid)}"
        result.lines.insert(0, "стоп-факторы в истории — ниже расчёт на случай, если всё же брать" if result.sale_price
                            else "стоп-факторы в истории; KBB нет — посчитать не из чего")
        return result
    result = _calculate_scenarios(data, costs)
    if data.consider and risks:
        result.verdict = "РИСК: " + ", ".join(risks) + "; " + result.verdict
    return result


def _signed_usd(value: float) -> str:
    return ("−" if value < 0 else "") + _usd(abs(value))


def _unprofitable(verdict: str, result: "BidResult") -> str:
    """«НЕВЫГОДНО: …» + средняя цена покупки и прибыль при ней — если они посчитаны."""
    head = verdict.split("; ")[0]
    if result.market_price and result.profit_at_market is not None:
        head += f"; средняя цена покупки ≈ {_usd(result.market_price)}, прибыль при ней {_signed_usd(result.profit_at_market)}"
    return head


def win_chance_at(bid: float, data: BidInput, costs: dict) -> float | None:
    """Шанс выиграть при этой ставке: доля похожих лотов, ушедших не дороже неё (та же база и кривая, что у потолка)."""
    market = market_config(data.auction, costs, data.location)
    base_kind = _market_base(data, market)
    base_value = data.kbb_private_party if base_kind == "kbb" else data.mmr
    heavy = bool(_HEAVY.search(f"{data.history_text} {data.defects_text}"))
    points = market.get(f"{base_kind}_{'heavy' if heavy else 'clean'}_curve") or []
    if base_kind == "kbb" and base_value and not data.kbb_source:
        points = _kbb_curve(points, base_value, "heavy" if heavy else "clean", market, costs)
    return win_chance(bid, base_value, points) if base_value and bid else None


def _calculate_scenarios(data: BidInput, costs: dict) -> BidResult:
    """Для «Major Engine/Transmission Defect» — два сценария и пометка «личный осмотр»."""
    inspect: list[str] = []
    if data.no_photos:
        inspect.append("без фото")
    announced = sorted({m.group(0).title() for m in MAJOR_DEFECT_RE.finditer(f"{data.history_text} {data.defects_text}")})
    if not announced or not costs.get("inspect_major_defects", True):
        result = _calculate(data, costs)
        result.inspect = inspect
        return result

    inspect.insert(0, "объявлен " + ", ".join(announced))
    confirmed = _calculate(data, costs)                     # дефект подтвердится: резерв на мотор / коробку
    clean = BidInput(**{**data.__dict__,
                        "history_text": MAJOR_DEFECT_RE.sub("", data.history_text),
                        "defects_text": MAJOR_DEFECT_RE.sub("", data.defects_text)})
    result = _calculate(clean, costs)                       # дефект не подтвердится
    result.inspect = inspect
    # «НЕВЫГОДНО» при подтверждённом дефекте — потолка «с дефектом» нет: такую не брать.
    result.max_bid_if_defect = None if confirmed.verdict.startswith("НЕВЫГОДНО") else confirmed.max_bid

    # Рынок для таких лотов — как для машин с тяжёлым дефектом: другие дилеры ставят с поправкой на него.
    # Прибыль, если купить по этому рынку (машина без дефекта): продажа − история − расходы − (рынок + сборы).
    if confirmed.market_price and result.sale_price and result.fixed_total is not None:
        auction = resolve_auction(data.auction, costs)
        m = confirmed.market_price
        result.market_price, result.market_source = m, confirmed.market_source
        result.profit_at_market = result.sale_price - result.discount - result.fixed_total - m - auction_fee(m, auction, costs)
        if result.profit_items:                             # последние две статьи — покупка и сборы по этому рынку
            result.profit_items = result.profit_items[:-2] + [
                [f"Средняя цена покупки на аукционе ({result.market_source}; лоты с таким объявлением уходят дешевле)", -round(m)],
                [f"Сборы аукциона {auction or ''} при цене {_usd(m)}".replace("  ", " "), -round(auction_fee(m, auction, costs))]]
    if result.max_bid is None or result.verdict.startswith("НЕВЫГОДНО"):   # нет оценки или невыгодно — как есть
        if result.verdict.startswith("НЕВЫГОДНО"):
            result.verdict = _unprofitable(result.verdict, result)
        return result
    market = market_config(data.auction, costs, data.location)
    base_kind = _market_base(data, market)
    base_value = data.kbb_private_party if base_kind == "kbb" else data.mmr
    heavy_curve = market.get(f"{base_kind}_heavy_curve") or []
    if base_kind == "kbb" and base_value and not data.kbb_source:
        heavy_curve = _kbb_curve(heavy_curve, base_value, "heavy", market, costs)
    result.win_chance = win_chance(result.max_bid, base_value, heavy_curve) if base_value else None
    bid = result.max_bid
    verdict = f"ОСМОТР: до {_usd(bid)}, если дефект не подтвердится"
    verdict += f" (подтвердится — до {_usd(result.max_bid_if_defect)})" if result.max_bid_if_defect else " (подтвердится — не брать)"
    if result.market_price:
        verdict += f"; средняя цена покупки ≈ {_usd(result.market_price)} — лоты с таким объявлением уходят дешевле"
        if result.win_chance is not None:
            verdict += f", выигрывает ~{result.win_chance:.0%} похожих"
    if data.current_bid and data.current_bid > bid:
        verdict = f"ДОРОЖЕ ПОТОЛКА: ставка {_usd(data.current_bid)} > {_usd(bid)} (даже без дефекта)"
    rest = [x for x in result.verdict.split("; ")[1:] if not x.startswith("средняя цена покупки ≈")]
    result.verdict = "; ".join([verdict] + rest)
    result.lines.append(f"если дефект подтвердится: потолок {_usd(result.max_bid_if_defect) if result.max_bid_if_defect else 'нет'}")
    return result


def _calculate(data: BidInput, costs: dict) -> BidResult:
    result = BidResult()
    lines = result.lines

    # 0. Стоп-факторы — до всего остального: такую машину не берём при любой цене.
    flags = assess_history(data.history_text, costs)
    if flags.skip and not data.consider:
        result.verdict = "ПРОПУСТИТЬ: " + ", ".join(flags.skip)
        lines.append("стоп-факторы в истории")
        return result

    # 1. Цена продажи
    if data.sale_price:
        result.sale_price, result.sale_source = data.sale_price, "своя оценка"
    elif data.kbb_private_party:
        factor = float(costs.get("kbb_private_party_factor", 1.0))
        offset = float(costs.get("kbb_private_party_offset_usd", 0))
        result.sale_price = data.kbb_private_party * factor + offset
        result.sale_source = f"KBB PP × {factor:g}" + (f" {offset:+,.0f}" if offset else "")
        if data.kbb_source:
            result.sale_source += f"; KBB — прикидка (на kbb.com не смотрели): {data.kbb_source}"
        # Объявления (Facebook — Muse, CarGurus — Claude в Chrome): там своя цена — продажа = KBB + доля × (по объявлениям − KBB).
        ests = []
        for label, price, key, k0 in (("Facebook: объявления", data.fb_price, "fb_market", 0.93), ("CarGurus: IMV", data.cg_price, "cargurus", 0.9)):
            cfg = {"use_in_sale": True, "asking_to_sale": k0, "weight": 0.5, **(costs.get(key) or {})}
            if price and cfg.get("use_in_sale"):
                ests.append((label, price, float(cfg["asking_to_sale"]), float(cfg["weight"])))
        if ests:
            kbb_sale = result.sale_price
            market_sale = sum(p * k * w for _, p, k, w in ests) / sum(w for *_, w in ests)
            weight = max(w for *_, w in ests)
            result.sale_price = kbb_sale + weight * (market_sale - kbb_sale)
            result.sale_source += ("; " + "; ".join(f"{lbl} ${p:,.0f} × {k:g} = ${p * k:,.0f}" for lbl, p, k, _ in ests)
                                   + f", вес {weight:.0%} → {_usd(result.sale_price)}")
        if data.kbb_source:
            cap = float(costs.get("kbb_estimate_max_to_mmr", 0))
            if cap and data.mmr and result.sale_price > data.mmr * cap:
                # Прикидка считает машину «Good», а низкий MMR обычно значит плохое состояние или историю.
                result.sale_price = data.mmr * cap
                result.sale_source += f"; ограничено MMR × {cap:g} — прикидка KBB слишком высока для такого опта"
    elif data.auction_retail:
        factor = float(costs.get("auction_retail_factor", 0.9))
        result.sale_price = data.auction_retail * factor
        result.sale_source = f"ритейл аукциона × {factor:g} — ориентир, сверьте с Facebook"
    elif data.mmr and float(costs.get("mmr_retail_factor", 0)):
        factor = float(costs["mmr_retail_factor"])
        result.sale_price = data.mmr * factor
        result.sale_source = f"опт/MMR × {factor:g} — грубый ориентир, впишите KBB или FB"
    if not result.sale_price:
        result.verdict = "НЕТ ОЦЕНКИ: впишите цену продажи или KBB Private Party"
        if data.no_photos:
            result.verdict += "; БЕЗ ФОТО — осмотрите сами: другие дилеры по таким почти не торгуются"
        if flags.notes:
            result.verdict += "; " + "; ".join(flags.notes)
        return result
    sale = result.sale_price
    lines.append(f"продажа {_usd(sale)} ({result.sale_source})")

    # 2. Скидка за историю
    discount_pct = sum(flags.discounts.values())
    discount = sale * discount_pct
    if discount:
        lines.append("история −" + _usd(discount) + " (" + ", ".join(f"{k} {v:.0%}" for k, v in flags.discounts.items()) + ")")

    # 3. Расходы, не зависящие от ставки
    if data.recon is not None:
        recon, recon_note = data.recon, "своя оценка"
    else:
        recon, found = estimate_recon(f"{data.defects_text} {data.history_text}", costs)
        extra = grade_recon(data.grade, data.auction, costs)
        if extra:
            recon += extra
            found = found + [f"CR grade {data.grade:g} +{_usd(extra)}"]
        recon_note = "по умолчанию" + (": " + ", ".join(found) if found else "") + " — проверьте CR"
    fixed = {
        "ремонт": recon,
        "детейлинг": float(costs.get("detailing_usd", 0)),
        "смог": 0.0 if data.electric else float(costs.get("smog_usd", 0)),
        "доставка": transport_cost(data.location, costs),
        "дилер": float(costs.get("dealer_fee_usd", 0)),
        "реклама": float(costs.get("selling_usd", 0)),
        "содержание": (float(costs.get("days_to_sell", 0)) + flags.extra_days) * float(costs.get("holding_per_day_usd", 0)),
        "резерв": sale * float(costs.get("reserve_pct_of_sale", 0)),
        "DMV": dmv_fees(f"{data.defects_text} {data.history_text}"),
        # Гибрид с большим пробегом — резерв на батарею, только если о ней написано: крепкие гибриды (Corolla, Prius)
        # с исправной батареей при проблеме CarMax примет обратно в течение 7 дней, а лишние $750 сбивают потолок.
        "батарея гибрида": float(hybrid_cfg(costs).get("battery_reserve_usd", 0)) if hybrid_high_miles(data, costs) and (
            not hybrid_cfg(costs).get("battery_only_if_reported", True)
            or _positive_hits(f"{data.defects_text} {data.history_text}", _HYBRID_BATTERY)) else 0.0,
    }
    fixed_total = sum(fixed.values())
    result.discount, result.fixed_total = discount, fixed_total
    result.fixed_parts = {k: v for k, v in fixed.items() if v}
    lines.append(f"ремонт {_usd(recon)} ({recon_note})")
    lines.append(", ".join(f"{k} {_usd(v)}" for k, v in fixed.items() if v and k != "ремонт"))

    profit = target_profit(sale, costs)
    lines.append(f"цель прибыли {_usd(profit)}")

    all_in_limit = sale - discount - fixed_total - profit
    lines.append(f"предел «всё включено» {_usd(all_in_limit)}")

    # 4. Потолок ставки с учётом сборов
    auction = resolve_auction(data.auction, costs)
    if not auction:
        lines.append(f"аукцион «{data.auction or '?'}» не найден в настройках — сборы не учтены")
    elif not costs["auctions"][auction].get("verified", False):
        lines.append(f"сборы {auction} примерные — сверьте с аккаунтом")

    step = max(1, int(costs.get("bid_step_usd", 25)))
    bid = int(all_in_limit // step) * step
    while bid > 0 and bid + auction_fee(bid, auction, costs) > all_in_limit:
        bid -= step
    budget = float(costs.get("budget_max_bid_usd", 0))
    if budget and bid > budget:
        bid = int(budget // step) * step
        lines.append(f"ограничено бюджетом {_usd(budget)}")

    # Невыгодно — вердикт «НЕВЫГОДНО», но средняя цена покупки, прибыль по ней и потолок (если он больше нуля) считаются.
    unprofitable = ""
    min_bid = float(costs.get("min_max_bid_usd", 0))
    if bid <= 0:
        unprofitable = "НЕВЫГОДНО: расходы и цель прибыли съедают всю цену продажи"
    elif bid < min_bid:
        unprofitable = f"НЕВЫГОДНО: потолок {_usd(bid)} ниже {_usd(min_bid)} — слишком дешёвая машина"

    if bid > 0:
        fee = auction_fee(bid, auction, costs)
        lines.append(f"сборы аукциона при потолке {_usd(fee)}")
        result.max_bid = bid
        result.costs_over_bid = fee + fixed_total
        result.profit_at_max = sale - discount - bid - result.costs_over_bid

    verdict = f"МОЖНО до {_usd(bid)}"
    if data.current_bid and data.current_bid > bid:
        verdict = f"ДОРОЖЕ ПОТОЛКА: ставка {_usd(data.current_bid)} > {_usd(bid)}"
    market, market_source = expected_market_price(data, costs)
    photo_discount = float(costs.get("no_photo_market_discount", 0)) if data.no_photos else 0.0
    if market and photo_discount:
        market *= 1 - photo_discount
        market_source += f"; без фото −{photo_discount:.0%}"
    result.market_price, result.market_source = market, market_source
    if market:
        # Сколько останется, если купить по обычной цене торгов: продажа − история − расходы − (рынок + сборы).
        market_fee = auction_fee(market, auction, costs)
        result.profit_at_market = sale - discount - fixed_total - market - market_fee
        lines.append(f"прибыль при покупке по средней цене {_usd(market)}: {_usd(result.profit_at_market)} (сборы {_usd(market_fee)})")
        # Статьи для окна: каждая сумма с подписью, из чего сложилась прибыль.
        days = float(costs.get("days_to_sell", 0)) + flags.extra_days
        labels = {
            "ремонт": ("Ремонт (своя оценка)" if data.recon is not None else
                       "Ремонт (" + " + ".join(x for x in (
                           ("базовый резерв " + _usd(float(costs.get("recon_default_usd", 0)))) if float(costs.get("recon_default_usd", 0)) else "",
                           recon_note.replace("по умолчанию: ", "").replace(" — проверьте CR", "") if recon_note != "по умолчанию — проверьте CR" else "") if x)
                       + " — сверьте с CR)"),
            "детейлинг": "Детейлинг (предпродажная подготовка)",
            "смог": "Смог-тест",
            "доставка": "Доставка с аукциона",
            "дилер": "Дилерский сбор (dealer fee)",
            "реклама": "Реклама / продажа",
            "содержание": f"Содержание, {days:g} дн. (страховка, стоянка)",
            "резерв": f"Резерв на непредвиденное ({float(costs.get('reserve_pct_of_sale', 0)):.0%} продажи)",
            "DMV": "Долги DMV по объявлению",
        }
        offset = float(costs.get("kbb_private_party_offset_usd", 0))
        if result.sale_source.startswith("KBB PP") and data.kbb_private_party:
            sale_label = f"Продажа: KBB PP {_usd(data.kbb_private_party)}" + (f" − {_usd(-offset)}" if offset < 0 else "") + \
                         (" (KBB — прикидка)" if data.kbb_source else "")
        else:
            sale_label = f"Продажа ({result.sale_source})"
        items = [[sale_label, round(sale)]]
        if discount:
            items.append(["Скидка за историю (" + ", ".join(f"{k} {v:.0%}" for k, v in flags.discounts.items()) + ")", -round(discount)])
        items += [[labels.get(k, k), -round(v)] for k, v in fixed.items() if v]
        base_label = (f"MMR {_usd(data.mmr)}" if market_source.startswith("MMR") and data.mmr else
                      f"KBB {_usd(data.kbb_private_party)}" if data.kbb_private_party else "")
        share = re.search(r"× ([\d.]+)", market_source)
        market_label = "Средняя цена покупки на аукционе: " + (f"{base_label} × {share.group(1)}" if base_label and share else market_source) + \
                       (" (с тяжёлыми дефектами дешевле)" if "тяжёлыми" in market_source and "без" not in market_source else "")
        items += [[market_label, -round(market)],
                  [f"Сборы аукциона {auction or ''} при цене {_usd(market)}".replace("  ", " "), -round(market_fee)]]
        result.profit_items = items
    if unprofitable:
        if market:
            lines.append(f"средняя цена покупки ≈ {_usd(market)} ({market_source})")
        result.verdict = _unprofitable(unprofitable, result)
        return result
    market_cfg = market_config(data.auction, costs, data.location)
    base_kind = _market_base(data, market_cfg)
    base_value = data.kbb_private_party if base_kind == "kbb" else data.mmr
    heavy = bool(_HEAVY.search(f"{data.history_text} {data.defects_text}"))
    points = market_cfg.get(f"{base_kind}_{'heavy' if heavy else 'clean'}_curve") or []
    if base_kind == "kbb" and base_value and not data.kbb_source:
        points = _kbb_curve(points, base_value, "heavy" if heavy else "clean", market_cfg, costs)
    chance = win_chance(bid, base_value, points) if base_value else None
    result.win_chance = chance
    if market:
        lines.append(f"средняя цена покупки ≈ {_usd(market)} ({market_source})")
        if bid < market * 0.95:
            verdict += f"; средняя цена покупки ≈ {_usd(market)} — потолок ниже на {_usd(market - bid)}, выиграть вряд ли"
        else:
            verdict += f"; средняя цена покупки ≈ {_usd(market)} — шанс есть"
        if chance is not None:
            verdict += f" (выигрывает ~{chance:.0%} похожих лотов)"
    elif data.mmr:
        if bid > data.mmr * float(costs.get("mmr_warn_high", 1.15)):
            verdict += f"; потолок выше опта/MMR {_usd(data.mmr)} — проверьте цену продажи"
        elif bid < data.mmr * float(costs.get("mmr_warn_low", 0.7)):
            verdict += f"; потолок сильно ниже опта/MMR {_usd(data.mmr)} — шанс выиграть мал"
    if result.sale_source.startswith("опт/MMR"):
        verdict += "; цена продажи грубо по MMR — впишите KBB"
    if data.no_photos:
        verdict += "; БЕЗ ФОТО — осмотрите сами: другие дилеры по таким почти не торгуются"
    if flags.notes:
        verdict += "; " + "; ".join(flags.notes)
    result.verdict = verdict
    return result


# ---------------------------------------------------------------- строка таблицы


def _grade(text: str) -> float | None:
    match = re.match(r"\s*([0-5](?:\.\d)?)\b", text or "")
    return float(match.group(1)) if match else None


# Электромобили: смог-тест в Калифорнии не нужен. Плагин-гибриды (Prius Prime, Clarity Plug-in) — нужен, их тут нет.
_EV = re.compile(r"\b(bolt|leaf|i3|e-?golf|id\.?\s?4|mustang mach-e|mach-e|ioniq\s?[56]|ioniq electric|kona electric|niro ev|ev6|ev9|"
                 r"bz4x|solterra|taycan|e-tron|eq[abces]\w*|polestar|spark ev|focus electric|fit ev|clarity electric|rav4 ev|"
                 r"model [3sxy]|lyriq|blazer ev|equinox ev|f-150 lightning|hummer ev|r1[st]|prologue|zdx|cooper se|xc40 recharge|c40)\b", re.I)


_HYBRID_BATTERY = (r"hybrid\s+(battery|system)|check hybrid|hybrid (warning|malfunction|issue)|high[\s-]?voltage battery|\bibat\b"
                   r"|гибридн\w*\s+(батаре|систем)|батаре\w*\s+гибрид")
_HYBRID = re.compile(r"hybrid|plug-?\s?in|phev|\bprime\b|^prius|^insight|^clarity|^volt\b|\b(ct|es|rx|nx|ux|gs|ls)\s?\d{3}h\b", re.I)


def is_hybrid(row: dict[str, str]) -> bool:
    """Гибрид или plug-in гибрид (Prius, Insight, Civic / Camry / Accord Hybrid, Lexus …h, Clarity PHEV)."""
    if is_electric(row):
        return False
    return bool(_HYBRID.search(squeeze(f"{row.get('model', '')} {row.get('trim', '')}")))


def hybrid_cfg(costs: dict) -> dict:
    return costs.get("hybrid") or {}


def hybrid_high_miles(data: "BidInput", costs: dict) -> bool:
    """Гибрид с большим пробегом: батарея близка к замене — покупатели на торгах платят меньше, нужен резерв."""
    return bool(data.hybrid and data.miles and data.miles >= float(hybrid_cfg(costs).get("high_miles", 130000)))


def all_in_model(row: dict[str, str], costs: dict) -> bool:
    """Civic, Corolla, Accord, Camry, Lexus CT 200h (costs: all_in_models) — их считаем все, со стоп-факторами тоже."""
    models = (costs.get("all_in_models") or {}).get("models") or []
    make, model = str(row.get("make", "")).strip().lower(), squeeze(f"{row.get('model', '')} {row.get('trim', '')}")
    return any(make == m.lower() and re.search(p, model, re.I) for m, p in models)


def branded_title(row: dict[str, str]) -> bool:
    """Брендированный титул (salvage / rebuilt / lemon …) — по тем же полям, что и расчёт."""
    return bool(_positive_hits(_words_to_digits(squeeze(input_from_row(row).history_text)), _SKIP_PATTERNS["branded_title"]))


def is_electric(row: dict[str, str]) -> bool:
    if str(row.get("make", "")).strip().lower() in ("tesla", "rivian", "lucid", "polestar"):
        return True
    text = f"{row.get('model', '')} {row.get('trim', '')}"
    if re.search(r"plug-?in|hybrid|phev|prime\b", text, re.I):
        return False
    return bool(_EV.search(text) or re.search(r"\b(electric|ev)\b", text, re.I))


def input_from_row(row: dict[str, str]) -> BidInput:
    """Собирает вход расчёта из строки таблицы «Аналитика лотов»."""
    history = " | ".join(
        squeeze(row.get(key, ""))
        for key in ("title_type", "odometer_brand", "damage_primary", "damage_secondary", "history_page", "carfax_autocheck", "condition_report")
        if squeeze(row.get(key, ""))
    )
    return BidInput(
        auction=row.get("auction", ""),
        location=row.get("location", ""),
        no_photos=row.get("no_photos", "") == "да",
        sale_price=parse_money(row.get("retail_estimate_usd")) or parse_money(row.get("cargurus_retail_usd")),
        fb_price=parse_money(row.get("fb_median_usd")),
        fb_note=row.get("fb_note", ""),
        cg_price=parse_money(row.get("cg_imv_usd")) or parse_money(row.get("cg_median_usd")),
        kbb_private_party=parse_money(row.get("kbb_private_party_usd")),
        mmr=parse_money(row.get("mmr_adjusted_usd")) or parse_money(row.get("wholesale_usd")),
        auction_retail=parse_money(row.get("auction_retail_usd")),
        recon=parse_money(row.get("recon_estimate_usd")),
        grade=_grade(row.get("condition_grade", "")),
        current_bid=parse_money(row.get("current_bid_usd")),
        history_text=history,
        defects_text=" | ".join(squeeze(row.get(k, "")) for k in ("defects", "lot_description") if squeeze(row.get(k, ""))),
        electric=is_electric(row),
        hybrid=is_hybrid(row),
        miles=parse_money(row.get("odometer_miles")),
        # Вы посмотрели KBB или поставили ставку — считаем и при стоп-факторах (вердикт «РИСК»), чтобы видеть прибыль при ставке.
        consider=(bool(parse_money(row.get("kbb_private_party_usd"))) and not row.get("kbb_from_window_field")) or bool(parse_money(row.get("my_proxy_usd"))),
    )


def _proxy_note(proxy: float | None, ceiling: int | None) -> str:
    """Сверка своей прокси-ставки с расчётным потолком."""
    if not proxy:
        return ""
    if ceiling is None:
        return f"; ваш прокси {_usd(proxy)}"
    if proxy > ceiling:
        return f"; ваш прокси {_usd(proxy)} ВЫШЕ потолка на {_usd(proxy - ceiling)}"
    return f"; ваш прокси {_usd(proxy)} в пределах потолка"


def apply_to_rows(rows: list[dict[str, str]], costs: dict, estimator=None) -> None:
    """Заполняет расчётные колонки в каждой строке.

    Если у строки нет ни KBB, ни своей цены продажи — KBB оценивается по похожим
    машинам (lot_analyzer/kbb.py): по вашим KBB из истории и заметок, иначе по торгам.
    """
    cfg = costs.get("kbb_estimate") or {}
    if estimator is None and cfg.get("enabled", True):
        estimator = _estimator(costs)
    if estimator is not None:
        estimator.add_rows(rows)
    cfg = costs.get("kbb_estimate") or {}
    for row in rows:
        row["kbb_estimate_usd"] = row["kbb_estimate_source"] = row["kbb_estimate_raw_usd"] = ""
        if estimator is not None and not (parse_money(row.get("kbb_private_party_usd")) or parse_money(row.get("retail_estimate_usd"))):
            year = int(row["year"]) if str(row.get("year", "")).isdigit() else None
            miles = parse_money(row.get("odometer_miles"))
            est = estimator.estimate(row.get("make", ""), f"{row.get('model', '')} {row.get('trim', '')}".strip(), year, miles, vin=row.get("vin", ""))
            market_based = est is not None and est.source.startswith("по рынку")
            if est and (not market_based or (cfg.get("use_market_comps", True) and est.n >= int(cfg.get("min_market_comps", 5)))):
                row["kbb_estimate_usd"] = f"{est.value:.0f}"
                row["kbb_estimate_raw_usd"] = f"{est.raw:.0f}" if getattr(est, "raw", None) else ""
                row["kbb_estimate_source"] = est.source + (" (грубо, ±20%)" if market_based else "")
        data = input_from_row(row)
        row["all_in"] = row["branded_hidden"] = ""
        if all_in_model(row, costs):
            # Civic, Corolla, Accord, Camry, CT 200h: считаем все — стоп-факторы дают «РИСК» с полным расчётом, а не «ПРОПУСТИТЬ».
            data.consider = True
            row["all_in"] = "1"
            if (costs.get("all_in_models") or {}).get("hide_branded_title") and branded_title(row) and not parse_money(row.get("my_proxy_usd")):
                row["branded_hidden"] = "1"             # брендированный титул — из списка совсем
        if not data.kbb_private_party and row.get("kbb_estimate_usd"):
            data.kbb_private_party = parse_money(row["kbb_estimate_usd"])
            data.kbb_source = row["kbb_estimate_source"]
        result = calculate(data, costs)
        row["sale_estimate_usd"] = f"{result.sale_price:.0f}" if result.sale_price else ""
        row["calc_max_bid_usd"] = str(result.max_bid) if result.max_bid else ""
        row["calc_costs_usd"] = f"{result.costs_over_bid:.0f}" if result.costs_over_bid is not None else ""
        row["calc_profit_usd"] = f"{result.profit_at_max:.0f}" if result.profit_at_max is not None else ""
        row["calc_profit_market_usd"] = f"{result.profit_at_market:.0f}" if result.profit_at_market is not None else ""
        row["calc_profit_items"] = json.dumps(result.profit_items, ensure_ascii=False) if result.profit_at_market is not None else ""
        row["market_estimate_usd"] = f"{result.market_price:.0f}" if result.market_price else ""
        row["calc_win_chance_pct"] = f"{result.win_chance * 100:.0f}" if result.win_chance is not None and result.max_bid else ""
        row["calc_verdict"] = result.verdict + _proxy_note(parse_money(row.get("my_proxy_usd")), result.max_bid)
        # Доля от KBB: «средняя покупка 0,76 KBB», «ваша MP 0,70 KBB» — видно, дотягивает ли ставка до обычной цены торгов.
        mmr_based = result.market_source.startswith("MMR") or not data.kbb_private_party
        share_base = (data.mmr if mmr_based else data.kbb_private_party) or None
        share_name = "MMR" if mmr_based else "KBB"
        proxy_now = parse_money(row.get("my_proxy_usd"))
        row["market_share"] = f"{result.market_price / share_base:.2f}" if result.market_price and share_base else ""
        row["my_bid_share"] = f"{proxy_now / share_base:.2f}" if proxy_now and share_base else ""
        row["share_base"] = share_name if share_base else ""
        chance = win_chance_at(proxy_now, data, costs) if proxy_now else None
        row["my_bid_win_pct"] = f"{chance * 100:.0f}" if chance is not None else ""
        # Прибыль при вашей ставке: цена продажи (KBB) − ставка − сбор аукциона при ставке − дилер, смог и прочие расходы
        # (ремонт по объявлению, доставка, DMV) − скидка за историю. Считается и у «НЕВЫГОДНО» — ставку вы поставили сами.
        proxy = parse_money(row.get("my_proxy_usd"))
        row["profit_at_my_bid_usd"] = row["profit_at_my_bid_items"] = ""
        if proxy and result.sale_price and result.fixed_total is not None:
            auction = resolve_auction(data.auction, costs)
            fee = auction_fee(proxy, auction, costs) if auction else 0.0
            row["profit_at_my_bid_usd"] = f"{result.sale_price - result.discount - proxy - fee - result.fixed_total:.0f}"
            base = f"KBB {_usd(result.sale_price)}" if result.sale_source.startswith("KBB") else f"продажа {_usd(result.sale_price)}"
            row["profit_at_my_bid_items"] = " − ".join([base, f"ставка {_usd(proxy)}"] + ([f"сбор {auction} {_usd(fee)}"] if fee else [])
                                                      + [f"{k} {_usd(v)}" for k, v in result.fixed_parts.items()]
                                                      + ([f"история {_usd(result.discount)}"] if result.discount else []))
            total = result.sale_price - result.discount - proxy - fee - result.fixed_total
            row["profit_at_my_bid_items"] += f" = {'−' if total < 0 else ''}{_usd(abs(total))}"
        # TMU (пробег не подтверждён): вам не интересны — в самом низу списка, без KBB, Carfax и осмотра.
        row["tmu"] = "1" if _positive_hits(_words_to_digits(squeeze(data.history_text)), _TMU) else ""
        row["title_trouble"] = title_trouble(row, data.history_text)
        row["risk_soft"] = ""
        if row["calc_verdict"].startswith("РИСК: "):
            reasons = row["calc_verdict"][len("РИСК: "):].split("; ")[0].split(", ")
            row["risk_soft"] = "1" if all(r in soft_risks(costs) for r in reasons) else ""
        real_kbb = parse_money(row.get("kbb_private_party_usd")) or parse_money(row.get("retail_estimate_usd"))
        # «РИСК: рама; МОЖНО до …» — решает то, что после риска; сам риск в вердикте остаётся.
        parts = row["calc_verdict"].split("; ")
        risk = parts.pop(0) if parts[0].startswith("РИСК") and len(parts) > 1 else ""
        can_buy = not parts[0].startswith(("ПРОПУСТИТЬ", "НЕВЫГОДНО"))
        if costs.get("require_kbb") and not real_kbb and result.max_bid and can_buy:
            # Без настоящего KBB потолок — только прикидка по MMR: сначала KBB из приложения.
            rest = [x for x in parts[1:] if "грубо по MMR" not in x]
            basis = "KBB — прикидка по вашей базе" if row.get("kbb_estimate_usd") else "цена продажи по MMR"
            row["calc_verdict"] = "; ".join(([risk] if risk else []) + [f"НУЖЕН KBB: предварительно до {_usd(result.max_bid)} ({basis})"] + rest)
        if result.max_bid and can_buy and "из списка:" in row.get("needs_review", ""):
            # Строка из списка поиска: истории и повреждений из карточки ещё нет.
            row["calc_verdict"] += "; предварительно — откройте карточку лота"
        row["calc_breakdown"] = result.breakdown()
        row["inspect"] = "; ".join(result.inspect)
        row["calc_max_bid_if_defect_usd"] = str(result.max_bid_if_defect) if result.max_bid_if_defect else ""


_ESTIMATOR_CACHE: dict = {}


def _estimator(costs: dict):
    """Оценщик KBB по data/market_history.csv (кэш по времени изменения файла)."""
    from .kbb import KbbEstimator
    from .market import HISTORY_PATH

    stamp = HISTORY_PATH.stat().st_mtime if HISTORY_PATH.exists() else 0
    key = (stamp, json.dumps(costs.get("kbb_estimate") or {}, sort_keys=True), (costs.get("market") or {}).get("kbb_clean"))
    if key not in _ESTIMATOR_CACHE:
        _ESTIMATOR_CACHE.clear()
        _ESTIMATOR_CACHE[key] = KbbEstimator.from_history(costs) if stamp else KbbEstimator([], costs)
    return _ESTIMATOR_CACHE[key].copy()


# ---------------------------------------------------------------- запуск для одной машины


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lot_analyzer.bid",
        description="Максимальная ставка по одной машине. Нужна цена продажи (--sale) или KBB (--kbb).",
    )
    parser.add_argument("--auction", default="Manheim", help="Manheim / CarMax / ADESA")
    parser.add_argument("--sale", type=float, help="за сколько реально продадите, $")
    parser.add_argument("--kbb", type=float, help="KBB Private Party для ZIP 92620, $")
    parser.add_argument("--mmr", type=float, help="Adjusted MMR, $ (для проверки)")
    parser.add_argument("--recon", type=float, help="своя оценка ремонта, $")
    parser.add_argument("--bid", type=float, help="текущая ставка на аукционе, $")
    parser.add_argument("--carfax", default="", help="выводы Carfax одной строкой: «1 accident minor, 3 owners, clean title»")
    parser.add_argument("--defects", default="", help="дефекты из описания / CR")
    parser.add_argument("--costs", default=str(DEFAULT_COSTS_PATH), help="файл настроек (config/costs.json)")
    args = parser.parse_args(argv)

    costs = load_costs(Path(args.costs))
    result = calculate(
        BidInput(
            auction=args.auction,
            sale_price=args.sale,
            kbb_private_party=args.kbb,
            mmr=args.mmr,
            recon=args.recon,
            current_bid=args.bid,
            history_text=args.carfax,
            defects_text=args.defects,
        ),
        costs,
    )
    print(result.verdict)
    for line in result.lines:
        print("  " + line)
    if result.profit_at_max is not None:
        print(f"  прибыль при потолке ≈ {_usd(result.profit_at_max)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
