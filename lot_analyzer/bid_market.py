"""«📊 Рынок по ставкам»: машины, на которые вы поставили ставку, — сами на Facebook Marketplace и CarGurus, и разбор:
сколько таких продаётся рядом, почём, сколько висят, где окажется ваша цена — насколько быстро такую продать.

Как работает (06.12):
1. Ставки поставлены (в окне или «MP …» в заметке CarMax) — программа ждёт QUIET_MIN минут без новых ставок (после
   субботнего осмотра ставите пачкой — одно задание на всю пачку), потом отдаёт задание Muse: сначала Facebook,
   потом CarGurus (если CarGurus — через Muse; через Claude в Chrome — задание на странице /agent/cg). Одно задание —
   до 10 машин; остальные — следующим заданием.
2. По машине спрашиваем не чаще раза в REASK_DAYS дней; есть свежие объявления похожих машин (общее задание) — не
   спрашиваем. Ответ не пришёл (ошибка) — машину можно спросить снова сразу.
3. Страница /bids_market — разбор по каждой машине со ставкой (analyze): предложение рядом, цены (медиана, разброс),
   где ваша цена продажи среди конкурентов, дни в продаже, оценка CarGurus для вашей цены, прибыль при вашей ставке —
   по расчёту и если продавать по рынку, ваши сделки и торги по модели, прикидка «сколько дней продавать».
Состояние — data/bid_market.json.
"""

from __future__ import annotations

import html
import json
import statistics
import time
from pathlib import Path
from typing import Callable

from . import cargurus, fb_market
from .paths import DATA_DIR

PATH = DATA_DIR / "bid_market.json"
QUIET_MIN = 15             # минут без новых ставок — пачка закончена, можно спрашивать
REASK_DAYS = 5             # по одной машине — не чаще
PER_TASK = 10              # машин в одном задании (как _task_for)
FRESH_DAYS = 7             # объявления похожих машин моложе — спрашивать не нужно
SOURCES = {"fb": fb_market.FB, "cg": cargurus.CG}


