"""Разбор дня торгов CarMax — сам, по файлу записи торгов (auction_all_….csv в «Загрузках» / «Lot Analyzer»).

Скачали итоги торгов — страница «📋 Разбор дня» (/day_review) и Excel (/day_review.xlsx) собираются сами:
  * рынок: площадки против прошлых таких же дней недели, недельные тренды (медиана цены, чистые машины ÷ KBB,
    «МОЖНО» ÷ наш потолок);
  * ваши ставки: сколько ставили, за сколько ушла, кто купил, кто второй, наш потолок — и вся цепочка ставок;
  * друзья (дилеры, за которыми следим): что купили, где ставили, где остались вторыми — с цепочками ставок;
  * топ покупателей, модели, «ушли не дороже потолка», Major-дефекты, без титула, вернувшиеся, кто набивает цену;
  * Carfax: 1 владелец и 0 ДТП против остальных — за сколько уходят (÷ KBB), насколько точен наш прогноз,
    какие такие машины ушли не дороже потолка.
Прогноз «до торгов» — из data/forecasts.json (review.remember), Carfax — data/carfax.json, история — results.
"""

from __future__ import annotations

import collections
import csv
import datetime as dt
import io
import re
import statistics
from html import escape as esc
from pathlib import Path

from . import results
from .resale import _name

HEAVY = re.compile(r"major|structural|frame|no runner|title absent|227|salvage|rebuilt|flood|not actual|lemon|buyback|theft|airbag|"
                   r"total loss|title branded", re.I)
MAJOR = re.compile(r"major (?:engine|transmission)", re.I)
NO_TITLE = re.compile(r"title absent|title delay|no title(?!\s*issue)", re.I)
POPULAR = [("Civic", r"^honda civic"), ("Corolla", r"^toyota corolla(?! cross)"), ("Camry", r"^toyota camry(?! solara)"),
           ("Accord", r"^honda accord(?! crosstour)"), ("Prius", r"^toyota prius"), ("RAV4", r"^toyota rav4"), ("CR-V", r"^honda cr-v"),
           ("Fit", r"^honda fit"), ("Mazda3", r"^mazda (?:mazda)?3"), ("Mazda6", r"^mazda (?:mazda)?6"), ("CX-5", r"^mazda cx-5"),
           ("Highlander", r"^toyota highlander"), ("Sienna", r"^toyota sienna"), ("Odyssey", r"^honda odyssey"), ("Tacoma", r"^toyota tacoma"),
           ("Lexus ES", r"^lexus es"), ("Lexus RX", r"^lexus rx"), ("Lexus CT", r"^lexus ct"), ("Tesla Model 3", r"^tesla model 3")]
ME = ("AUTOANTS",)
# Кроме списка «Повторный Carfax» (/followup) — ещё дилеры, за которыми следим в разборах.
EXTRA_DEALERS = ("1 AUTO DEAL", "ROMCAR", "ZEE MOTORS", "GM MAX AUTO SALES", "EZ AUTO SALES", "SNB AUTO GROUP", "GARAGE HAUS")
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
CARFAX_GROUPS = ("1 владелец, 0 ДТП", "0 ДТП, 2+ владельца", "ДТП / повреждения")


def _num(value) -> float | None:
    try:
        return float(str(value).replace("$", "").replace(",", "")) if str(value or "").strip() else None
    except ValueError:
        return None


def _med(values) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def _place(name: str) -> str:
    return re.sub(r"^CarMax\s+|\s+Auction Center$", "", str(name or "")).replace("Vegas", "Las Vegas").replace("Las Las", "Las").strip()


def _short(name: str) -> str:
    return re.sub(r"\s+(?:LLC|INC|CORP|CO|L\.L\.C\.)\.?$", "", str(name or "").strip(), flags=re.I)


def _mine(name: str) -> bool:
    return any(str(name or "").upper().startswith(m) for m in ME)


# ---------------------------------------------------------------- файлы итогов

def read(path: Path) -> tuple[list[dict], dict[str, list[tuple[int, str, float]]]]:
    """Лоты (строки «ИТОГ») и ставки дилеров по VIN: [(шаг, дилер, сумма)]."""
    lots, steps = [], collections.defaultdict(list)
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
        for r in csv.DictReader(handle):
            vin = (r.get("VIN") or "").strip().upper()
            if (r.get("Строка") or "ИТОГ") == "ИТОГ":
                result = (r.get("Результат") or "").strip().lower()
                price = _num(r.get("Цена продажи"))
                lots.append({"vin": vin, "date": (r.get("Дата торгов") or "")[:10], "place": _place(r.get("Аукцион")),
                             "lot": f"{(r.get('Лейн') or '').strip()}/{(r.get('Лот #') or '').strip()}".strip("/"),
                             "lane": (r.get("Лейн") or "").strip(), "run": (r.get("Лот #") or "").strip(),
                             "car": f"{r.get('Год') or ''} {(r.get('Марка / модель') or '').replace('(no trim)', '')}".strip(),
                             "make_model": (r.get("Марка / модель") or "").strip(), "miles": _num(r.get("Пробег, mi") or r.get("Пробег (mi)")),
                             "sold": result.startswith("продано") and bool(price), "result": (r.get("Результат") or "").strip(),
                             "price": price if result.startswith("продано") else None, "buyer": (r.get("Покупатель") or "").strip(),
                             "under": (r.get("2-й участник (андербиддер)") or "").strip(), "underbid": _num(r.get("Ставка андербиддера")),
                             "dealers": _num(r.get("Кол-во дилеров")), "bids": _num(r.get("Кол-во ставок"))})
            elif r.get("Тип ставки") == "Дилер" and r.get("Дилер"):
                try:
                    step = int(float(r.get("Шаг №") or 0))
                except ValueError:
                    step = 0
                steps[vin].append((step, r["Дилер"].strip(), _num(r.get("Сумма ставки")) or 0.0))
    return lots, steps


def _file_day(path: Path) -> str:
    try:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
            for r in csv.DictReader(handle):
                day = (r.get("Дата торгов") or "")[:10]
                if re.fullmatch(r"\d{4}-\d\d-\d\d", day):
                    return day
                break
    except OSError:
        return ""
    return results._logger_date(path)


