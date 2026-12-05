"""«🧾 Мои покупки»: машины, которые мы купили, — и Carfax каждой в PDF, чтобы отправлять клиентам.

Откуда машины:
  * сами — из итогов торгов: покупатель AUTOANTS (файлы записи торгов) или «купили вы» (выгрузка итогов CarMax);
  * руками — на странице /purchases (VIN, цена, заметка) или кнопкой «🧾 Купили» у машины в окне —
    машины с других аукционов и частные. Убранная руками машина из итогов обратно не добавляется.
Carfax: по каждой покупке программа сама заказывает отчёт на Carfax Online — той же очередью «Carfax сам», первой,
даже когда торги уже прошли и KBB нет. Расширение сохраняет страницу отчёта целиком, программа печатает из неё PDF:
data/carfax/<VIN>.pdf и «Загрузки/Lot Analyzer/Carfax/Carfax <машина> <VIN>.pdf» — его и отправляете клиенту.
Один раз войдите на Carfax Online в Chrome на Mac — дальше отчёты по всем покупкам придут сами; все PDF разом —
«⬇ Все PDF (zip)» на странице. Состояние — data/purchases.json.
"""

from __future__ import annotations

import html
import io
import json
import re
import time
import zipfile
from pathlib import Path

from . import carfax
from .paths import DATA_DIR