def load() -> dict:
    try:
        data = json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("auto", True)
    data.setdefault("asked", {})          # VIN → {"fb": время, "cg": время}
    data.setdefault("bids", "")           # отпечаток набора ставок
    data.setdefault("changed", 0.0)       # когда набор ставок менялся
    return data


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_name(PATH.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(PATH)


def set_auto(on: bool) -> dict:
    data = load()
    data["auto"] = bool(on)
    _save(data)
    return data


def _num(value) -> float:
    try:
        return float(str(value or "").replace(",", "").replace("$", "") or 0)
    except ValueError:
        return 0.0


def bid_rows(rows: list[dict]) -> list[dict]:
    """Машины с вашей ставкой: торги впереди, не «Отбой», есть VIN и модель."""
    out, seen = [], set()
    for r in rows:
        vin = str(r.get("vin") or "").upper()
        if (_num(r.get("my_proxy_usd")) and len(vin) == 17 and vin not in seen and not r.get("passed") and not r.get("rejected")
                and r.get("year") and r.get("make") and r.get("model")):
            seen.add(vin)
            out.append(r)
    return out


def _market(src: str, costs: dict, now: float, max_age: float | None = None) -> tuple[list, dict, dict]:
    """Объявления источника, настройки и индекс — один раз на весь список машин."""
    source = SOURCES[src]
    cfg = fb_market.config(costs, source)
    if max_age is not None:
        cfg = {**cfg, "max_age_days": max_age}
    listings = fb_market.load(source)["listings"]
    return listings, cfg, fb_market._index(listings, cfg, now)


def _fresh(row: dict, market: tuple[list, dict, dict], now: float) -> bool:
    """Свежие объявления похожих машин уже есть (общее задание) — спрашивать по этой машине не нужно."""
    listings, cfg, index = market
    return len(fb_market.comps(row, listings, cfg, now, index)) >= int(cfg["min_listings"])


def pending(rows: list[dict], src: str, costs: dict, now: float | None = None, data: dict | None = None) -> list[str]:
    """VIN машин со ставкой, по которым пора спросить источник src."""
    now = time.time() if now is None else now
    data = load() if data is None else data
    since = now - REASK_DAYS * 86400
    market = _market(src, costs, now, FRESH_DAYS)
    out = []
    for r in bid_rows(rows):
        vin = r["vin"].upper()
        if float((data["asked"].get(vin) or {}).get(src) or 0) > since or _fresh(r, market, now):
            continue
        out.append(vin)
    return out


def _fingerprint(rows: list[dict]) -> str:
    return ",".join(sorted(f"{r['vin'].upper()}:{_num(r.get('my_proxy_usd')):.0f}" for r in bid_rows(rows)))


def next_task(rows: list[dict], src: str, costs: dict, build: Callable[[list[str]], dict], now: float | None = None) -> tuple[dict, list[str]] | None:
    """Пора ли задание по ставкам для src: авто включено, ставки QUIET_MIN минут не менялись, есть кого спросить.
    build(vins) — задание агенту по этим машинам (fb_market.task / cargurus.task с vins)."""
    now = time.time() if now is None else now
    data = load()
    mark = _fingerprint(rows)
    if mark != data["bids"]:
        data["bids"], data["changed"] = mark, now           # ставки поменялись — ждём, пока закончите
        _save(data)
        return None
    if not data["auto"] or now - float(data["changed"] or 0) < QUIET_MIN * 60:
        return None
    vins = pending(rows, src, costs, now, data)[:PER_TASK]
    if not vins:
        return None
    task = build(vins)
    return (task, vins) if task.get("text") else None


def mark(vins: list[str], src: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    data = load()
    for v in vins:
        data["asked"].setdefault(v.upper(), {})[src] = now
    cutoff = now - 60 * 86400
    data["asked"] = {v: a for v, a in data["asked"].items() if max([float(t or 0) for t in a.values()] or [0]) > cutoff}
    _save(data)


def unmark(vins: list[str], src: str) -> None:
    """Задание не дошло (нужен вход, ответ без таблицы) — эти машины можно спросить снова."""
    data = load()
    for v in vins:
        (data["asked"].get(v.upper()) or {}).pop(src, None)
    _save(data)


# ——— разбор ———

def _pct(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _deal_for(price: float, imv: float) -> str:
    """Какую оценку CarGurus, скорее всего, даст вашей цене (≈ по отношению к IMV)."""
    if not (price and imv):
        return ""
    r = price / imv
    return "Great" if r <= 0.90 else "Good" if r <= 0.96 else "Fair" if r <= 1.05 else "High" if r <= 1.15 else "Overpriced"


def _side(found: list[dict], price: float) -> dict:
    prices = [float(x["price"]) for x in found if x.get("price")]
    if not prices:
        return {"n": 0}
    out = {"n": len(prices), "median": statistics.median(prices), "p25": _pct(prices, 0.25), "p75": _pct(prices, 0.75),
           "min": min(prices), "max": max(prices), "dealers": sum(1 for x in found if x.get("seller") == "dealer"),
           "cheaper": sum(1 for p in prices if p < price) if price else None}
    days = [float(x.get("days")) for x in found if x.get("days")]
    if days:
        out["days"] = statistics.median(days)
    imv = [float(x["imv"]) for x in found if x.get("imv")]
    if imv:
        out["imv"] = statistics.median(imv)
    deals = [str(x.get("deal") or "") for x in found if x.get("deal")]
    if deals:
        out["deals"] = {d: deals.count(d) for d in dict.fromkeys(deals)}
    out["newest"] = max(float(x.get("at") or 0) for x in found)
    return out


def analyze(row: dict, costs: dict, now: float | None = None, deals: dict | None = None, liq: dict | None = None,
            markets: dict | None = None) -> dict:
    """Разбор рынка по машине со ставкой. → {fb, cg, price, profit, profit_market, days_est, level, notes}.
    markets — {src: _market(…)} заранее (страница с многими машинами)."""
    now = time.time() if now is None else now
    markets = markets or {s: _market(s, costs, now) for s in SOURCES}
    price = _num(row.get("sale_estimate_usd"))
    out: dict = {"price": price, "bid": _num(row.get("my_proxy_usd")), "profit": _num(row.get("profit_at_my_bid_usd")) if row.get("profit_at_my_bid_usd") else None}
    for s in SOURCES:
        listings, cfg, index = markets[s]
        out[s] = _side(fb_market.comps(row, listings, cfg, now, index), price)
        out[s]["cfg"] = {"radius": cfg["radius_miles"], "asking": float(cfg["asking_to_sale"])}
    fb, cg = out["fb"], out["cg"]
    notes, score = [], 0
    supply = fb["n"] + cg["n"]
    # цена «по рынку»: частные объявления FB × торг, IMV CarGurus × (объявления дилеров дороже продажи)
    market = [fb["median"] * fb["cfg"]["asking"]] if fb["n"] else []
    if cg.get("imv"):
        market.append(cg["imv"] * cg["cfg"]["asking"])
    elif cg["n"]:
        market.append(cg["median"] * cg["cfg"]["asking"])
    if market:
        out["market"] = statistics.median(market)
        if out["profit"] is not None and price:
            out["profit_market"] = out["profit"] + (min(out["market"], price) - price)
    if not supply:
        out["level"] = "нет данных"
        out["notes"] = ["объявлений похожих машин ещё нет — задание Muse по ставкам придёт само (или «🔄 Проверить сейчас»)"]
        return out
    # 1. предложение рядом
    if supply >= 25:
        score -= 1
        notes.append(f"рядом много таких: {supply} объявлений — конкуренция высокая")
    elif supply <= 6:
        score += 1
        notes.append(f"рядом мало таких: {supply} объявлений — конкурентов немного")
    else:
        notes.append(f"рядом {supply} объявлений похожих машин")
    # 2. где ваша цена среди конкурентов
    side = fb if fb["n"] >= cg["n"] else cg
    if price and side.get("cheaper") is not None:
        share = side["cheaper"] / side["n"]
        out["position"] = share
        if share <= 0.25:
            score += 1
            notes.append(f"ваша цена ${price:,.0f} — среди самых дешёвых ({side['cheaper']} из {side['n']} дешевле)")
        elif share >= 0.75:
            score -= 1
            notes.append(f"ваша цена ${price:,.0f} — среди самых дорогих ({side['cheaper']} из {side['n']} дешевле): продавать дольше или уступать")
        else:
            notes.append(f"ваша цена ${price:,.0f} — в середине рынка ({side['cheaper']} из {side['n']} дешевле)")
    # 3. сколько висят
    days = [d for d in (cg.get("days"), fb.get("days")) if d]
    if days:
        d = min(days)
        score += 1 if d <= 21 else -1 if d >= 45 else 0
        notes.append(f"похожие висят ~{d:.0f} дн." + (" — уходят быстро" if d <= 21 else " — уходят медленно" if d >= 45 else ""))
    # 4. CarGurus: как оценит вашу цену; сколько у конкурентов «Great / Good»
    if cg.get("imv") and price:
        out["cg_deal"] = _deal_for(price, cg["imv"])
        notes.append(f"CarGurus для вашей цены ≈ «{out['cg_deal']} deal» (IMV ${cg['imv']:,.0f})")
        good = sum(n for k, n in (cg.get("deals") or {}).items() if k in ("great", "good"))
        if cg["n"] and good / cg["n"] >= 0.5:
            score -= 1
            notes.append(f"у конкурентов много выгодных предложений: «Great / Good» {good} из {cg['n']}")
    # 5. рынок ниже расчёта
    if out.get("market") and price and out["market"] < price * 0.93:
        score -= 1
        notes.append(f"рынок ниже расчёта: ≈ ${out['market']:,.0f} против ${price:,.0f}")
    # 6. ваши сделки и торги по модели
    if deals:
        notes.append(deals["note"])
        if deals.get("days") is not None:
            score += 1 if deals["days"] <= 14 else -1 if deals["days"] >= 40 else 0
    if liq and liq.get("liq"):
        notes.append(f"ликвидность на торгах: {liq['liq']}")
    # прикидка: сколько дней продавать
    base = min(days) if days else 30.0
    pos = out.get("position")
    k = 0.6 if pos is not None and pos <= 0.25 else 1.0 if pos is None or pos <= 0.5 else 1.3 if pos <= 0.75 else 1.8
    k *= 1.2 if supply >= 25 else 0.9 if supply <= 6 else 1.0
    out["days_est"] = round(max(5.0, base * k))
    out["level"] = "быстро продать" if score >= 2 else "тяжело продать" if score <= -2 else "средне"
    out["notes"] = notes
    return out


def deals_by_model(deals: list) -> dict[str, dict]:
    """Ваши сделки по модели (журнал data/deals.csv): сколько, медиана дней в продаже, медиана продажи."""
    groups: dict[str, list] = {}
    for d in deals or []:
        words = str(getattr(d, "vehicle", "") or "").lower().split()
        if len(words) >= 3 and words[0].isdigit():
            groups.setdefault(f"{words[1]}|{fb_market._model(words[2])}", []).append(d)
    out = {}
    for key, items in groups.items():
        days = [d.days_listed for d in items if getattr(d, "days_listed", 0)]
        sales = [d.sale for d in items if getattr(d, "sale", 0)]
        med_days = statistics.median(days) if days else None
        out[key] = {"n": len(items), "days": med_days,
                    "note": f"ваши сделки по модели: {len(items)}" + (f", в продаже ~{med_days:.0f} дн." if med_days is not None else "")
                            + (f", продажа ~${statistics.median(sales):,.0f}" if sales else "")}
    return out


def model_key(row: dict) -> str:
    return f"{str(row.get('make', '')).lower().split()[0] if row.get('make') else ''}|{fb_market._model(row.get('model', ''))}"


def page(rows: list[dict], costs: dict, state: dict, agents: dict, deals: list | None = None, now: float | None = None) -> str:
    """Страница /bids_market."""
    now = time.time() if now is None else now
    by_model = deals_by_model(deals or [])
    cars = sorted(bid_rows(rows), key=lambda r: (str(r.get("sale_date", "")), str(r.get("location", "")), str(r.get("lot_number", ""))))
    e = html.escape

    def money(x) -> str:
        return f"${x:,.0f}" if x else "—"

    def side_cell(s: dict, name: str) -> str:
        if not s.get("n"):
            return f"<td class='muted'>{name}: нет данных</td>"
        bits = [f"<b>{s['n']}</b> объявл. в {s['cfg']['radius']} милях", f"медиана {money(s['median'])}",
                f"разброс {money(s['p25'])}–{money(s['p75'])}"]
        if s.get("days"):
            bits.append(f"висят ~{s['days']:.0f} дн.")
        if s.get("imv"):
            bits.append(f"IMV {money(s['imv'])}")
        if s.get("dealers"):
            bits.append(f"дилеров {s['dealers']} из {s['n']}")
        if s.get("newest"):
            bits.append(f"данные {time.strftime('%d.%m', time.localtime(s['newest']))}")
        return "<td>" + " · ".join(bits) + "</td>"
    body = []
    asked = state.get("asked") or {}
    markets = {s: _market(s, costs, now) for s in SOURCES}
    for r in cars:
        a = analyze(r, costs, now, by_model.get(model_key(r)), {"liq": r.get("liq")}, markets)
        vin = r["vin"].upper()
        st = asked.get(vin) or {}
        ask = " · ".join(f"{n} спрошен {time.strftime('%d.%m %H:%M', time.localtime(float(st[s])))}" for s, n in (("fb", "FB"), ("cg", "CG")) if st.get(s))
        lvl = {"быстро продать": "ok", "тяжело продать": "bad"}.get(a["level"], "mid")
        prof = (f"{money(a['profit'])}" if a.get("profit") is not None else "—") + (
            f"<div class='muted'>по рынку: {'+' if a['profit_market'] >= 0 else '−'}${abs(a['profit_market']):,.0f}</div>" if a.get("profit_market") is not None else "")
        body.append(
            f"<tr><td><b>{e(str(r.get('lot_number', '')))}</b><div class='muted'>{e(str(r.get('location', '')))}</div><div class='muted'>{e(str(r.get('sale_date', '')))}</div></td>"
            f"<td><a href='{e(str(r.get('lot_url') or '#'))}' target='_blank' rel='noopener'>{e(' '.join(str(r.get(k, '')) for k in ('year', 'make', 'model', 'trim')))}</a>"
            f"<div class='muted'>{e(vin)} · {int(_num(r.get('odometer_miles'))):,} mi</div>"
            + (f"<div class='titlebad'>⛔ {'TITLE ABSENT — нет титула' if r.get('title_trouble') == 'нет титула' else 'БРЕНДИРОВАННЫЙ ТИТУЛ'}</div>"
               if r.get("title_trouble") else "") + "</td>"
            f"<td>{money(a['bid'])}<div class='muted'>продажа по расчёту {money(a['price'])}</div></td><td>{prof}</td>"
            f"{side_cell(a['fb'], 'Facebook')}{side_cell(a['cg'], 'CarGurus')}"
            f"<td><span class='pill {lvl}'>{e(a['level'])}</span>" + (f"<div>≈ {a['days_est']} дн. продавать</div>" if a.get("days_est") else "")
            + "<ul>" + "".join(f"<li>{e(n)}</li>" for n in a["notes"]) + "</ul>" + (f"<div class='muted'>{e(ask)}</div>" if ask else "") + "</td></tr>")
    job = {s: (agents.get(s) or {}) for s in ("fb", "cg")}
    status = []
    for s, name in (("fb", "Facebook (Muse)"), ("cg", "CarGurus")):
        j, last = job[s].get("job"), job[s].get("last")
        if j:
            status.append(f"{name}: задание идёт ({e(str(j.get('kind')))}, машин {j.get('cars') or j.get('groups')})")
        elif last:
            status.append(f"{name}: {'✅' if last.get('state') == 'done' else '⚠'} {e(str(last.get('note') or ''))}")
    via = (agents.get("cg") or {}).get("via", "muse")
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Рынок по ставкам</title><style>
:root{{--bg:#f6f6f3;--fg:#1c1c1a;--muted:#62625c;--card:#fff;--line:#e2e2dc;--ok:#1f6f43;--okbg:#e3f1e8;--bad:#9b2c2c;--badbg:#f8e3e3;--mid:#8a6d00;--midbg:#fbf1d0}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151514;--fg:#ececea;--muted:#a2a29c;--card:#1f1f1d;--line:#34342f;--ok:#5cc28a;--okbg:#17301f;--bad:#f08b8b;--badbg:#3a1d1d;--mid:#e0c060;--midbg:#352c10}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}}main{{max-width:1500px;margin:0 auto;padding:16px}}
.muted{{color:var(--muted);font-size:12px}}table{{border-collapse:collapse;width:100%;background:var(--card)}}td,th{{border-bottom:1px solid var(--line);padding:8px;vertical-align:top;text-align:left}}
th{{font-size:12px;color:var(--muted)}}ul{{margin:4px 0 0 16px;padding:0}}.pill{{display:inline-block;padding:2px 8px;border-radius:10px;font-weight:600}}
.ok{{background:var(--okbg);color:var(--ok)}}.bad{{background:var(--badbg);color:var(--bad)}}.mid{{background:var(--midbg);color:var(--mid)}}
button{{font:inherit;padding:6px 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}}a{{color:inherit}}
.wrap{{overflow-x:auto}}.titlebad{{display:inline-block;margin-top:4px;padding:4px 9px;border-radius:6px;background:#c0392b;color:#fff;font-weight:800;box-shadow:0 0 0 3px #ffd400}}</style></head><body><main>
<h1>📊 Рынок по ставкам</h1>
<p class="muted">Машины, на которые стоит ваша ставка: сколько таких продаётся рядом (Facebook Marketplace {SOURCES['fb'].defaults['radius_miles']} миль, CarGurus {SOURCES['cg'].defaults['radius_miles']} миль, год ±1, похожий пробег), почём и сколько висят,
где окажется ваша цена продажи, прибыль при ставке — по расчёту и если продавать по рынку. Задания Muse по ставкам — сами: через {QUIET_MIN} минут после последней ставки,
по машине не чаще раза в {REASK_DAYS} дн. CarGurus — {'через Muse' if via != 'claude' else 'через Claude в Chrome (ярлык /cargurus)'}.</p>
<p><label><input type="checkbox" {'checked' if state.get('auto', True) else ''} onchange="post({{auto:this.checked}})"> проверять рынок по ставкам сами</label>
<button onclick="post({{now:true}})" title="Сразу отдать задание Muse по всем машинам со ставкой (без ожидания и правила «раз в {REASK_DAYS} дн.»)">🔄 Проверить сейчас</button>
<span id="st" class="muted">{' · '.join(status)}</span></p>
<div class="wrap"><table><thead><tr><th>Лот</th><th>Машина</th><th>Ставка</th><th>Прибыль при ставке</th><th>Facebook</th><th>CarGurus</th><th>Вывод</th></tr></thead>
<tbody>{''.join(body) or '<tr><td colspan="7" class="muted">Ставок на машины с торгами впереди нет.</td></tr>'}</tbody></table></div>
<p class="muted">«Сколько дней продавать» — прикидка: сколько висят похожие × где ваша цена (дешевле рынка — быстрее) × сколько конкурентов. «По рынку» — частные объявления
Facebook × {SOURCES['fb'].defaults['asking_to_sale']} (торг) и IMV CarGurus × {SOURCES['cg'].defaults['asking_to_sale']}. Оценка CarGurus для вашей цены — ≈ по отношению к IMV.</p>
<script>async function post(b){{const r=await fetch('/api/bid_market',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(b)}});
const d=await r.json();document.getElementById('st').textContent=d.note||'';if(b.now)setTimeout(()=>location.reload(),1500)}}
setTimeout(()=>location.reload(),120000)</script></main></body></html>"""