def files(folders: list[Path]) -> dict[str, Path]:
    """День торгов → файл записи торгов (CSV). Несколько файлов за день — берём самый полный (больше лотов), потом — последний."""
    best: dict[str, tuple[int, float, Path]] = {}
    for folder in folders:
        try:
            items = list(Path(folder).iterdir())
        except OSError:
            continue
        for path in items:
            named = results.LOGGER_NAME.match(path.name)
            if not named or named.group(1).lower() != "all" or path.suffix.lower() != ".csv" or not path.is_file():
                continue
            day = _file_day(path)
            if not day:
                continue
            try:
                size, when = path.stat().st_size, path.stat().st_mtime
            except OSError:
                continue
            if day not in best or (size, when) > best[day][:2]:
                best[day] = (size, when, path)
    return {day: item[2] for day, item in sorted(best.items())}


def latest(folders: list[Path]) -> dict:
    found = files(folders)
    if not found:
        return {}
    day = max(found)
    return {"day": day, "file": found[day].name}


# ---------------------------------------------------------------- разбор

def ladder(steps: list[tuple[int, str, float]], buyer: str) -> tuple[str, str]:
    """(кто торговался — макс. ставка каждого, купивший с ✔; цепочка ставок по шагам)."""
    steps = sorted(steps)
    best: dict[str, float] = {}
    for _, dealer, amount in steps:
        best[dealer] = max(best.get(dealer, 0.0), amount)
    who = " · ".join(f"{'✔ ' if d == buyer else ''}{_short(d)} ${a:,.0f}" for d, a in sorted(best.items(), key=lambda x: -x[1]))
    chain = " → ".join(f"{_short(d)} {a:,.0f}" for _, d, a in steps)
    return who, chain


def _tracked(name: str, dealers: list[str]) -> str:
    """Какой из отслеживаемых дилеров: «MY CAR INC» и «MY CAR CORP» — оба MY CAR (по словам, без LLC / INC)."""
    words = _name(name).split()
    for key in dealers:
        k = _name(key).split()
        if k and words[:len(k)] == k:
            return key
    return ""


def _forecast(forecasts: dict[str, dict], vin: str, day: str) -> dict:
    rec = forecasts.get(f"{vin}|{day}")
    if rec:
        return rec
    try:
        d0 = dt.date.fromisoformat(day)
    except ValueError:
        return {}
    for shift in (-1, 1):
        rec = forecasts.get(f"{vin}|{(d0 + dt.timedelta(days=shift)).isoformat()}")
        if rec:
            return rec
    return {}


def _kbb(f: dict) -> float | None:
    return _num(f.get("kbb_private_party_usd")) if f.get("kbb_kind") == "KBB" else None


def _carfax_group(summary: dict) -> str:
    bad = any(summary.get(k) for k in ("structural", "total_loss", "airbags", "title"))
    acc, owners = summary.get("accidents"), summary.get("owners")
    if acc == 0 and not bad:
        return CARFAX_GROUPS[0] if owners == 1 else CARFAX_GROUPS[1] if (owners or 0) >= 2 else ""
    return CARFAX_GROUPS[2] if acc or bad else ""


def _day_stats(lots: list[dict], forecasts: dict[str, dict], day: str) -> dict:
    sold = [x for x in lots if x["sold"]]
    clean, can, pop = [], [], []
    for x in sold:
        f = _forecast(forecasts, x["vin"], day)
        notes, kbb, ceiling = f.get("auction_notes") or "", _kbb(f), _num(f.get("calc_max_bid_usd"))
        if kbb and notes and not HEAVY.search(notes):
            clean.append(x["price"] / kbb)
        if str(f.get("verdict") or "").startswith("МОЖНО") and ceiling:
            can.append(x["price"] / ceiling)
        if any(re.search(rx, x["make_model"], re.I) for _, rx in POPULAR[:4]) and not HEAVY.search(notes):
            pop.append(x["price"])
    return {"day": day, "wd": WEEKDAYS[dt.date.fromisoformat(day).weekday()], "lots": len(lots), "sold": len(sold),
            "median": _med([x["price"] for x in sold]), "sum": sum(x["price"] for x in sold),
            "dealers": _med([x["dealers"] for x in sold]), "bids": _med([x["bids"] for x in sold]),
            "clean_kbb": _med(clean), "clean_n": len(clean), "can_ceiling": _med(can), "can_n": len(can), "pop_median": _med(pop), "pop_n": len(pop)}