PATH = DATA_DIR / "purchases.json"
ME = ("AUTOANTS",)                      # как мы называемся на торгах
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def load() -> dict:
    try:
        data = json.loads(PATH.read_text(encoding="utf-8")) if PATH.exists() else {}
    except (OSError, ValueError):
        data = {}
    data.setdefault("cars", {})
    data.setdefault("removed", [])
    return data


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_name(PATH.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(PATH)


def won(rec: dict) -> bool:
    """Запись итогов торгов — наша покупка."""
    buyer = str(rec.get("buyer") or "").upper()
    return any(buyer.startswith(m) for m in ME) or "купили вы" in str(rec.get("remarks") or "").lower()


def _car(rec: dict) -> str:
    return re.sub(r"\s+", " ", " ".join(str(rec.get(k) or "") for k in ("year", "make", "model"))).replace("(no trim)", "").strip()


def _num(x) -> float | None:
    try:
        return float(str(x).replace(",", "").replace("$", "")) if str(x or "").strip() else None
    except ValueError:
        return None


def sync(history: dict[str, dict]) -> int:
    """Наши покупки из итогов торгов — в список (новые). Возвращает, сколько добавлено."""
    data = load()
    removed = set(data["removed"])
    added = 0
    for rec in history.values():
        vin = str(rec.get("vin") or "").upper()
        if not VIN_RE.fullmatch(vin) or vin in removed or not won(rec):
            continue
        old = data["cars"].get(vin)
        if old and old.get("date", "") >= str(rec.get("date") or ""):
            continue
        data["cars"][vin] = {**(old or {}), "vin": vin, "car": _car(rec) or (old or {}).get("car", ""), "date": str(rec.get("date") or ""),
                             "auction": str(rec.get("auction") or ""), "lot": str(rec.get("lot") or ""), "price": _num(rec.get("price")),
                             "miles": _num(rec.get("miles")), "source": "торги", "added": (old or {}).get("added") or time.strftime("%Y-%m-%d")}
        added += old is None
    if added or data["cars"]:
        _save(data)
    return added


def add(vin: str, info: dict) -> bool:
    """Руками (страница / кнопка у машины): VIN и что известно о машине."""
    vin = str(vin or "").strip().upper()
    if not VIN_RE.fullmatch(vin):
        return False
    data = load()
    old = data["cars"].get(vin, {})
    card = {**old, "vin": vin, "source": old.get("source") or "вручную", "added": old.get("added") or time.strftime("%Y-%m-%d")}
    for k in ("car", "date", "auction", "lot", "note"):
        if str(info.get(k) or "").strip():
            card[k] = str(info[k]).strip()[:200]
    for k in ("price", "miles"):
        if _num(info.get(k)) is not None:
            card[k] = _num(info.get(k))
    card.setdefault("date", time.strftime("%Y-%m-%d"))
    data["cars"][vin] = card
    data["removed"] = [v for v in data["removed"] if v != vin]
    _save(data)
    return True


def remove(vin: str) -> bool:
    vin = str(vin or "").strip().upper()
    data = load()
    if vin not in data["cars"]:
        return False
    data["cars"].pop(vin)
    if vin not in data["removed"]:
        data["removed"].append(vin)
    _save(data)
    return True


def set_note(vin: str, text: str) -> bool:
    data = load()
    card = data["cars"].get(str(vin or "").upper())
    if not card:
        return False
    card["note"] = str(text or "").strip()[:300]
    _save(data)
    return True


def pdf_path(vin: str) -> Path | None:
    p = carfax.PDF_DIR / f"{vin}.pdf"
    return p if p.is_file() else None


def state(vin: str, reports: dict | None = None) -> str:
    """Carfax покупки: pdf — готов; copy — страница отчёта есть, PDF печатается; old — старый отчёт без страницы
    (PDF не из чего — заказать заново); none — отчёта нет."""
    if pdf_path(vin):
        return "pdf"
    if carfax.has_copy(vin):
        return "copy"
    reports = carfax.load() if reports is None else reports
    return "old" if vin in reports else "none"


def need_fetch() -> list[str]:
    """Покупки, по которым Carfax нужно открыть на Carfax Online (нет страницы отчёта для PDF) — новые сверху."""
    reports = carfax.load()
    cars = sorted(load()["cars"].values(), key=lambda c: c.get("date", ""), reverse=True)
    return [c["vin"] for c in cars if state(c["vin"], reports) in ("none", "old")]


def need_pdf() -> list[str]:
    return [v for v in load()["cars"] if state(v) == "copy"]


def file_name(card: dict) -> str:
    name = re.sub(r"\s+", " ", re.sub(r"[^\w .-]+", "", f"Carfax {card.get('car', '')} {card['vin']}")).strip()
    return f"{name or 'Carfax ' + card['vin']}.pdf"


def zip_bytes() -> tuple[bytes, int]:
    """Все готовые PDF покупок одним архивом (имена — «Carfax <машина> <VIN>.pdf»)."""
    buf, n = io.BytesIO(), 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for card in load()["cars"].values():
            p = pdf_path(card["vin"])
            if p:
                z.write(p, file_name(card))
                n += 1
    return buf.getvalue(), n


def _fmt(x, sign: str = "") -> str:
    return "" if x is None else f"{sign}{x:,.0f}"


def page(login_note: str = "", queue_note: str = "", chrome: bool = True) -> str:
    """Страница «🧾 Мои покупки»."""
    e = html.escape
    data = load()
    reports = carfax.load()
    cars = sorted(data["cars"].values(), key=lambda c: (c.get("date", ""), c.get("added", "")), reverse=True)
    st = {c["vin"]: state(c["vin"], reports) for c in cars}
    ready = sum(1 for v in st.values() if v == "pdf")
    total = sum(c.get("price") or 0 for c in cars)

    def cf(c: dict) -> str:
        v, s = c["vin"], st[c["vin"]]
        links = []
        if s == "pdf":
            links.append(f"<a class='btn' href='/carfax/{v}.pdf' download='{e(file_name(c))}'>⬇ PDF</a> <a href='/carfax/{v}.pdf' target='_blank'>открыть</a>")
        elif s == "copy":
            links.append("⏳ печатается PDF…" if chrome else "<span class='bad'>нет Google Chrome на Mac — PDF не из чего печатать</span>")
        elif s == "old":
            links.append("⏳ в очереди: старый отчёт без страницы — откроется заново для PDF")
        else:
            links.append("⏳ в очереди Carfax")
        if carfax.has_copy(v):
            links.append(f"<a href='/carfax/{v}/copy' target='_blank'>копия с сайта</a>")
        if v in reports:
            links.append(f"<a href='/carfax/{v}' target='_blank'>разбор</a>")
        return " · ".join(links)

    rows = "".join(
        f"<tr><td>{e(c.get('date', ''))}</td><td><b>{e(c.get('car', '') or '—')}</b><div class='muted'>{e(c['vin'])}</div></td>"
        f"<td class='n'>{_fmt(c.get('miles'))}</td><td class='n'>{_fmt(c.get('price'), '$')}</td>"
        f"<td>{e(' '.join(x for x in (c.get('auction', ''), c.get('lot', '')) if x))}<div class='muted'>{e(c.get('source', ''))}</div></td>"
        f"<td>{cf(c)}</td><td><input class='note' data-vin='{e(c['vin'])}' value='{e(c.get('note', ''))}' placeholder='заметка'></td>"
        f"<td><button type='button' class='x' data-vin='{e(c['vin'])}' title='Убрать из моих покупок (Carfax и PDF остаются)'>✕</button></td></tr>"
        for c in cars) or "<tr><td colspan='8' class='muted'>Пока пусто: машины, купленные на торгах, появятся сами (из файлов итогов), остальные — добавьте по VIN.</td></tr>"
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Мои покупки — Lot Analyzer</title><style>
:root{{--bg:#f6f6f3;--fg:#1c1c1a;--muted:#62625c;--card:#fff;--line:#e2e2dc;--acc:#2f5597;--bad:#9b2c2c;--ok:#1f6f43}}
@media (prefers-color-scheme:dark){{:root{{--bg:#151514;--fg:#ececea;--muted:#a2a29c;--card:#1f1f1d;--line:#34342f;--acc:#7da2e8;--bad:#f08b8b;--ok:#5cc28a}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}}main{{max-width:1300px;margin:0 auto;padding:16px 10px 40px}}
h1{{font-size:22px;margin:0 0 6px}}.muted{{color:var(--muted);font-size:13px}}.bad{{color:var(--bad)}}.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;margin:12px 0}}
table{{width:100%;border-collapse:collapse}}th,td{{text-align:left;padding:7px 6px;border-bottom:1px solid var(--line);vertical-align:top}}th{{font-size:12px;color:var(--muted)}}td.n{{text-align:right;white-space:nowrap}}
a{{color:var(--acc)}}a.btn,button{{display:inline-block;padding:5px 12px;border-radius:8px;border:1px solid var(--acc);background:var(--acc);color:#fff;font:inherit;text-decoration:none;cursor:pointer}}
button.x{{background:transparent;color:var(--muted);border-color:var(--line);padding:2px 8px}}input{{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg)}}
input.note{{width:100%;min-width:120px}}form{{display:flex;flex-wrap:wrap;gap:8px;align-items:center}}.warn{{color:var(--bad);font-weight:600}}
</style></head><body><main>
<h1>🧾 Мои покупки</h1>
<div class="muted">Машины, которые мы купили: с торгов — сами (из файлов итогов, покупатель AUTOANTS), остальные — по VIN ниже.
Carfax каждой программа берёт сама с Carfax Online (первыми в очереди) и печатает в PDF — его отправляете клиенту.
PDF лежат в «Загрузки/Lot Analyzer/Carfax» (и в программе); войдите на Carfax Online в Chrome на Mac один раз — остальное придёт само.</div>
{f"<div class='card warn'>⚠ {e(login_note)}</div>" if login_note else ""}
<div class="card"><b>{len(cars)}</b> машин{f" на <b>${total:,.0f}</b>" if total else ""} · Carfax PDF готов у <b>{ready}</b>{f" · {e(queue_note)}" if queue_note else ""}
 &nbsp; <a class="btn" href="/purchases/carfax.zip">⬇ Все PDF (zip)</a></div>
<div class="card"><form id="addf"><b>Добавить машину:</b> <input name="vin" placeholder="VIN (17 знаков)" size="20" required>
<input name="price" placeholder="цена, $" size="8" inputmode="numeric"><input name="date" type="date"><input name="note" placeholder="заметка (откуда, для кого)" size="28">
<button>Добавить</button> <span id="addst" class="muted"></span></form></div>
<div class="card"><table><thead><tr><th>Дата</th><th>Машина</th><th>Пробег</th><th>Цена</th><th>Где</th><th>Carfax</th><th>Заметка</th><th></th></tr></thead>
<tbody>{rows}</tbody></table></div>
<script>
async function post(b){{const r=await fetch('/api/purchases',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(b)}});return r.json()}}
document.getElementById('addf').addEventListener('submit',async ev=>{{ev.preventDefault();const f=new FormData(ev.target),st=document.getElementById('addst');st.textContent='⏳ …';
 const a=await post({{add:f.get('vin'),price:f.get('price'),date:f.get('date'),note:f.get('note')}});if(a.ok)location.reload();else st.textContent=a.error||'не вышло'}});
document.querySelectorAll('button.x').forEach(b=>b.onclick=async()=>{{if(!confirm('Убрать машину из моих покупок? Carfax и PDF останутся.'))return;await post({{remove:b.dataset.vin}});location.reload()}});
document.querySelectorAll('input.note').forEach(i=>i.onchange=()=>post({{note:i.dataset.vin,text:i.value}}));
setTimeout(()=>{{if(!document.activeElement||document.activeElement.tagName!=='INPUT')location.reload()}},60000);   // Carfax и PDF приходят сами — обновить
</script></main></body></html>"""