def build(day: str, found: dict[str, Path], forecasts: dict[str, dict], history: dict[str, dict], dealers: list[str],
          carfax_data: dict[str, dict] | None = None, trend_days: int = 8, same_weekday: int = 3, history_days: int = 35) -> dict:
    """Всё о дне торгов `day` по файлу found[day]: словарь для страницы и Excel."""
    path = found.get(day)
    if not path:
        return {}
    seen: set[str] = set()
    dealers = [d for d in dealers if _name(d) and not (_name(d) in seen or seen.add(_name(d)))]     # без повторов (список /followup + свои)
    lots, steps = read(path)
    by_vin = {x["vin"]: x for x in lots if x["vin"]}
    sold = [x for x in lots if x["sold"]]
    fc = {x["vin"]: _forecast(forecasts, x["vin"], day) for x in lots}
    notes = lambda x: fc[x["vin"]].get("auction_notes") or ""
    kbb = lambda x: _kbb(fc[x["vin"]])
    ceiling = lambda x: _num(fc[x["vin"]].get("calc_max_bid_usd"))
    lad = {v: ladder(steps.get(v, []), x["buyer"]) for v, x in by_vin.items()}
    wd = dt.date.fromisoformat(day).weekday()
    prev_days = [d for d in sorted(found, reverse=True) if d < day and dt.date.fromisoformat(d).weekday() == wd][:same_weekday]
    prev = {d: read(found[d]) for d in prev_days}

    def car_row(x: dict, **extra) -> dict:
        f = fc[x["vin"]]
        return {"date": x.get("date") or day, "place": x["place"], "lot": x["lot"], "lane": x.get("lane", ""), "run": x.get("run", ""),
                "car": x["car"], "miles": x["miles"], "vin": x["vin"], "result": x["result"],
                "price": x["price"], "buyer": x["buyer"], "under": x["under"], "underbid": x["underbid"], "dealers": x["dealers"],
                "kbb": kbb(x), "kbb_est": _num(f.get("kbb_estimate_usd")), "ceiling": ceiling(x), "market": _num(f.get("market_estimate_usd")),
                "verdict": f.get("verdict") or "", "notes": notes(x), "who": lad.get(x["vin"], ("", ""))[0], "chain": lad.get(x["vin"], ("", ""))[1], **extra}

    # площадки против прошлых таких же дней недели
    def places(items: list[dict]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for x in items:
            p = out.setdefault(x["place"], {"lots": 0, "sold": [], "dealers": []})
            p["lots"] += 1
            if x["sold"]:
                p["sold"].append(x["price"])
                p["dealers"].append(x["dealers"])
        return {k: {"lots": v["lots"], "sold": len(v["sold"]), "median": _med(v["sold"]), "sum": sum(v["sold"]), "dealers": _med(v["dealers"])}
                for k, v in out.items()}
    pl_today = places(lots)
    pl_prev = {d: places(items) for d, (items, _) in prev.items()}

    # тренды: последние дни торгов (любой день недели)
    trend = []
    for d in [d for d in sorted(found) if d <= day][-trend_days:]:
        items = lots if d == day else (prev[d][0] if d in prev else read(found[d])[0])
        trend.append(_day_stats(items, forecasts, d))

    # ваши ставки и покупки; машины с вашим MP без ставки
    ours = []
    for x in lots:
        mine = [a for _, d, a in steps.get(x["vin"], []) if _mine(d)]
        mp = _num(fc[x["vin"]].get("my_proxy_usd"))
        if not mine and not _mine(x["buyer"]) and not mp:
            continue
        my_max = max(mine) if mine else None
        won = _mine(x["buyer"])
        bid = my_max or mp
        if won:
            verdict = "купили"
        elif not x["sold"]:
            verdict = x["result"] or "не продана"
        elif not my_max:
            verdict = f"ставки на торгах не было (MP ${mp:,.0f}), ушла за ${x['price']:,.0f}"
        elif ceiling(x) and x["price"] <= ceiling(x):
            verdict = f"не хватило ${x['price'] - bid:,.0f} — а ушла не дороже нашего потолка (запас ${ceiling(x) - x['price']:,.0f})"
        else:
            verdict = f"не хватило ${x['price'] - bid:,.0f}" + (f"; дороже потолка на ${x['price'] - ceiling(x):,.0f}" if ceiling(x) else "")
        ours.append(car_row(x, mp=mp, my_max=my_max, won=won, second=_mine(x["under"]), gap=(x["price"] - bid) if x["price"] and bid and not won else None,
                            verdict_text=verdict))
    ours.sort(key=lambda o: (not o["won"], o["my_max"] is None, o["place"], o["lot"]))
    bids_only = [o for o in ours if o["my_max"]]

    # друзья — дилеры, за которыми следим
    def dealer_stats(items: list[dict], st: dict, key: str) -> tuple[list, list, list]:
        bought = [x for x in items if x["sold"] and _tracked(x["buyer"], [key])]
        tried = [x for x in items if any(_tracked(d, [key]) for _, d, _ in st.get(x["vin"], []))]
        second = [x for x in items if x["sold"] and _tracked(x["under"], [key]) and not _tracked(x["buyer"], [key])]
        return bought, tried, second
    friends = []
    for key in dealers:
        b, t, s2 = dealer_stats(lots, steps, key)
        hist = {d: len(dealer_stats(items, st, key)[0]) for d, (items, st) in prev.items()}
        if not (b or t or any(hist.values())):
            continue
        shares = [x["price"] / kbb(x) for x in b if kbb(x) and not HEAVY.search(notes(x))]
        friends.append({"dealer": key, "n": len(b), "sum": sum(x["price"] for x in b), "median": _med([x["price"] for x in b]),
                        "tried": len(t), "second": len(s2), "heavy": sum(1 for x in b if HEAVY.search(notes(x))), "kbb_share": _med(shares),
                        "places": collections.Counter(x["place"] for x in b).most_common(), "prev": hist,
                        "names": sorted({x["buyer"] for x in b}),
                        "cars": [car_row(x) for x in sorted(b, key=lambda x: (x["place"], x["lane"], _num(x["run"]) or 0))],
                        "seconds": [car_row(x) for x in s2],
                        "lost": [car_row(x, their=max(a for _, d, a in steps.get(x["vin"], []) if _tracked(d, [key])))
                                 for x in sorted(t, key=lambda x: (x["place"], x["lane"], _num(x["run"]) or 0)) if not _tracked(x["buyer"], [key])],
                        "history": []})
    friends.sort(key=lambda f: (-f["n"], -f["tried"]))
    # покупки друзей за прошлые дни (до history_days дней назад) — какие машины, где, почём
    d0 = dt.date.fromisoformat(day)
    by_key = {f["dealer"]: f for f in friends}
    for d in sorted((d for d in found if d < day and (d0 - dt.date.fromisoformat(d)).days <= history_days), reverse=True):
        items = prev[d][0] if d in prev else read(found[d])[0]
        for x in items:
            key = _tracked(x["buyer"], dealers) if x["sold"] else ""
            if not key:
                continue
            if key not in by_key:
                by_key[key] = {"dealer": key, "n": 0, "sum": 0, "median": None, "tried": 0, "second": 0, "heavy": 0, "kbb_share": None,
                               "places": [], "prev": {}, "names": [], "cars": [], "seconds": [], "lost": [], "history": []}
                friends.append(by_key[key])
            by_key[key]["history"].append({"date": d, "place": x["place"], "lot": x["lot"], "lane": x["lane"], "run": x["run"], "car": x["car"],
                                           "miles": x["miles"], "vin": x["vin"], "price": x["price"], "buyer": x["buyer"], "under": x["under"],
                                           "underbid": x["underbid"], "dealers": x["dealers"]})

    # топ покупателей
    by_buyer = collections.defaultdict(list)
    for x in sold:
        if x["buyer"]:
            by_buyer[x["buyer"]].append(x["price"])
    buyers = sorted(([b, len(v), sum(v), _med(v)] for b, v in by_buyer.items()), key=lambda r: (-r[1], -r[2]))[:25]

    # модели: сегодня против прошлых таких же дней
    def models(items: list[dict], with_kbb: bool) -> dict[str, dict]:
        g = collections.defaultdict(list)
        for x in items:
            if x["sold"]:
                m = next((name for name, rx in POPULAR if re.search(rx, x["make_model"], re.I)), "")
                if m:
                    g[m].append(x)
        out = {}
        for m, xs in g.items():
            shares = [x["price"] / kbb(x) for x in xs if with_kbb and kbb(x) and not HEAVY.search(notes(x))]
            out[m] = {"n": len(xs), "median": _med([x["price"] for x in xs]), "year": _med([_num(x["car"][:4]) for x in xs]),
                      "miles": _med([x["miles"] for x in xs]), "kbb_share": _med(shares), "kbb_n": len(shares)}
        return out
    md_today = models(lots, True)
    md_prev = {d: models(items, False) for d, (items, _) in prev.items()}

    # отобранные, ушли не дороже потолка
    picks = [x for x in sold if str(fc[x["vin"]].get("verdict") or "").startswith(("МОЖНО", "ОСМОТР", "РИСК")) and ceiling(x)]
    below = sorted((car_row(x, margin=ceiling(x) - x["price"], clean=not HEAVY.search(notes(x))) for x in picks if x["price"] <= ceiling(x)),
                   key=lambda r: (not r["clean"], -r["margin"]))
    clean_kbb = [x["price"] / kbb(x) for x in sold if kbb(x) and notes(x) and not HEAVY.search(notes(x))]
    major = [x for x in sold if MAJOR.search(notes(x)) and (kbb(x) or _num(fc[x["vin"]].get("kbb_estimate_usd")))]
    no_title = [x for x in sold if NO_TITLE.search(notes(x))]

    # вернулись: VIN уже продавался раньше
    earlier = collections.defaultdict(list)
    for rec in history.values():
        if rec.get("vin") and rec.get("outcome") == "Sold" and rec.get("buyer") and rec.get("date", "") < day and _num(rec.get("price")):
            earlier[rec["vin"]].append(rec)
    returned = []
    for x in lots:
        h = sorted(earlier.get(x["vin"], []), key=lambda r: r["date"])
        if h:
            first = h[-1]
            p0 = _num(first.get("price"))
            returned.append(car_row(x, first_buyer=first.get("buyer", ""), first_date=first.get("date", ""), first_price=p0,
                                    change=(x["price"] / p0 - 1) if x["price"] and p0 else None, same=bool(x["buyer"]) and _name(x["buyer"]) == _name(first.get("buyer"))))
    returned.sort(key=lambda r: r["change"] if r["change"] is not None else 9)

    # кто набивает цену: ставит много, покупает мало, часто второй
    stat = collections.defaultdict(lambda: [0, 0, 0])
    for x in lots:
        for d in {d for _, d, _ in steps.get(x["vin"], [])}:
            stat[d][0] += 1
            if d == x["buyer"]:
                stat[d][1] += 1
            elif d == x["under"]:
                stat[d][2] += 1
    pushers = sorted(([d, *v] for d, v in stat.items() if v[0] >= 15 and v[1] <= v[0] * 0.12), key=lambda r: -r[3])[:15]

    # Carfax: 1 владелец, 0 ДТП против остальных
    cfx = []
    for x in sold:
        rec = (carfax_data or {}).get(x["vin"])
        if not rec or not kbb(x):
            continue
        grp = _carfax_group(rec.get("summary") or {})
        if grp:
            s = rec.get("summary") or {}
            cfx.append(car_row(x, group=grp, owners=s.get("owners"), accidents=s.get("accidents"), heavy=bool(HEAVY.search(notes(x))),
                               rental="аренда" in (s.get("usage") or [])))
    groups = []
    for g in CARFAX_GROUPS:
        xs = [c for c in cfx if c["group"] == g and not c["heavy"]]      # без Major / рамы / титула: иначе сравниваем дефекты, а не историю
        if not xs:
            continue
        err = [(c["price"] - c["market"]) / c["market"] for c in xs if c["market"]]
        with_ceiling = [c for c in xs if c["ceiling"]]
        groups.append({"group": g, "n": len(xs), "kbb_share": _med([c["price"] / c["kbb"] for c in xs]), "bias": _med(err),
                       "error": _med([abs(e) for e in err]), "below": sum(1 for c in with_ceiling if c["price"] <= c["ceiling"]),
                       "with_ceiling": len(with_ceiling), "dealers": _med([c["dealers"] for c in xs])})
    chances = sorted((c for c in cfx if c["group"] == CARFAX_GROUPS[0] and not c["heavy"] and c["ceiling"] and c["price"] <= c["ceiling"]),
                     key=lambda c: -(c["ceiling"] - c["price"]))

    return {
        "day": day, "wd": WEEKDAYS[wd], "file": path.name, "days": sorted(found), "prev_days": prev_days,
        "head": _day_stats(lots, forecasts, day),
        "places": [{"place": p, **v, "prev": {d: pl_prev[d].get(p) for d in prev_days}} for p, v in sorted(pl_today.items())],
        "trend": trend, "ours": ours,
        "ours_summary": {"lots": len(bids_only), "won": sum(1 for o in ours if o["won"]), "second": sum(1 for o in bids_only if o["second"]),
                         "below": sum(1 for o in bids_only if not o["won"] and o["ceiling"] and o["price"] and o["price"] <= o["ceiling"]),
                         "gap": _med([o["gap"] for o in bids_only if o["gap"]]),
                         "share": _med([o["my_max"] / o["price"] for o in bids_only if o["price"] and not o["won"]])},
        "friends": friends, "buyers": buyers,
        "models": [{"model": m, **v, "prev": {d: md_prev[d].get(m) for d in prev_days}} for m, v in sorted(md_today.items(), key=lambda kv: -kv[1]["n"])],
        "below": below, "picks": len(picks), "price_to_ceiling": _med([x["price"] / ceiling(x) for x in picks]),
        "clean_kbb": _med(clean_kbb),
        "major": {"n": len(major), "share": _med([x["price"] / (kbb(x) or _num(fc[x["vin"]].get("kbb_estimate_usd"))) for x in major]),
                  "list": [car_row(x) for x in major]},
        "no_title": {"n": len(no_title), "of": sum(1 for x in sold if notes(x)), "share": _med([x["price"] / kbb(x) for x in no_title if kbb(x)]),
                     "list": [car_row(x) for x in sorted(no_title, key=lambda x: -x["price"])]},
        "returned": returned, "pushers": pushers,
        "carfax": {"groups": groups, "chances": chances, "n": len(cfx)},
        "all": [car_row(x) for x in lots],
    }


# ---------------------------------------------------------------- страница

def _m(v) -> str:
    n = _num(v)
    return f"${n:,.0f}" if n is not None else "—"


def _p(v) -> str:
    return f"{v * 100:.0f}%" if isinstance(v, (int, float)) else "—"


def _dd(day: str) -> str:
    return f"{day[8:10]}.{day[5:7]}" if len(day) >= 10 else day


def _chain(r: dict) -> str:
    if not r.get("who"):
        return ""
    return (f"<details><summary class=m>кто торговался: {esc(r['who'])}</summary><div class=m>{esc(r['chain'])}</div></details>")


def _table(head: list[str], rows: list[list[str]], empty: str = "нет") -> str:
    if not rows:
        return f"<p class=m>{esc(empty)}</p>"
    th = "".join(f"<th>{h}</th>" for h in head)
    return f"<table><tr>{th}</tr>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>"


def _car_cell(r: dict) -> str:
    return f"<b>{esc(r['place'])} {esc(r['lot'])}</b> · {esc(r['car'])} · {(r.get('miles') or 0):,.0f} mi{_chain(r)}"


def page(rep: dict) -> str:
    if not rep:
        body = ("<div class=card>Файлов записи торгов (auction_all_….csv) пока нет. Скачайте итоги торгов расширением "
                "«Скачать итоги (CSV)» — файл попадёт в «Загрузки», и разбор появится здесь сам.</div>")
        return _wrap("Разбор дня торгов", body)
    h, day = rep["head"], rep["day"]
    nav = " ".join(f'<a href="/day_review?day={d}"{" class=on" if d == day else ""}>{_dd(d)} {WEEKDAYS[dt.date.fromisoformat(d).weekday()]}</a>'
                   for d in rep["days"][-10:])
    parts = [f"""<div class=card><p class=nav>{nav} · <a href="/day_review.xlsx?day={day}">⬇ Excel</a></p>
<h2>Торги {_dd(day)} ({rep['wd']}) — {esc(rep['file'])}</h2>
<p>Лотов {h['lots']}, продано {h['sold']} на {_m(h['sum'])}; медиана {_m(h['median'])}; дилеров на лот {h['dealers'] or '—'}.
Чистые машины (без тяжёлых замечаний) ушли за {_p(h['clean_kbb'])} от KBB ({h['clean_n']}); «МОЖНО» — за {_p(h['can_ceiling'])} нашего потолка ({h['can_n']}).</p></div>"""]
    # рынок
    prev = rep["prev_days"]
    rows = [[esc(p["place"]), f"{p['sold']}/{p['lots']}", _m(p["median"]), str(p["dealers"] or "—")] +
            [f"{(p['prev'].get(d) or {}).get('sold', '—')} / {_m((p['prev'].get(d) or {}).get('median'))}" for d in prev] for p in rep["places"]]
    trend = [[f"{_dd(t['day'])} {t['wd']}", str(t["sold"]), _m(t["median"]), str(t["dealers"] or "—"), f"{_p(t['clean_kbb'])} ({t['clean_n']})",
              f"{_p(t['can_ceiling'])} ({t['can_n']})", _m(t["pop_median"])] for t in rep["trend"]]
    parts.append(f"""<div class=card><h2>Рынок</h2>{_table(['Площадка', 'Продано', 'Медиана', 'Дилеров'] + [f'{_dd(d)}: продано / медиана' for d in prev], rows)}
<h3>Недельные тренды</h3><p class=m>Цена ÷ KBB у чистых машин — лучший градусник рынка: не зависит от того, какие машины выставили. «МОЖНО» ÷ потолок — насколько близко к нашему потолку уходят машины, которые мы отобрали (больше 100% — дороже потолка).</p>
{_table(['День', 'Продано', 'Медиана', 'Дилеров', 'Чистые ÷ KBB', '«МОЖНО» ÷ потолок', 'Civic / Corolla / Camry / Accord'], trend)}</div>""")
    # ваши ставки
    s = rep["ours_summary"]
    rows = [[_car_cell(o), _m(o["mp"]), _m(o["my_max"]), _m(o["price"]), esc(o["buyer"]), esc(o["under"]), _m(o["ceiling"]), _m(o["kbb"]),
             ("<b class=ok>" if o["won"] else "<b class=bad>" if o["ceiling"] and o["price"] and o["price"] <= o["ceiling"] and o["my_max"] else "<b>") +
             esc(o["verdict_text"]) + "</b>", f"<span class=m>{esc(o['notes'][:80])}</span>"] for o in rep["ours"]]
    parts.append(f"""<div class=card><h2>Ваши ставки</h2><p>Ставили на {s['lots']} машин, купили {s['won']}, вторыми были {s['second']} раз.
Ушли не дороже нашего потолка, а не купили: <b>{s['below']}</b>. Обычно не хватало {_m(s['gap'])}; ваша ставка — {_p(s['share'])} от цены, за которую ушла машина.</p>
{_table(['Машина (нажмите — кто торговался)', 'MP', 'Ставка', 'Ушла за', 'Купил', '2-й', 'Потолок', 'KBB', 'Итог', 'Замечания'], rows, 'ставок не было')}</div>""")
    # друзья: сводка, потом по каждому — что купил (на виду), где ставил и проиграл, покупки за прошлые дни
    rows, blocks = [], []
    for f in rep["friends"]:
        rows.append([f"<a href='#d-{re.sub(r'[^A-Za-z0-9]+', '-', f['dealer'])}'><b>{esc(f['dealer'])}</b></a>", str(f["n"]), _m(f["sum"]), _m(f["median"]), str(f["heavy"]),
                     str(f["tried"]), str(f["second"]), " · ".join(f"{_dd(d)}: {n}" for d, n in f["prev"].items()), esc(", ".join(f"{p} {n}" for p, n in f["places"]))])
        bought = [[esc(c["place"]), esc(c["lane"]), esc(c["run"]), esc(c["car"]) + _chain(c), f"{(c['miles'] or 0):,.0f}", f"<span class=m>{esc(c['vin'])}</span>",
                   f"<b>{_m(c['price'])}</b>", esc(c["under"]) + (f" {_m(c['underbid'])}" if c["underbid"] else ""), _m(c["kbb"] or c["kbb_est"]), _m(c["ceiling"]),
                   f"<span class=m>{esc(c['notes'][:90])}</span>"] for c in f["cars"]]
        lost = [[esc(c["place"]), esc(c["lane"]), esc(c["run"]), esc(c["car"]) + _chain(c), _m(c["their"]), _m(c["price"]), esc(c["buyer"])] for c in f["lost"]]
        hist = [[_dd(c["date"]), esc(c["place"]), esc(c["lane"]), esc(c["run"]), esc(c["car"]), f"{(c['miles'] or 0):,.0f}", f"<span class=m>{esc(c['vin'])}</span>",
                 _m(c["price"]), esc(c["under"])] for c in f["history"]]
        if not (bought or lost or hist):
            continue
        head = ["Аукцион", "Линия", "Лот", "Машина (нажмите — кто торговался)", "Пробег", "VIN", "Цена", "2-й участник", "KBB", "Наш потолок", "Замечания"]
        blocks.append(f"""<h3 id='d-{re.sub(r'[^A-Za-z0-9]+', '-', f['dealer'])}'>{esc(f['dealer'])}: купил {f['n']}{' — ' + esc(', '.join(f['names'])) if f['names'] else ''}</h3>
{_table(head, bought, 'сегодня ничего не купил')}
{f"<details><summary>Ставил, но не купил ({len(lost)})</summary>" + _table(['Аукцион', 'Линия', 'Лот', 'Машина', 'Его ставка', 'Ушла за', 'Купил'], lost) + "</details>" if lost else ""}
{f"<details><summary>Покупки за прошлые дни ({len(hist)})</summary>" + _table(['День', 'Аукцион', 'Линия', 'Лот', 'Машина', 'Пробег', 'VIN', 'Цена', '2-й'], hist) + "</details>" if hist else ""}""")
    parts.append(f"""<div class=card><h2>Друзья — дилеры, за которыми следим</h2>
{_table(['Дилер (нажмите — его машины)', 'Купил', 'Сумма', 'Медиана', 'С тяжёлыми замечаниями', 'Ставил (лотов)', 'Вторым', 'Купил в прошлые такие дни', 'Где купил'], rows, 'сегодня не торговались')}
{''.join(blocks)}</div>""")
    # возможности
    rows = [[_car_cell(r), _m(r["price"]), _m(r["ceiling"]), _m(r["margin"]), _m(r["kbb"] or r["kbb_est"]), esc(r["buyer"]),
             esc(r["verdict"]), f"<span class=m>{esc(r['notes'][:70])}</span>"] for r in rep["below"][:40]]
    parts.append(f"""<div class=card><h2>Отобранные машины, ушли не дороже нашего потолка</h2>
<p>Отобрано (МОЖНО / ОСМОТР / РИСК) {rep['picks']}, из них не дороже потолка — {len(rep['below'])}; обычно уходят за {_p(rep['price_to_ceiling'])} потолка. Сверху — без тяжёлых замечаний.</p>
{_table(['Машина', 'Ушла за', 'Потолок', 'Запас', 'KBB', 'Купил', 'Вердикт', 'Замечания'], rows)}</div>""")
    # Carfax
    c = rep["carfax"]
    rows = [[esc(g["group"]), str(g["n"]), _p(g["kbb_share"]), (f"{g['bias'] * 100:+.0f}%" if g["bias"] is not None else "—"), _p(g["error"]),
             f"{g['below']} из {g['with_ceiling']}", str(g["dealers"] or "—")] for g in c["groups"]]
    ch = [[_car_cell(r), _m(r["price"]), _m(r["ceiling"]), _m(r["kbb"]), _p(r["price"] / r["kbb"]), esc(r["buyer"])] for r in c["chances"]]
    parts.append(f"""<div class=card><h2>Carfax: 1 владелец и 0 ДТП</h2>
<p class=m>Машины с Carfax и настоящим KBB, без тяжёлых замечаний аукциона (Major, рама, титул). «Против прогноза» — на сколько цена выше (+) или ниже (−) нашей средней цены покупки.</p>
{_table(['Carfax', 'Машин', 'Цена ÷ KBB', 'Против прогноза', 'Ошибка прогноза', 'Не дороже потолка', 'Дилеров'], rows, 'Carfax у проданных машин пока нет')}
<h3>1 владелец, 0 ДТП, без тяжёлых замечаний — ушли не дороже потолка</h3>{_table(['Машина', 'Ушла за', 'Потолок', 'KBB', '÷ KBB', 'Купил'], ch)}</div>""")
    # остальное
    mj, nt = rep["major"], rep["no_title"]
    rows = [[esc(m["model"]), str(m["n"]), _m(m["median"]), f"{m['year']:.0f}" if m["year"] else "—", f"{m['miles'] or 0:,.0f}", _p(m["kbb_share"])] +
            [f"{(m['prev'].get(d) or {}).get('n', 0)} / {_m((m['prev'].get(d) or {}).get('median'))}" for d in prev] for m in rep["models"]]
    parts.append(f"""<div class=card><h2>Модели</h2>{_table(['Модель', 'Продано', 'Медиана', 'Год', 'Пробег', 'Чистые ÷ KBB'] + [f'{_dd(d)}' for d in prev], rows)}
<p>Major-дефекты (двигатель / коробка): {mj['n']}, уходят за {_p(mj['share'])} от KBB (чистые — {_p(rep['clean_kbb'])}).
Без титула: {nt['n']} из {nt['of']} — за {_p(nt['share'])} от KBB.</p></div>""")
    rows = [[esc(b[0]), str(b[1]), _m(b[2]), _m(b[3])] for b in rep["buyers"]]
    push = [[esc(p[0]), str(p[1]), str(p[2]), str(p[3])] for p in rep["pushers"]]
    ret = [[_car_cell(r), esc(r["first_buyer"]), _dd(r["first_date"]), _m(r["first_price"]), _m(r["price"]), esc(r["buyer"]),
            (f"{r['change'] * 100:+.0f}%" if r["change"] is not None else "—")] for r in rep["returned"][:40]]
    parts.append(f"""<div class=card><h2>Покупатели</h2>{_table(['Покупатель', 'Машин', 'Сумма', 'Медиана'], rows)}
<h3>Кто набивает цену: ставит много, покупает мало</h3>{_table(['Дилер', 'Ставил (лотов)', 'Купил', 'Остался вторым'], push)}
<h3>Вернулись на торги ({len(rep['returned'])})</h3>{_table(['Машина', 'Купил раньше', 'Когда', 'За сколько', 'Сегодня', 'Купил сегодня', 'Изменение'], ret)}</div>""")
    return _wrap(f"Разбор торгов {_dd(day)}", "".join(parts))


def _wrap(title: str, body: str) -> str:
    return f"""<!doctype html><html lang=ru><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>
:root{{--bg:#f6f6f3;--fg:#1c1c1a;--m:#62625c;--card:#fff;--line:#e2e2dc;--bad:#b3261e;--ok:#1e6b34;--acc:#1f3864}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151514;--fg:#ececea;--m:#a2a29c;--card:#1f1f1d;--line:#34342f;--bad:#f2b8b5;--ok:#a8dab5;--acc:#9db4e0}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}}main{{max-width:1200px;margin:0 auto;padding:20px 16px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:12px 0;overflow-x:auto}}
table{{border-collapse:collapse;width:100%;font-size:13px;margin-bottom:8px}}td,th{{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}
.m{{color:var(--m);font-size:12px}}.bad{{color:var(--bad)}}.ok{{color:var(--ok)}}h2{{margin:4px 0 8px;font-size:19px}}h3{{font-size:15px;margin:14px 0 4px}}
.nav a{{margin-right:6px;color:var(--acc)}}.nav a.on{{font-weight:700;text-decoration:none}}details summary{{cursor:pointer}}
</style></head><body><main><h1>{esc(title)}</h1>{body}</main></body></html>"""


# ---------------------------------------------------------------- Excel

def xlsx(rep: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill("solid", fgColor="1F3864")
    good, bad = PatternFill("solid", fgColor="E2EFDA"), PatternFill("solid", fgColor="FCE4D6")
    money = '"$"#,##0'
    wb = Workbook()
    wb.remove(wb.active)

    def sheet(title: str, head: list[str], rows: list[list], widths: list[int], money_cols=(), pct_cols=(), fills=None, chains=None) -> None:
        ws = wb.create_sheet(title[:31])
        if chains is not None:
            head = list(head) + ["Кто торговался (макс. ставка)", "Цепочка ставок"]
            rows = [list(r) + [c.get("who", ""), c.get("chain", "")] for r, c in zip(rows, chains)]
            widths = list(widths) + [46, 80]
        ws.append(head)
        for cell in ws[1]:
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), head_fill
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        for i, row in enumerate(rows):
            ws.append(row)
            if fills and fills[i]:
                for cell in ws[ws.max_row]:
                    cell.fill = fills[i]
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for col in money_cols:
            for cell in ws[get_column_letter(col)][1:]:
                cell.number_format = money
        for col in pct_cols:
            for cell in ws[get_column_letter(col)][1:]:
                cell.number_format = "0%"
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    if not rep:
        sheet("Нет данных", ["Файлов записи торгов нет"], [], [40])
    else:
        prev = rep["prev_days"]
        sheet("Площадки", ["Площадка", "Лотов", "Продано", "Медиана", "Сумма", "Дилеров на лот"] + [f"{h} {_dd(d)}" for d in prev for h in ("Продано", "Медиана")],
              [[p["place"], p["lots"], p["sold"], p["median"], p["sum"], p["dealers"]] +
               [v for d in prev for v in ((p["prev"].get(d) or {}).get("sold"), (p["prev"].get(d) or {}).get("median"))] for p in rep["places"]],
              [12, 7, 8, 10, 12, 9] + [9, 10] * len(prev), money_cols=(4, 5) + tuple(8 + 2 * i for i in range(len(prev))))
        sheet("Тренды недель", ["День", "", "Лотов", "Продано", "Медиана", "Сумма", "Дилеров на лот", "Ставок на лот", "Чистые ÷ KBB", "Чистых с KBB",
                                "«МОЖНО» ÷ потолок", "«МОЖНО»", "Civic/Corolla/Camry/Accord: медиана", "Сколько"],
              [[t["day"], t["wd"], t["lots"], t["sold"], t["median"], t["sum"], t["dealers"], t["bids"], t["clean_kbb"], t["clean_n"], t["can_ceiling"],
                t["can_n"], t["pop_median"], t["pop_n"]] for t in rep["trend"]],
              [11, 4, 7, 8, 10, 12, 9, 9, 10, 9, 11, 8, 12, 8], money_cols=(5, 6, 13), pct_cols=(9, 11))
        o = rep["ours"]
        sheet("Ваши ставки", ["Площадка", "Лот", "Машина", "Пробег", "MP", "Ставка на торгах", "Ушла за", "Не хватило", "Потолок", "KBB PP", "Купил", "2-й участник",
                              "Итог", "Замечания", "VIN"],
              [[r["place"], r["lot"], r["car"], r["miles"], r["mp"], r["my_max"], r["price"], r["gap"], r["ceiling"], r["kbb"], r["buyer"], r["under"],
                r["verdict_text"], r["notes"], r["vin"]] for r in o],
              [10, 7, 32, 9, 9, 10, 10, 10, 10, 9, 24, 24, 46, 40, 19], money_cols=(5, 6, 7, 8, 9, 10),
              fills=[good if r["won"] else bad if r["my_max"] and r["ceiling"] and r["price"] and r["price"] <= r["ceiling"] else None for r in o], chains=o)
        f = rep["friends"]
        sheet("Друзья (сводка)", ["Дилер", "Купил", "Сумма", "Медиана", "С тяжёлыми замечаниями", "Ставил (лотов)", "Остался вторым", "Чистые ÷ KBB"] +
              [f"Купил {_dd(d)}" for d in prev] + ["Где купил", "Как называется"],
              [[x["dealer"], x["n"], x["sum"], x["median"], x["heavy"], x["tried"], x["second"], x["kbb_share"]] + [x["prev"].get(d) for d in prev] +
               [", ".join(f"{p} {n}" for p, n in x["places"]), ", ".join(x["names"])] for x in f],
              [22, 7, 11, 9, 11, 9, 9, 9] + [9] * len(prev) + [36, 36], money_cols=(3, 4), pct_cols=(8,))
        cars = [(x["dealer"], c) for x in f for c in x["cars"]]
        sheet("Друзья — что купили", ["Дилер", "Как записан", "День", "Аукцион", "Линия", "Лот", "Машина", "Пробег", "VIN", "Цена", "2-й участник", "Его ставка",
                                     "Дилеров", "KBB (≈)", "Наш потолок", "Замечания"],
              [[d, c["buyer"], c["date"], c["place"], c["lane"], c["run"], c["car"], c["miles"], c["vin"], c["price"], c["under"], c["underbid"], c["dealers"],
                c["kbb"] or c["kbb_est"], c["ceiling"], c["notes"]] for d, c in cars],
              [20, 24, 11, 10, 6, 6, 32, 9, 19, 9, 24, 9, 8, 10, 10, 40], money_cols=(10, 12, 14, 15), chains=[c for _, c in cars])
        lost = [(x["dealer"], c) for x in f for c in x["lost"]]
        sheet("Друзья — где ставили", ["Дилер", "Аукцион", "Линия", "Лот", "Машина", "Пробег", "VIN", "Его ставка", "Ушла за", "Купил", "Наш потолок", "Замечания"],
              [[d, c["place"], c["lane"], c["run"], c["car"], c["miles"], c["vin"], c["their"], c["price"], c["buyer"], c["ceiling"], c["notes"]] for d, c in lost],
              [20, 10, 6, 6, 32, 9, 19, 10, 9, 24, 10, 40], money_cols=(8, 9, 11), chains=[c for _, c in lost])
        hist = [(x["dealer"], c) for x in f for c in x["history"]]
        sheet("Друзья — прошлые дни", ["Дилер", "Как записан", "День", "Аукцион", "Линия", "Лот", "Машина", "Пробег", "VIN", "Цена", "2-й участник", "Его ставка", "Дилеров"],
              [[d, c["buyer"], c["date"], c["place"], c["lane"], c["run"], c["car"], c["miles"], c["vin"], c["price"], c["under"], c["underbid"], c["dealers"]]
               for d, c in sorted(hist, key=lambda dc: (dc[0], dc[1]["date"]), reverse=False)],
              [20, 24, 11, 10, 6, 6, 32, 9, 19, 9, 24, 9, 8], money_cols=(10, 12))
        b = rep["below"]
        sheet("Не дороже потолка", ["Площадка", "Лот", "Машина", "Пробег", "Ушла за", "Потолок", "Запас", "KBB (≈)", "Средняя покупка", "Купил", "Вердикт", "Замечания", "VIN"],
              [[r["place"], r["lot"], r["car"], r["miles"], r["price"], r["ceiling"], r["margin"], r["kbb"] or r["kbb_est"], r["market"], r["buyer"], r["verdict"],
                r["notes"], r["vin"]] for r in b], [10, 7, 32, 9, 10, 10, 9, 9, 10, 24, 12, 40, 19], money_cols=(5, 6, 7, 8, 9),
              fills=[good if r["clean"] else None for r in b], chains=b)
        c = rep["carfax"]
        sheet("Carfax — сводка", ["Carfax", "Машин", "Цена ÷ KBB", "Против прогноза", "Ошибка прогноза", "Не дороже потолка", "С потолком", "Дилеров на лот"],
              [[g["group"], g["n"], g["kbb_share"], g["bias"], g["error"], g["below"], g["with_ceiling"], g["dealers"]] for g in c["groups"]],
              [22, 8, 10, 12, 12, 12, 10, 9], pct_cols=(3, 4, 5))
        sheet("Carfax 1 влад 0 ДТП дешевле", ["Площадка", "Лот", "Машина", "Пробег", "Ушла за", "Потолок", "KBB", "Цена ÷ KBB", "Купил", "Замечания", "VIN"],
              [[r["place"], r["lot"], r["car"], r["miles"], r["price"], r["ceiling"], r["kbb"], r["price"] / r["kbb"], r["buyer"], r["notes"], r["vin"]] for r in c["chances"]],
              [10, 7, 32, 9, 10, 10, 9, 9, 24, 40, 19], money_cols=(5, 6, 7), pct_cols=(8,), chains=c["chances"])
        sheet("Модели", ["Модель", "Продано", "Медиана", "Год", "Пробег", "Чистые ÷ KBB"] + [f"{h} {_dd(d)}" for d in prev for h in ("Продано", "Медиана")],
              [[m["model"], m["n"], m["median"], m["year"], m["miles"], m["kbb_share"]] +
               [v for d in prev for v in ((m["prev"].get(d) or {}).get("n"), (m["prev"].get(d) or {}).get("median"))] for m in rep["models"]],
              [14, 8, 10, 7, 10, 10] + [8, 10] * len(prev), money_cols=(3,) + tuple(8 + 2 * i for i in range(len(prev))), pct_cols=(6,))
        sheet("Major-дефекты", ["Площадка", "Лот", "Машина", "Пробег", "Ушла за", "KBB (≈)", "Купил", "Замечания", "VIN"],
              [[r["place"], r["lot"], r["car"], r["miles"], r["price"], r["kbb"] or r["kbb_est"], r["buyer"], r["notes"], r["vin"]] for r in rep["major"]["list"]],
              [10, 7, 32, 9, 10, 10, 24, 50, 19], money_cols=(5, 6), chains=rep["major"]["list"])
        sheet("Без титула", ["Площадка", "Лот", "Машина", "Пробег", "Ушла за", "KBB", "Купил", "Замечания", "VIN"],
              [[r["place"], r["lot"], r["car"], r["miles"], r["price"], r["kbb"], r["buyer"], r["notes"], r["vin"]] for r in rep["no_title"]["list"]],
              [10, 7, 32, 9, 10, 9, 24, 50, 19], money_cols=(5, 6))
        r = rep["returned"]
        sheet("Вернулись на торги", ["Площадка", "Лот", "Машина", "Купил раньше", "Когда", "За сколько", "Итог сегодня", "Цена сегодня", "Купил сегодня", "Изменение", "Замечания", "VIN"],
              [[x["place"], x["lot"], x["car"], x["first_buyer"], x["first_date"], x["first_price"], x["result"], x["price"], x["buyer"], x["change"], x["notes"], x["vin"]]
               for x in r], [10, 7, 30, 26, 11, 10, 10, 10, 24, 9, 40, 19], money_cols=(6, 8), pct_cols=(10,), chains=r)
        sheet("Топ покупателей", ["Покупатель", "Машин", "Сумма", "Медиана"], rep["buyers"], [34, 8, 12, 10], money_cols=(3, 4))
        sheet("Набивают цену", ["Дилер", "Ставил (лотов)", "Купил", "Остался вторым"], rep["pushers"], [30, 10, 8, 10])
        a = rep["all"]
        sheet("Все лоты — цепочки ставок", ["Площадка", "Лот", "Машина", "Пробег", "Итог", "Цена", "Купил", "2-й участник", "Дилеров", "Потолок", "KBB", "Вердикт", "Замечания", "VIN"],
              [[x["place"], x["lot"], x["car"], x["miles"], x["result"], x["price"], x["buyer"], x["under"], x["dealers"], x["ceiling"], x["kbb"], x["verdict"],
                x["notes"], x["vin"]] for x in a], [10, 7, 32, 9, 9, 9, 26, 26, 8, 10, 9, 12, 40, 19], money_cols=(6, 10, 11), chains=a)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
