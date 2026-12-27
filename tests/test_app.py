"""«Одно окно»: подхват файлов закладки, отбор по машине, ссылки поиска, HTTP."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from lot_analyzer import app
from lot_analyzer.bid import load_costs
from lot_analyzer import inspection as _inspection
from lot_analyzer import carfax
from unittest import mock

# Общие тесты списка на осмотр — на машинах любых площадок; правило «только куда ездите» — в VisitPlacesTest.
_REAL_VISIT_PLACES = _inspection.VISIT_PLACES
_inspection.VISIT_PLACES = ()

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
COSTS = ROOT / "config" / "costs.json"


class TestOneWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp())
        # как будто закладка сохранила страницы в «Загрузки»
        shutil.copy(FIXTURES / "adesa_search_list.html", cls.tmp / "ADESA_ADESA_2026-09-29_1421.html")
        shutil.copy(FIXTURES / "carmax_watchlist.html", cls.tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        shutil.copy(FIXTURES / "manheim_search_list.html", cls.tmp / "Manheim_Search_Results_2026-09-29_1425.html")
        shutil.copy(FIXTURES / "adesa_search_list.html", cls.tmp / "notes.html")                     # не от закладки
        old = cls.tmp / "ACV_old_2026-09-01_0900.html"
        shutil.copy(FIXTURES / "acv_search_list.html", old)
        os.utime(old, (time.time() - 10 * 86400, time.time() - 10 * 86400))                          # старый файл (старше 7 дней)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp)

    def test_find_pages_only_bookmarklet_files_within_hours(self) -> None:
        names = {p.name for p in app.find_pages([self.tmp], hours=24)}
        self.assertEqual(names, {"ADESA_ADESA_2026-09-29_1421.html", "CarMax_Member_Dashboard_2026-09-29_1430.html", "Manheim_Search_Results_2026-09-29_1425.html"})
        self.assertIn("ACV_old_2026-09-01_0900.html", {p.name for p in app.find_pages([self.tmp], hours=24 * 11)})

    def test_page_from_yesterday_stays_until_its_sale(self) -> None:
        """Страница CarMax, сохранённая 2 дня назад, — в окне, хоть «Файлы за, часов» = 24: торги её машин впереди."""
        tmp = Path(tempfile.mkdtemp())
        page = tmp / "CarMax_Member_Dashboard_2026-10-16_0900.html"
        shutil.copy(FIXTURES / "carmax_watchlist.html", page)
        os.utime(page, (time.time() - 2 * 86400, time.time() - 2 * 86400))
        kbb = tmp / "KBB_2015_honda_civic_19XFB2F58FE000000.html"
        shutil.copy(FIXTURES / "carmax_watchlist.html", kbb)
        os.utime(kbb, (time.time() - 2 * 86400, time.time() - 2 * 86400))
        self.assertEqual([p.name for p in app.find_pages([tmp], hours=24)], [page.name])     # страница KBB — по «часам»
        undated = {"sale_date": "", "_saved": str(time.time() - 2 * 86400)}
        app.mark_passed([undated])
        self.assertIn("без даты торгов", undated["passed"])
        shutil.rmtree(tmp)

    def test_one_car_across_auctions(self) -> None:
        rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), load_costs(COSTS), "honda civic", 2013, 2016, archive=True)
        self.assertEqual({r["auction"] for r in rows}, {"ADESA", "CarMax"})
        self.assertTrue(all(r["make"] == "Honda" and r["model"] == "Civic" and 2013 <= int(r["year"]) <= 2016 for r in rows))
        self.assertTrue(all(r.get("calc_verdict") for r in rows))
        ranks = [app.RANK.get(r["calc_verdict"].split(" ")[0].rstrip(":"), 5) for r in rows]
        self.assertEqual(ranks, sorted(ranks))                                                       # сначала «МОЖНО»

    def test_kbb_from_window_fills_only_missing(self) -> None:
        from lot_analyzer import analytics
        analytics.KBB_LOG_PATH.unlink(missing_ok=True)       # своя база KBB пустая: иначе KBB этих машин — из неё
        rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), load_costs(COSTS), "toyota corolla", kbb=9000, archive=True)
        self.assertTrue(rows)
        self.assertTrue(all(r["kbb_private_party_usd"] == "9000" for r in rows))
        # Средняя цена покупки, прибыль по ней и потолок — у всех машин, и у «ПРОПУСТИТЬ» тоже.
        self.assertTrue(all(r["market_estimate_usd"] and r["calc_profit_market_usd"] for r in rows))
        self.assertTrue(all(r["calc_max_bid_usd"] for r in rows if not r["calc_verdict"].startswith("НЕВЫГОДНО")))
        # «ПРОПУСТИТЬ» — не в «реально купить» и без ставки на 15%
        self.assertFalse(any(app.buyable(r) or r.get("calc_bid_goal_usd") for r in rows if r["calc_verdict"].startswith("ПРОПУСТИТЬ")))

    def test_kbb_entered_in_window_by_vin(self) -> None:
        costs = load_costs(COSTS)
        with tempfile.TemporaryDirectory() as tmp:
            old = app.KBB_PATH
            app.KBB_PATH = Path(tmp) / "kbb.json"
            try:
                rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), costs, "")
                target = next(r for r in rows if r.get("vin") and not r.get("kbb_private_party_usd") and r["calc_max_bid_usd"])
                self.assertTrue(target["calc_verdict"].startswith("НУЖЕН KBB"))          # без настоящего KBB — только предварительно
                app.save_kbb(target["vin"], 14250, target["odometer_miles"])
                again = next(r for r in app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), costs, "") if r["vin"] == target["vin"])
                self.assertEqual(again["kbb_private_party_usd"], "14250")
                self.assertFalse(again["calc_verdict"].startswith("НУЖЕН KBB"))
                app.save_kbb(target["vin"], None)
                self.assertEqual(app.load_kbb(), {})
            finally:
                app.KBB_PATH = old


    def test_saved_copy_of_own_window_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp) / "auction_page_2026-09-29_2041.html"
            own.write_text("<!DOCTYPE html>\n<!-- saved-by: lot_analyzer bookmarklet; saved-at: x; url: http://127.0.0.1:8765/ -->\n<html></html>")
            shutil.copy(FIXTURES / "adesa_search_list.html", Path(tmp) / "ADESA_ADESA_2026-09-29_1421.html")
            self.assertEqual([p.name for p in app.find_pages([Path(tmp)], 24)], ["ADESA_ADESA_2026-09-29_1421.html"])

    def test_only_no_photos_filter(self) -> None:
        rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), load_costs(COSTS), "", only_no_photos=True)
        self.assertTrue(all(r["no_photos"] == "да" for r in rows))

    def test_mileage_filter(self) -> None:
        rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), load_costs(COSTS), "civic", max_miles=110000)
        self.assertTrue(rows and all(int(r["odometer_miles"]) <= 110000 for r in rows))

    def test_search_links_template_and_saved(self) -> None:
        links = {l["auction"]: l for l in app.search_links("honda civic", 2013, 2015)}
        self.assertIn("make-model-trim=Honda%3ACivic&year=2013-2015", links["ADESA"]["url"])
        self.assertNotIn("&year=-", app.search_links("honda civic", None, None)[-1]["url"])
        with tempfile.TemporaryDirectory() as tmp:
            old = app.LINKS_PATH
            app.LINKS_PATH = Path(tmp) / "links.json"
            try:
                app.save_link("Honda Civic", "ACV", "https://app.acvauctions.com/marketplace?s=%5B1%5D")
                acv = {l["auction"]: l for l in app.search_links("honda civic", None, None)}["ACV"]
                self.assertEqual((acv["url"], acv["kind"]), ("https://app.acvauctions.com/marketplace?s=%5B1%5D", "ваш сохранённый поиск"))
            finally:
                app.LINKS_PATH = old

    def test_inspection_page(self) -> None:
        from lot_analyzer.inspection import inspection_rows, render_html
        import re

        rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), load_costs(COSTS), "")
        picked = inspection_rows(rows)
        self.assertTrue(picked)
        # просчитанные (настоящий KBB / ставка) — всегда; остальные — с пометкой осмотра и не «ПРОПУСТИТЬ» / «НЕВЫГОДНО»
        self.assertTrue(all((r.get("kbb_private_party_usd") and not r.get("kbb_from_window_field")) or r.get("my_proxy_usd")
                            or (r["inspect"] and not r["calc_verdict"].startswith(("ПРОПУСТИТЬ", "НЕВЫГОДНО"))) for r in picked))
        page = render_html(rows)
        self.assertNotIn("Моя оценка", page)                         # графу убрали
        heads = re.findall(r"<th(?:\s[^>]*)?>(.*?)</th>", page.split("</thead>")[0])
        self.assertEqual(heads, ["Лот", "Машина", "Замечания и история", "KBB", "Средняя покупка на аукционе",
                                 "Заметки", "Моя ставка", "Результат торгов", ""])
        self.assertNotIn("Почему в списке", page)
        self.assertIn("A/70", page)                                  # Civic с «Major transmission defect»
        self.assertIn("Убрать из списка", page)                      # перед печатью позиции можно убрать
        self.assertIn("Вернуть всё", page)

    def test_inspection_one_group_per_place_and_day(self) -> None:
        """PDF-список даёт «Oct 19» или без даты, сайт — «Oct 19, 9:00am PT»: Oceanside всё равно одним списком."""
        import re
        from lot_analyzer.inspection import render_html

        base = {"auction": "CarMax", "inspect": "объявлен Major Engine Defect", "calc_verdict": "МОЖНО"}
        rows = [dict(base, vin="V1", lot_number="A/1", location="Oceanside, CA", sale_date="Oct 19, 9:00am PT"),
                dict(base, vin="V2", lot_number="A/2", location="Oceanside, CA", sale_date="Oct 19"),
                dict(base, vin="V3", lot_number="A/3", location="Oceanside, CA", sale_date=""),
                dict(base, vin="V4", lot_number="B/1", location="Murrieta, CA", sale_date="Oct 19, 9:00am PT")]
        heads = re.findall(r"<h2[^>]*>(.*?)</h2>", render_html(rows))
        self.assertEqual([h.split(" — ")[0] for h in heads], ["Oceanside", "Murrieta"])   # одна группа на площадку; сначала Oceanside
        self.assertTrue(all("19 октября · 9:00am PT" in h for h in heads), heads)

    def test_phone_from_print_list(self) -> None:
        """«📱 На телефон» в самом списке на осмотр: только оставленные машины и текст графы «Заметки»."""
        import base64
        from unittest import mock
        from lot_analyzer import inbox, voice
        rows = app.search_rows(app.find_pages([self.tmp], 24), app.PageCache(), load_costs(COSTS), "")
        from lot_analyzer.inspection import inspection_rows
        vins = [r["vin"] for r in inspection_rows([r for r in rows if not r.get("passed")]) if r.get("vin")]
        self.assertTrue(vins)
        sent = {}

        def fake(method, url, token, body=None):
            if method == "PUT":
                sent.update(json.loads(base64.b64decode(body["content"]).decode("utf-8")))
            return (201, {}) if method == "PUT" else (404, {})
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(voice, "_repo", return_value=("me/inbox", "t")), mock.patch.object(inbox, "_request", side_effect=fake):
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/voice_push", method="POST",
                                             data=json.dumps({"params": "hours=24", "keep": vins[:1], "notes": {vins[0]: "смотреть подвеску"}}).encode(),
                                             headers={"Content-Type": "application/json"})
                answer = json.loads(urllib.request.urlopen(req).read())
        finally:
            server.shutdown()
        self.assertEqual(answer, {"ok": True, "cars": 1})
        self.assertEqual([c["vin"] for c in sent["cars"]], vins[:1])
        self.assertIn("Список: смотреть подвеску", sent["cars"][0]["own"])

    def test_http_api(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            page = urllib.request.urlopen(base + "/").read().decode("utf-8")
            self.assertIn("Одно окно", page)
            data = json.loads(urllib.request.urlopen(base + "/api/rows?q=honda+civic&y1=2013&y2=2016").read())
            self.assertTrue(data["rows"])
            self.assertEqual(len(data["files"]), 3)
            page = urllib.request.urlopen(base + "/inspection?q=").read().decode("utf-8")
            self.assertIn("Список на осмотр", urllib.request.urlopen(base + "/").read().decode("utf-8"))
            self.assertIn("На осмотр", page)
        finally:
            server.shutdown()

    def test_model_buttons(self) -> None:
        """Кнопки моделей: Civic, Corolla, Camry, Accord — каждая только своя модель; можно несколько сразу."""
        def hit(key: str, make: str, model: str) -> bool:
            want, rx = app.MODEL_BUTTONS[key]
            return make.lower() == want and bool(re.search(rx, model, re.I))
        self.assertTrue(hit("camry", "Toyota", "Camry SE"))
        self.assertTrue(hit("camry", "Toyota", "Camry Hybrid LE"))
        self.assertFalse(hit("camry", "Toyota", "Camry Solara SE"))
        self.assertFalse(hit("camry", "Honda", "Camry SE"))
        self.assertTrue(hit("accord", "Honda", "Accord Sport"))
        self.assertTrue(hit("accord", "Honda", "Accord Hybrid EX-L"))
        self.assertFalse(hit("accord", "Honda", "Accord Crosstour EX"))
        self.assertFalse(hit("corolla", "Toyota", "Corolla Cross LE"))
        # 14.12: Mazda 3, Mazda 6, Honda Fit, Honda CR-V, Toyota RAV4
        self.assertTrue(hit("mazda3", "Mazda", "Mazda3 I Touring"))
        self.assertTrue(hit("mazda3", "Mazda", "3 Sport"))
        self.assertFalse(hit("mazda3", "Mazda", "Mazda6 I Sport"))
        self.assertFalse(hit("mazda3", "Mazda", "CX-30 Select"))
        self.assertTrue(hit("mazda6", "Mazda", "Mazda6 I Grand Touring"))
        self.assertFalse(hit("mazda6", "Mazda", "Mazda3 S"))
        self.assertTrue(hit("fit", "Honda", "Fit EX"))
        self.assertFalse(hit("fit", "Toyota", "Fit EX"))
        self.assertTrue(hit("crv", "Honda", "CR-V EX-L"))
        self.assertTrue(hit("crv", "Honda", "CR-V Hybrid Sport"))
        self.assertFalse(hit("crv", "Honda", "HR-V EX"))
        self.assertTrue(hit("rav4", "Toyota", "RAV4 XLE"))
        self.assertTrue(hit("rav4", "Toyota", "RAV4 Hybrid SE"))
        self.assertFalse(hit("rav4", "Toyota", "Highlander LE"))
        self.assertTrue(hit("cx5", "Mazda", "CX-5 Grand Touring"))     # 05.12: кнопка Mazda CX-5
        self.assertTrue(hit("cx5", "Mazda", "CX5 Touring"))
        for other in ("CX-50 Premium", "CX-30 2.5 S", "MX-5 Miata", "CX-9 Touring", "Mazda3 Touring"):
            self.assertFalse(hit("cx5", "Mazda", other), other)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            page = urllib.request.urlopen(base + "/").read().decode("utf-8")
            for name in ("Honda Civic", "Toyota Corolla", "Toyota Camry", "Honda Accord", "Mazda CX-5", "Mazda 3", "Mazda 6", "Honda Fit", "Honda CR-V", "Toyota RAV4"):
                self.assertIn(name, page)
            # 15.12: порядок кнопок — Civic, Corolla, Mazda 3 | Accord, Camry, Mazda 6 | CR-V, RAV4, CX-5 | Fit
            names = re.search(r"const MODEL_NAMES=\{(.*?)\};", page).group(1)
            self.assertEqual(re.findall(r"(\w+):'", names), ["civic", "corolla", "mazda3", "accord", "camry", "mazda6", "crv", "rav4", "cx5", "fit"])
            self.assertEqual(set(re.findall(r"(\w+):'", names)), set(app.MODEL_BUTTONS))
            every = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1").read())["rows"]
            got = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&models=civic,camry,accord").read())["rows"]
        finally:
            server.shutdown()
        want = [r for r in every if any(hit(k, str(r.get("make", "")), f"{r.get('model', '')} {r.get('trim', '')}")
                                        for k in ("civic", "camry", "accord"))]
        self.assertTrue(want)
        self.assertEqual(sorted(r.get("vin") or r.get("lot_number") for r in got), sorted(r.get("vin") or r.get("lot_number") for r in want))


    def test_carfax_clean_button(self) -> None:
        """05.12: «🛡 Carfax без ДТП» — только машины, у которых Carfax есть и в нём нет ДТП, рамы, титула."""
        from unittest import mock
        self.assertTrue(carfax.clean({"accidents": 0, "owners": 1}))
        for bad in ({"accidents": 1}, {"accidents": 0, "structural": True}, {"accidents": 0, "title": ["salvage"]}, {"accidents": None}, {}):
            self.assertFalse(carfax.clean(bad), bad)
        every = app.search_rows(app.find_pages([self.tmp], 168), app.PageCache(), load_costs(COSTS), "", archive=True)
        vins = [r["vin"] for r in every if len(str(r.get("vin", ""))) == 17][:3]
        self.assertEqual(len(vins), 3)
        tmp = Path(tempfile.mkdtemp())
        (tmp / "carfax.json").write_text(json.dumps({vins[0]: {"summary": {"accidents": 0, "owners": 1}},
                                                      vins[1]: {"summary": {"accidents": 2, "owners": 1}},
                                                      vins[2]: {"summary": {"accidents": 0, "structural": True}}}), encoding="utf-8")
        with mock.patch.object(carfax, "PATH", tmp / "carfax.json"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                d = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&hours=168&cfclean=1").read())
            finally:
                server.shutdown()
        self.assertEqual([r["vin"] for r in d["rows"]], [vins[0]])
        self.assertEqual((d["cfclean_total"], d["cfx_total"]), (1, 3))
        for part in ("🛡 Carfax без ДТП", "cfclean:onlyCfClean?'1':''", "onlyCfClean=false;onlyTitled=false;"):
            self.assertIn(part, app.PAGE)

    def test_only_titled_button(self) -> None:
        """05.12: «📄 Только с титулом» — убирает машины с «Title absent» (и Title delay / No title) в замечаниях аукциона."""
        from lot_analyzer.bid import title_absent
        self.assertTrue(title_absent("Altered suspension, Title absent"))
        self.assertTrue(title_absent("TITLE DELAY"))
        self.assertFalse(title_absent("No title issues"))
        self.assertFalse(title_absent("Title branded - not actual miles"))
        self.assertFalse(title_absent(""))
        every = app.search_rows(app.find_pages([self.tmp], 168), app.PageCache(), load_costs(COSTS), "", archive=True)
        cars = [dict(r) for r in every if len(str(r.get("vin", ""))) == 17][:3]
        cars[0]["auction_notes"] = "Altered suspension, Title absent"
        cars[1]["defects"] = "title delay"
        with mock.patch.object(app, "search_rows", return_value=cars):
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                d = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&hours=168").read())
                got = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&hours=168&titled=1").read())
            finally:
                server.shutdown()
        self.assertEqual((d["notitle_total"], len(d["rows"])), (2, 3))
        self.assertEqual([r["vin"] for r in got["rows"]], [cars[2]["vin"]])
        for part in ("📄 Только с титулом", "titled:onlyTitled?'1':''", "localStorage.getItem('la-titled')"):
            self.assertIn(part, app.PAGE)

    def test_title_trouble_at_the_end(self) -> None:
        """05.12: без титула (Title absent) и брендированный титул — в самом конце списка при любой сортировке,
        кроме «💰 Мои ставки» и «лот: A1, A2 …»."""
        from lot_analyzer.bid import title_trouble
        self.assertEqual(title_trouble({"auction_notes": "Altered suspension, Title absent"}, ""), "нет титула")
        self.assertEqual(title_trouble({"auction_notes": "Title branded - miles exempt"}, ""), "брендированный титул")
        self.assertEqual(title_trouble({}, "Salvage title"), "брендированный титул")
        self.assertEqual(title_trouble({"auction_notes": "No title issues, 1 owner"}, "No salvage"), "")
        self.assertEqual(app.list_tier({"calc_verdict": "МОЖНО: до $5,000", "title_trouble": "нет титула"}), 2)
        self.assertEqual(app.list_tier({"calc_verdict": "МОЖНО: до $5,000"}), 0)
        every = app.search_rows(app.find_pages([self.tmp], 168), app.PageCache(), load_costs(COSTS), "", archive=True)
        absent = [r for r in every if r.get("title_trouble")]
        self.assertTrue(all(app.list_tier(r) in (2, 3) for r in absent))
        cars = [dict(r, title_trouble="") for r in every if len(str(r.get("vin", ""))) == 17][:4]
        cars[0]["title_trouble"] = "нет титула"
        cars[1]["title_trouble"] = "брендированный титул"
        for i, c in enumerate(cars):
            c.update(calc_profit_market_usd=str(9000 - 1000 * i), lot_number=f"A/{i + 1}", group="popular",
                     auction=cars[0]["auction"], location=cars[0]["location"], place=cars[0].get("place", ""))
        with mock.patch.object(app, "search_rows", return_value=cars):
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            got = lambda qs: [r["vin"] for r in json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&hours=168&" + qs).read())["rows"]]
            try:
                want = [cars[2]["vin"], cars[3]["vin"], cars[0]["vin"], cars[1]["vin"]]
                self.assertEqual(got(""), want)                            # по выгоде
                self.assertEqual(got("sort=profit"), want)                 # прибыль ↓ — всё равно в конце
                self.assertEqual(got("sort=lane"), [c["vin"] for c in cars])   # по лотам — как идут на торгах
            finally:
                server.shutdown()
        self.assertIn("▼ В самом конце — интересны меньше всего: без титула на руках (Title absent)", app.PAGE)
        # 07.12: без титула — ярко в строке; со ставкой — мигает, баннер над списком, предупреждение при вводе ставки
        cars[0].update(my_proxy_usd="5200", passed="")                     # торги впереди, ставка стоит
        with mock.patch.object(app, "search_rows", return_value=cars):
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                d = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/rows?passed=1&hours=168").read())
            finally:
                server.shutdown()
        self.assertEqual([(b["vin"], b["bid"], b["why"]) for b in d["notitle_bids"]], [(cars[0]["vin"], "5200", "нет титула")])
        for part in ("function titleBadge(x)", "TITLE ABSENT — нет титула на руках", "ВАША СТАВКА", "titleBidBanner(d)",
                     "⛔ Ставка на машину без титула", 'class="titlebid"', "@keyframes tbpulse"):
            self.assertIn(part, app.PAGE)
        from lot_analyzer import inspection, voice
        self.assertIn("TITLE ABSENT", inspection._title_html({"title_trouble": "нет титула", "my_proxy_usd": "5200"}))
        self.assertEqual(voice.car_of(dict(cars[0]))["title"], "нет титула")
        js = (ROOT / "tools" / "android_voice" / "app" / "src" / "main" / "assets" / "app.js").read_text(encoding="utf-8")
        self.assertIn('class="titlebad${c.mp ? " withbid" : ""}"', js)

    def test_vin_box_above_the_list(self) -> None:
        """05.12: поиск по VIN прямо над списком (то же, что поле вверху); нашли — окно само к списку; клавиша / — туда."""
        page = app.PAGE
        bar, table = page.index('<form id="vinbar"'), page.index('<tbody id="rows">')
        self.assertLess(page.index('id="stat"'), bar)
        self.assertLess(bar, table)
        self.assertNotIn("<table", page[bar:page.index("</form>", bar)])
        for part in ('id="q2"', "function vinBarGo()", "function vinBarClear()", "render(d);listJumpNow()", "listJump=true;vinTimer=setTimeout(refresh,250)",
                     "$('q').dispatchEvent(new Event('input'))", "if(e.key!=='/'", "seen[t]||vinOf($('q').value))return ''"):
            self.assertIn(part, page)


class PhotoOpensLotTest(unittest.TestCase):
    """Нажатие на фото машины — лот в соседней вкладке (как «Открыть лот ↗»); видно, что фото нажимается."""

    def test_photo_link(self) -> None:
        page = app.PAGE
        cell = page.split('<td>${x.photo_main_url?')[1].split("</td>")[0]
        self.assertIn('href="${esc(x.lot_url||x.photo_main_url)}" target="_blank"', cell)   # ссылка на лот; нет лота — на фото
        self.assertIn("Открыть лот ↗", cell)                                              # подпись при наведении
        self.assertIn('class="thumbl nopic" href="${esc(x.lot_url)}"', cell)               # «нет фото» — тоже на лот
        self.assertNotIn('title="Открыть эту машину на аукционе', page)                   # отдельной кнопки «Открыть лот» нет (28.11): лот — по фото
        handler = page.split("document.addEventListener('click',e=>{")[1].split("},true);")[0]
        self.assertIn('a[target="_blank"]', handler)                                       # фото — тоже соседней вкладкой в фоне


class CarfaxServiceTest(unittest.TestCase):
    """Carfax: итоги по-английски, сервисные записи, календарь ТО (ремень ГРМ), отчёт хранится в программе (синтетика)."""

    REPORT = ("US $49.99\n2012 Honda Odyssey EX-L\n112,480 mi | VIN: 5FNRL5H65CB000001\nMinivan | 3.5L V6 F SOHC 24V | Gasoline | Front wheel drive\n"
              "CARFAX 1-Owner Vehicle\nPersonal Vehicle\nNo accidents or damage reported to CARFAX\n14 Service History Records\n"
              "Detailed History\n"
              "03/10/2013\t7,950\tHonda Dealer\nIrvine, CA\tVehicle serviced\n- Oil and filter changed\n- Tires rotated\n"
              "04/02/2014\t16,200\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n- Brake fluid flushed/changed\n"
              "05/11/2015\t25,600\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n"
              "06/01/2016\t35,100\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n- Transmission fluid changed\n"
              "07/15/2017\t46,000\tQuick Lube\tVehicle serviced\n- Oil and filter changed\n"
              "08/20/2018\t58,300\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n- Tires rotated\n"
              "09/09/2019\t69,900\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n"
              "10/10/2020\t80,200\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n- Spark plugs replaced\n"
              "11/11/2021\t90,500\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n"
              "12/12/2022\t100,700\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n"
              "06/05/2023\t104,000\tCalifornia Smog\tEmissions inspection performed\n"
              "01/15/2024\t108,900\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n- Tires rotated\n"
              "Ownership History\nOwner 1\nPersonal\nOwned in the following states California\n") + "Service note line. " * 60

    def setUp(self) -> None:
        from unittest import mock
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(carfax, "PATH", self.tmp / "carfax.json"), mock.patch.object(carfax, "TEXT_DIR", self.tmp / "text")]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()

    def test_english_line(self) -> None:
        self.assertEqual(carfax.line({"owners": 1, "accidents": 0}), "1 owner · No accidents")
        self.assertEqual(carfax.line({"owners": 2, "accidents": 1, "severity": ["лёгкое"]}), "2 owners · 1 minor accident")
        self.assertEqual(carfax.line({"owners": 1, "accidents": 1, "severity": ["среднее"], "impact": ["спереди"]}), "1 owner · 1 moderate accident (front)")
        self.assertEqual(carfax.line({"owners": 3, "accidents": 2, "severity": ["лёгкое", "среднее"], "usage": ["аренда"]}),
                         "3 owners · 2 accidents (minor, moderate) · rental")
        self.assertEqual(carfax.flags({"owners": 4, "usage": ["аренда"]}), ["4 owners", "rental"])

    def test_service_and_plan(self) -> None:
        s = carfax.parse(self.REPORT)
        self.assertEqual((s["engine"], s["car"]), ("3.5L V6", "2012 Honda Odyssey EX-L"))
        evts = carfax.events(self.REPORT)
        svc = [e for e in evts if e["kind"] == "service"]
        self.assertEqual(len(svc), 11)                                                 # смог-тест — не сервис
        self.assertEqual(svc[0], {"date": "2013-03-10", "miles": 7950, "kind": "service", "types": ["oil", "rotation"], "state": "CA", "what": ""})
        st = carfax.service_stats(evts, today=dt.date(2026, 11, 21))
        self.assertEqual((st["records"], st["verdict"], st["oil_changes"]), (11, "regular", 11))
        self.assertIn("Service: 11 records, regular", carfax.stats_line(st))
        done = carfax.last_done(evts)
        self.assertEqual(done["spark_plugs"], ["2020-10-10", 80200])
        cfg = carfax.load_maintenance()
        items = {r["type"]: r for r in carfax.plan("Honda", 2012, "112480", s["engine"], done, cfg, today=dt.date(2026, 11, 21))}
        self.assertEqual(items["timing_belt"]["status"], "due")                       # V6 Honda — ремень, 105 тыс. прошли, записи нет
        self.assertEqual(items["spark_plugs"]["status"], "ok")                        # меняли на 80 тыс.
        warn = carfax.plan_warnings(list(items.values()))
        self.assertTrue(warn[0].startswith("Timing belt due — no record (every 105k mi / 7 yrs)"))
        # ремень меняли — не пора; Camry 2.5 I4 — цепь; двигатель не известен — так и пишем
        ok = carfax.plan("Honda", 2012, "112480", "3.5L V6", {**done, "timing_belt": ["2021-11-11", 90500]}, cfg, today=dt.date(2026, 11, 21))
        self.assertEqual(next(r for r in ok if r["type"] == "timing_belt")["status"], "ok")
        self.assertEqual(next(r for r in carfax.plan("Toyota", 2014, "130000", "2.5L I4", {}, cfg) if r["type"] == "timing_belt")["status"], "skip")
        self.assertEqual(next(r for r in carfax.plan("Toyota", 2005, "95000", "3.3L V6", {}, cfg) if r["type"] == "timing_belt")["status"], "due")
        self.assertEqual(next(r for r in carfax.plan("Honda", 2012, "112480", "", {}, cfg) if r["type"] == "timing_belt")["status"], "unknown")

    def test_saved_report_and_recon(self) -> None:
        vin = "5FNRL5H65CB000001"
        self.assertTrue(carfax.save(vin, "https://www.carfaxonline.com/vhr/" + vin, self.REPORT))
        self.assertIn(self.REPORT[:200], carfax.saved_text(vin))                      # полный текст — в программе
        row = {"vin": vin, "year": "2012", "make": "Honda", "model": "Odyssey", "odometer_miles": "112480"}
        carfax.attach([row])
        self.assertEqual(row["carfax_saved"], "1")
        self.assertIn("Timing belt due — no record", row["carfax_service"])
        self.assertIn("timing belt due", row["carfax_autocheck"])
        self.assertIn("Ремень ГРМ", row["carfax_check"])
        carfax.attach([row])
        self.assertEqual(row["carfax_autocheck"].count("timing belt due"), 1)          # повторный расчёт — не дважды
        from lot_analyzer.bid import estimate_recon
        recon, found = estimate_recon(row["carfax_autocheck"], load_costs(COSTS))
        self.assertGreaterEqual(recon, 1000)                                           # ремень — в ремонт (потолок ниже)
        page = carfax.page(vin, "112480", "2012 Honda Odyssey EX-L")
        for text in ("1 owner · No accidents", "Timing belt", "due — no record", "Service history — 11", "Полный текст отчёта", "Spark plugs"):
            self.assertIn(text, page)
        self.assertEqual(carfax.page("1HGCM82633A000000"), "")
        # окно и телефон: страница /carfax/<VIN>
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            body = urllib.request.urlopen(f"{base}/carfax/{vin}?mi=112480").read().decode("utf-8")
            self.assertIn("CARFAX — 2012 Honda Odyssey EX-L", body)
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(f"{base}/carfax/1HGCM82633A000000")
            self.assertEqual(err.exception.code, 404)
        finally:
            server.shutdown()
        self.assertIn("/carfax/${esc(x.vin)}?mi=", app.PAGE)                          # «Открыть Carfax» — отчёт в программе

    def test_engine_from_vin_decode(self) -> None:
        from lot_analyzer.vin_features import _engine_text
        self.assertEqual(_engine_text({"DisplacementL": "3.5", "EngineCylinders": "6", "EngineConfiguration": "V-Shaped", "EngineModel": "J35Z8"}), "3.5L V6 J35Z8")
        self.assertEqual(_engine_text({"DisplacementL": "2.5", "EngineCylinders": "4", "EngineConfiguration": "Horizontally opposed (boxer)"}), "2.5L H4")
        self.assertEqual(_engine_text({"FuelTypePrimary": "Electric"}), "Electric")


class CarfaxHistoryChecksTest(unittest.TestCase):
    """Carfax: перерывы в регистрации, сколько держали владельцы, миль в год, скрутка, отзывные кампании, наводнения, перепродажи."""

    BAD = ("2016 Toyota Camry SE\n85,500 mi | VIN: 4T1BF1FK0GU000009\nSedan 4 DR | 2.5L I4 F DOHC 16V | Gasoline\n"
           "Manufacturer Recall\n1 Open Recall\nBasic Warranty\nWarranty Expired\n"
           "Ownership History\tOwner 1\tOwner 2\tOwner 3\n"
           "Year purchased\t2016\t2017\t2018\n"
           "Estimated length of ownership\t1 yr. 2 mo.\t4 mo.\t7 years\n"
           "Estimated miles driven per year\t12,000/yr\t9,000/yr\t14,000/yr\n"
           "Last reported odometer reading\t14,200\t17,800\t85,500\n"
           "Detailed History\n"
           "02/10/2016\t12\tToyota of Houston\nHouston, TX\tVehicle sold\n"
           "03/01/2016\tTexas Motor Vehicle Dept.\nHouston, TX\tRegistration issued or renewed\n"
           "10/15/2017\t17,800\tHouston Auto Auction\nHouston, TX\tSold at auction\n"
           "11/20/2017\t17,900\tAuto Dealer\nDallas, TX\tVehicle offered for sale\n"
           "03/05/2018\tTexas Motor Vehicle Dept.\tRegistration issued or renewed\n"
           "06/01/2018\t52,000\tQuick Lube\nLos Angeles, CA\tVehicle serviced\n- Oil and filter changed\n"
           "06/01/2021\t41,000\tCalifornia DMV\tRegistration issued or renewed\n"
           "01/10/2025\t80,000\tCarMax\nOntario, CA\tVehicle offered for sale\n"
           "06/10/2025\t83,000\tAuto Auction\nFontana, CA\tOffered for sale at auction\n"
           "11/01/2025\t85,500\tAuto Dealer\nIrvine, CA\tVehicle offered for sale\n") + "Filler line. " * 80

    def test_checks(self) -> None:
        evts = carfax.events(self.BAD)
        h = carfax.history(self.BAD, evts, today=dt.date(2026, 11, 22))
        self.assertEqual([o["months"] for o in h["owners"]], [14, 4, 84])
        self.assertEqual([o["per_year"] for o in h["owners"]], [12000, 9000, 14000])
        self.assertEqual(h["recalls_open"], 1)
        self.assertEqual((h["odo_drops"][0][1], h["odo_drops"][0][3]), (52000, 41000))
        self.assertIn(["2018-03-05", "2021-06-01"], [g[:2] for g in h["reg_gaps"]])   # регистрация не продлевалась 3 года
        self.assertEqual(h["flood"][0]["event"], "Hurricane Harvey")                  # Houston, TX — в даты Harvey
        self.assertEqual(h["listings"]["recent"], 3)
        text = " · ".join(c for c, _ in carfax.history_checks(h, "61000"))
        for part in ("Auction miles 61,000 < Carfax 85,500", "Odometer went down: 52,000 (06/2018) → 41,000 (06/2021)",
                     "In TX around Hurricane Harvey (08/2017)", "Owner 2 kept it 4 mo", "Offered for sale 3× since 01/2025",
                     "Registration gap 2018–2021", "1 open recall"):
            self.assertIn(part, text)
        levels = dict(carfax.history_checks(h, "61000"))
        self.assertEqual(levels["Owner 2 kept it 4 mo"], "bad")
        self.assertNotIn("Owner 3", text)                                              # последний ещё владеет
        # чистая история — ничего лишнего
        clean = "2019 Honda Civic LX\nManufacturer Recall\nNo Recalls Reported\nEstimated length of ownership\t6 years\n" \
                "Estimated miles driven per year\t11,000/yr\n05/01/2020\t10,000\tHonda Dealer\tVehicle serviced\n- Oil and filter changed\n"
        hc = carfax.history(clean, carfax.events(clean))
        self.assertEqual(carfax.history_checks(hc, "70000"), [("~11,000 mi/yr", "info")])

    def test_attach_and_page(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(carfax, "PATH", tmp / "carfax.json"), mock.patch.object(carfax, "TEXT_DIR", tmp / "text"):
            vin = "4T1BF1FK0GU000009"
            self.assertTrue(carfax.save(vin, "", self.BAD))
            row = {"vin": vin, "year": "2016", "make": "Toyota", "model": "Camry", "odometer_miles": "61000"}
            carfax.attach([row])
            self.assertEqual(row["carfax_checks_bad"], "1")
            self.assertIn("Hurricane Harvey", row["carfax_flags"])
            self.assertIn("Наводнение", row["carfax_check"])
            self.assertIn("Пробег: сверить", row["carfax_check"])
            page = carfax.page(vin, "61000")
            for part in ("History checks", "Owner 2: bought 2017, 4 mo", "Вся история", "Sold at auction".lower()):
                self.assertIn(part, page if part != "sold at auction" else page.lower())
            # запись старой версии разбора с сохранённым текстом — пересчитывается сама
            data = json.loads((tmp / "carfax.json").read_text(encoding="utf-8"))
            data[vin].pop("hist")
            data[vin]["v"] = 1
            (tmp / "carfax.json").write_text(json.dumps(data), encoding="utf-8")
            row2 = {"vin": vin, "year": "2016", "make": "Toyota", "model": "Camry", "odometer_miles": "86000"}
            carfax.attach([row2])
            self.assertIn("Odometer went down", row2["carfax_checks"])
            self.assertEqual(json.loads((tmp / "carfax.json").read_text(encoding="utf-8"))[vin]["v"], carfax.PARSE_V)


class FbMarketTest(unittest.TestCase):
    """Facebook Marketplace через Muse: редкое короткое задание, ответ CSV, цены объявлений — в цену продажи (синтетика)."""

    def setUp(self) -> None:
        from unittest import mock
        from lot_analyzer import fb_market
        self.fb = fb_market
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(fb_market, "PATH", self.tmp / "fb_market.json")
        self.patch.start()
        self.costs = load_costs(COSTS)

    def tearDown(self) -> None:
        self.patch.stop()

    def rows(self) -> list[dict]:
        car = lambda vin, model, year, miles, **kw: {"vin": vin, "make": "Honda" if model in ("Odyssey", "Accord") else "Toyota", "model": model,
                                                      "trim": "EX", "year": str(year), "odometer_miles": str(miles), "popular": "да",
                                                      "kbb_private_party_usd": "14000", **kw}
        return [car("A" * 17, "Odyssey", 2014, 112000), car("B" * 17, "Odyssey", 2015, 118000), car("C" * 17, "Sienna", 2012, 150000),
                car("D" * 17, "Accord", 2016, 90000, passed="1"), car("E" * 17, "Sienna", 2013, 140000, rejected="2026-11-20"),
                car("F" * 17, "Accord", 2018, 60000, kbb_private_party_usd=""),                  # без KBB, ставки и осмотра — не спрашиваем
                car("G" * 17, "Accord", 2010, 200000, calc_verdict="НЕВЫГОДНО: дорого")]

    def test_task_answer_and_price(self) -> None:
        t = self.fb.task(self.rows(), self.costs, now=1_800_000_000)
        self.assertEqual([g["key"] for g in t["groups"]], ["honda|odyssey|2013-2015|80000-120000", "toyota|sienna|2010-2012|120000-160000"])
        self.assertIn("G1: Honda Odyssey 2013-2015, 80,000-120,000 miles", t["text"])
        self.assertIn("Do not message sellers", t["text"])
        self.assertIn("group,year,make,model,trim,miles,price,city,days_listed,seller,url", t["text"])
        self.fb.mark_asked(t["ids"], now=1_800_000_000)
        self.assertEqual(self.fb.task(self.rows(), self.costs, now=1_800_000_000 + 3600)["groups"], [])   # уже спросили — не повторяем
        answer = ("Here are the results:\n```csv\ngroup,year,make,model,trim,miles,price,city,days_listed,seller,url\n"
                  "G1,2014,Honda,Odyssey,EX-L,110000,$11,500,Irvine,3,private,https://fb.example/1\n"
                  "G1,2015,Honda,Odyssey,EX,121000,12000,Anaheim,10,private,https://fb.example/2\n"
                  "G1,2013,Honda,Odyssey,LX,105000,10000,Tustin,,private,https://fb.example/3\n"
                  "G1,2014,Honda,Odyssey,Touring,98000,13500,Orange,5,dealer,https://fb.example/4\n"
                  "G1,2014,Honda,Odyssey,EX,,,Irvine,,private,https://fb.example/5\n```\nLet me know if you need more.")
        out = self.fb.add_answer(answer, now=1_800_000_000 + 7200)
        self.assertEqual((out["ok"], out["added"], out["groups"]), (True, 4, 1))           # без цены — пропущено
        self.assertEqual(self.fb.add_answer(answer, now=1_800_000_000 + 7300)["added"], 0)  # тот же ответ дважды — не задваиваем
        self.assertFalse(self.fb.add_answer("sorry, nothing found")["ok"])
        rows = self.rows()
        self.fb.attach(rows, self.costs, now=1_800_000_000 + 8000)
        self.assertEqual((rows[0]["fb_median_usd"], rows[0]["fb_n"]), ("11500", "3"))      # частные (их 3 — хватает): 10,000 / 11,500 / 12,000
        self.assertIn("Facebook: медиана 3 объявлений", rows[0]["fb_note"])
        self.assertEqual(rows[2]["fb_median_usd"], "")                                     # по Sienna объявлений нет
        self.fb.attach(rows, self.costs, now=1_800_000_000 + 40 * 86400)
        self.assertEqual(rows[0]["fb_median_usd"], "")                                     # устарели (max_age_days)
        # цена продажи: KBB 14,000; объявления 11,750 × 0,93 = 10,927; вес 50% → 12,464
        from lot_analyzer.bid import BidInput, calculate
        plain = calculate(BidInput(auction="CarMax", kbb_private_party=14000), self.costs)
        fbr = calculate(BidInput(auction="CarMax", kbb_private_party=14000, fb_price=11750), self.costs)
        self.assertEqual(round(plain.sale_price), 14000)
        self.assertEqual(round(fbr.sale_price), round(14000 + 0.5 * (11750 * 0.93 - 14000)))
        self.assertIn("Facebook: объявления $11,750", fbr.sale_source)
        self.assertLess(fbr.max_bid, plain.max_bid)
        off = calculate(BidInput(auction="CarMax", kbb_private_party=14000, fb_price=11750), dict(self.costs, fb_market={"use_in_sale": False}))
        self.assertEqual(round(off.sale_price), 14000)

    def test_task_for_picked_cars(self) -> None:
        """«🛒 Рынок» у машины: задание только по выбранным машинам — строка на машину (год ±1, пробег ±20 тыс., комплектация),
        даже если её группу уже спрашивали и машина не в «кандидатах»; ответ C1… понимается рядом с общим G1…."""
        rows = self.rows()
        t = self.fb.task(rows, self.costs, now=1_800_000_000)
        self.fb.mark_asked(t["ids"], now=1_800_000_000)                                  # общее задание уже скопировано
        picked = self.fb.task(rows, self.costs, now=1_800_000_100, vins=["a" * 17, "F" * 17, "Z" * 17])
        self.assertEqual(picked["ids"], {"C1": "honda|odyssey|2013-2015|80000-120000", "C2": "honda|accord|2016-2018|40000-80000"})
        self.assertIn("C1: Honda Odyssey 2013-2015, 92,000-132,000 miles (like EX)", picked["text"])
        self.assertIn("C2: Honda Accord 2017-2019, 40,000-80,000 miles (like EX)", picked["text"])   # без KBB — всё равно по просьбе
        self.assertNotIn("Sienna", picked["text"])
        self.assertIn("group = C1, C2", picked["text"])
        self.assertIn("Do not message sellers", picked["text"])
        self.assertEqual(picked["missing"], ["Z" * 17])                                   # такой машины в списке нет
        self.fb.mark_asked(picked["ids"], now=1_800_000_200)
        self.assertEqual(set(self.fb.load()["task"]["ids"]), {"G1", "G2", "C1", "C2"})     # оба задания поймём
        out = self.fb.add_answer("group,year,make,model,trim,miles,price,city,days_listed,seller,url\n"
                                 "C2,2018,Honda,Accord,EX,61000,17500,Irvine,2,private,https://fb.example/c2\n"
                                 "G2,2012,Toyota,Sienna,LE,150000,9000,Tustin,,private,https://fb.example/g2", now=1_800_000_300)
        self.assertEqual((out["added"], out["groups"]), (2, 2))
        keys = {x["url"]: x["group_key"] for x in self.fb.load()["listings"]}
        self.assertEqual(keys["https://fb.example/c2"], "honda|accord|2016-2018|40000-80000")
        self.assertEqual(keys["https://fb.example/g2"], "toyota|sienna|2010-2012|120000-160000")
        self.assertEqual(self.fb.task(rows, self.costs, vins=["Z" * 17])["text"], "")       # нет машин — нет задания

    def test_file_and_endpoints(self) -> None:
        downloads = self.tmp / "dl"
        downloads.mkdir()
        (downloads / "fb_market_2026-11-22.csv").write_text("group,year,make,model,trim,miles,price,city,days_listed,seller,url\n"
                                                           "G1,2014,Honda,Odyssey,EX,110000,11500,Irvine,3,private,\n", encoding="utf-8")
        self.assertEqual(self.fb.import_files([downloads]), 1)
        self.assertEqual(self.fb.import_files([downloads]), 0)                             # тот же файл — один раз
        self.assertEqual(len(self.fb.load()["listings"]), 1)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            t = json.loads(urllib.request.urlopen(base + "/api/fb_task").read())
            self.assertEqual(t["text"], "")                                                # машин нет — и задания нет
            t = json.loads(urllib.request.urlopen(base + "/api/cg_task?vins=" + "A" * 17 + ",bad").read())
            self.assertEqual((t["text"], t["missing"]), ("", ["A" * 17]))                  # выбранной машины в списке нет
            req = urllib.request.Request(base + "/api/fb_answer", data=json.dumps({"text": "group,year,make,model,trim,miles,price,city,days_listed,seller,url\nG2,2012,Toyota,Sienna,LE,150000,9000,Garden Grove,,private,https://fb.example/9"}).encode(),
                                         headers={"Content-Type": "application/json"})
            self.assertEqual(json.loads(urllib.request.urlopen(req).read())["added"], 1)
        finally:
            server.shutdown()
        page = app.PAGE
        for part in ("function drawFb(d)", "📋 Задание для Muse", "📥 Ответ Muse", "🛒 FB", "mktToggle(this)", "🛒 Рынок",
                     '<div id="mktbar"', "srcTask('cg',MKT)", "?vins="):
            self.assertIn(part, page)


class AgentAutoTest(unittest.TestCase):
    """«🤖 сам»: Muse — расширение берёт задание из программы, отдаёт ответ; CarGurus — страница /agent/cg для Claude в Chrome."""

    CSV = ("group,year,make,model,trim,miles,price,city,days_listed,seller,url\n"
           "G1,2014,Honda,Odyssey,EX,110000,11500,Irvine,3,private,https://fb.example/a1\n"
           "G1,2015,Honda,Odyssey,EX-L,118000,12900,Tustin,5,private,https://fb.example/a2\n")

    def setUp(self) -> None:
        from unittest import mock
        from lot_analyzer import agent_auto, cargurus, fb_market
        self.aa, self.fb, self.cg = agent_auto, fb_market, cargurus
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(agent_auto, "PATH", self.tmp / "agent_auto.json"),
                        mock.patch.object(fb_market, "PATH", self.tmp / "fb_market.json"),
                        mock.patch.object(cargurus, "PATH", self.tmp / "cargurus.json")]
        for x in self.patches:
            x.start()

    def tearDown(self) -> None:
        for x in self.patches:
            x.stop()

    @staticmethod
    def task(text: str = "Search Facebook Marketplace near ZIP 92620\nReply ONLY with CSV\n\nG1: Honda Odyssey 2013-2015") -> dict:
        return {"text": text, "ids": {"G1": "honda|odyssey|2013-2015|80000-120000"} if text else {}, "groups": [{}] if text else []}

    def test_queue_take_report(self) -> None:
        aa, t0 = self.aa, 1_800_000_000
        self.assertFalse(aa.queue("fb", self.task(""), now=t0)["ok"])                       # спрашивать нечего
        out = aa.queue("fb", self.task(), "picked", ["A" * 17, "B" * 17], now=t0)
        self.assertTrue(out["ok"])
        self.assertEqual((out["job"]["state"], out["job"]["cars"]), ("queued", 2))
        job = aa.next_job("fb", lambda: self.fail("общее задание не нужно"), now=t0 + 30)
        self.assertEqual((job["state"], job["kind"]), ("taken", "picked"))
        self.assertIsNone(aa.next_job("fb", lambda: self.fail("занято"), now=t0 + 60))      # одно задание за раз
        self.assertFalse(aa.queue("fb", self.task(), now=t0 + 90)["ok"])                    # агент работает — не мешаем
        aa.report("fb", job["id"], "sent", now=t0 + 100)
        self.assertEqual(aa.summary(now=t0 + 200)["fb"]["job"]["state"], "sent")
        aa.report("fb", job["id"], "done", "загружено 5", now=t0 + 900)
        sm = aa.summary(now=t0 + 901)["fb"]
        self.assertIsNone(sm["job"])
        self.assertEqual((sm["last"]["state"], sm["last"]["note"]), ("done", "загружено 5"))
        self.assertIsNone(aa.report("fb", "чужой", "done", now=t0 + 902))                   # чужое задание — не трогаем
        # взяли и пропали (окно закрыли, Mac уснул) — через час можно снова, в итоге — ошибка
        aa.queue("fb", self.task(), now=t0 + 1000)
        aa.next_job("fb", dict, now=t0 + 1000)
        self.assertTrue(aa.queue("fb", self.task(), now=t0 + 1000 + 61 * 60)["ok"])
        self.assertEqual(aa.summary(now=t0 + 1000 + 61 * 60)["fb"]["last"]["state"], "error")

    def test_auto_once_a_day(self) -> None:
        aa, calls = self.aa, []
        build = lambda: calls.append(1) or self.task()
        day = lambda d, h: time.strptime(f"2026-11-{d} {h}:10", "%Y-%m-%d %H:%M")
        self.assertIsNone(aa.next_job("fb", build, now=1, local_now=day(23, 20)))           # авто выключено
        aa.set_auto("fb", True)
        self.assertIsNone(aa.next_job("fb", build, now=2, local_now=day(23, 18)))           # до 19:00 — нет
        self.assertEqual(calls, [])
        job = aa.next_job("fb", build, now=3, local_now=day(23, 19))
        self.assertEqual((job["kind"], len(calls)), ("auto", 1))
        aa.report("fb", job["id"], "done", "ok", now=4)
        self.assertIsNone(aa.next_job("fb", build, now=5, local_now=day(23, 22)))           # в тот же день — больше нет
        self.assertEqual(len(calls), 1)
        self.assertIsNone(aa.next_job("fb", lambda: calls.append(1) or self.task(""), now=6, local_now=day(24, 19)))
        self.assertIn("свежие", aa.summary(now=7)["fb"]["last"]["note"])                    # назавтра спрашивать нечего
        aa.set_auto("fb", False)
        self.assertFalse(aa.summary()["fb"]["auto"])

    def test_endpoints_muse_and_claude_page(self) -> None:
        from unittest import mock
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path: str, body: dict, la: bool = True) -> dict:
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if la else {})})
            return json.loads(urllib.request.urlopen(req).read())
        try:
            with mock.patch.object(self.fb, "task", lambda rows, costs, now=None, src=self.fb.FB, vins=None: self.task()), \
                 mock.patch.object(self.cg, "task", lambda rows, costs, now=None, vins=None: self.task("On CarGurus.com …\nReply ONLY with CSV")):
                with self.assertRaises(urllib.error.HTTPError) as no:                         # чужой сайт без заголовка — нельзя
                    post("/api/agent_next", {"src": "fb"}, la=False)
                self.assertEqual(no.exception.code, 403)
                self.assertEqual(post("/api/agent_next", {"src": "fb"}), {})                  # заданий нет
                self.assertTrue(post("/api/agent_run", {"src": "fb", "vins": ["a" * 17]}, la=False)["ok"])   # кнопка окна
                job = post("/api/agent_next", {"src": "fb"})
                self.assertEqual(job["url"], "https://muse.ai/")
                self.assertIn("Reply ONLY with CSV", job["text"])
                self.assertIn("honda|odyssey|2013-2015|80000-120000", self.fb.load()["asked"])   # спросили — номера G1 известны
                self.assertEqual(post("/api/agent_report", {"src": "fb", "id": job["id"], "state": "sent"}), {"ok": True})
                out = post("/api/agent_report", {"src": "fb", "id": job["id"], "state": "done", "text": "Here you go:\n" + self.CSV + "Muse can make mistakes."})
                self.assertTrue(out["close"])
                self.assertIn("загружено объявлений: 2", out["note"])
                self.assertEqual(len(self.fb.load()["listings"]), 2)
                self.assertEqual(self.aa.summary()["fb"]["last"]["state"], "done")
                # ответ без таблицы: вкладка остаётся, группы можно спросить снова
                post("/api/agent_run", {"src": "fb"}, la=False)
                job = post("/api/agent_next", {"src": "fb"})
                out = post("/api/agent_report", {"src": "fb", "id": job["id"], "state": "done", "text": "Sorry, I can't search Marketplace now."})
                self.assertEqual(out, {"ok": False, "close": False})
                self.assertIn("без таблицы", self.aa.summary()["fb"]["last"]["note"])
                self.assertNotIn("honda|odyssey|2013-2015|80000-120000", self.fb.load()["asked"])
                post("/api/agent_auto", {"src": "fb", "on": True}, la=False)
                self.assertTrue(self.aa.summary()["fb"]["auto"])
                # CarGurus: страница для Claude в Chrome — задание, поле ответа; ответ со страницы — в программу
                page = urllib.request.urlopen(base + "/agent/cg").read().decode("utf-8")
                for part in ("On CarGurus.com", "Load answer", "do not contact sellers or dealers", "/api/agent_answer", "'X-LA':'1'"):
                    self.assertIn(part, page)
                self.assertEqual(self.aa.summary()["cg"]["job"]["state"], "sent")
                self.assertIn("On CarGurus.com", urllib.request.urlopen(base + "/agent/cg").read().decode("utf-8"))   # обновили — то же задание
                with self.assertRaises(urllib.error.HTTPError):
                    post("/api/agent_answer", {"src": "cg", "text": self.CSV}, la=False)
                out = post("/api/agent_answer", {"src": "cg", "text": self.CSV.replace("city,days_listed", "city,days_on_market")})
                self.assertEqual((out["ok"], out["found"]), (True, 2))
                self.assertEqual(self.aa.summary()["cg"]["last"]["state"], "done")
            with mock.patch.object(self.cg, "task", lambda rows, costs, now=None, vins=None: self.task("")):
                self.assertIn("Nothing to do now", urllib.request.urlopen(base + "/agent/cg").read().decode("utf-8"))
        finally:
            server.shutdown()
        for part in ("function agentBlock(s,A)", "🤖 Muse — сам (авто)", "авто раз в день", "agentRun('cg',MKT)", "/agent/cg", "CG_SHORTCUT", "type:'agent-tick'"):
            self.assertIn(part, app.PAGE)

    def test_cargurus_through_muse(self) -> None:
        """05.12: CarGurus через Muse — одно задание Muse за раз (сначала Facebook), ответ — по номеру задания в CarGurus;
        не вышло — переключатель «через Claude в Chrome»."""
        aa, t0 = self.aa, 1_800_000_000
        self.assertEqual(aa.load()["cg"]["via"], "muse")
        self.assertEqual(aa.muse_sources(), ["fb", "cg"])
        aa.queue("cg", self.task("Open CarGurus.com …"), now=t0)
        aa.queue("fb", self.task(), now=t0)
        builds = {"fb": lambda: self.task(""), "cg": lambda: self.task("")}
        s, job = aa.next_muse(builds, now=t0 + 10)
        self.assertEqual(s, "fb")
        self.assertIsNone(aa.next_muse(builds, now=t0 + 70))                                # Muse занят Facebook — CarGurus ждёт
        self.assertEqual(aa.owner(job["id"]), "fb")
        aa.report("fb", job["id"], "done", "ok", now=t0 + 600)
        s, job = aa.next_muse(builds, now=t0 + 660)
        self.assertEqual((s, job["text"]), ("cg", "Open CarGurus.com …"))
        self.assertEqual(aa.owner(job["id"]), "cg")
        self.assertEqual(aa.owner(""), "")
        aa.set_via("cg", "claude")                                                          # не вышло — через Claude в Chrome
        self.assertEqual((aa.muse_sources(), aa.load()["cg"]["job"]), (["fb"], None))
        aa.queue("cg", self.task("Open CarGurus.com …"), now=t0 + 700)
        self.assertIsNone(aa.next_muse(builds, now=t0 + 760))                               # Muse его не берёт
        self.assertEqual(aa.summary()["cg"]["via"], "claude")

    def test_cargurus_through_muse_endpoints(self) -> None:
        from unittest import mock
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path: str, body: dict, la: bool = True) -> dict:
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if la else {})})
            return json.loads(urllib.request.urlopen(req).read())
        cg_csv = self.CSV.replace("city,days_listed", "city,days_on_market")
        try:
            with mock.patch.object(self.fb, "task", lambda rows, costs, now=None, src=self.fb.FB, vins=None: self.task("")), \
                 mock.patch.object(self.cg, "task", lambda rows, costs, now=None, vins=None: self.task("Open CarGurus.com …\nReply ONLY with CSV")):
                self.assertTrue(post("/api/agent_run", {"src": "cg"}, la=False)["ok"])     # кнопка «🤖 CarGurus — сам (Muse)»
                job = post("/api/agent_next", {"src": "fb"})                               # расширение спрашивает как обычно
                self.assertEqual((job["src"], job["url"]), ("cg", "https://muse.ai/"))
                self.assertIn("Open CarGurus.com", job["text"])
                self.assertIn("honda|odyssey|2013-2015|80000-120000", self.cg.load()["asked"])
                out = post("/api/agent_report", {"src": "fb", "id": job["id"], "state": "done", "text": "Here:\n" + cg_csv})
                self.assertTrue(out["close"])
                self.assertEqual(len(self.cg.load()["listings"]), 2)                       # в CarGurus, не в Facebook
                self.assertEqual(len(self.fb.load()["listings"]), 0)
                self.assertEqual(self.aa.summary()["cg"]["last"]["state"], "done")
                post("/api/agent_auto", {"src": "cg", "via": "claude"}, la=False)          # переключатель в окне
                self.assertEqual(self.aa.summary()["cg"]["via"], "claude")
                self.assertTrue(post("/api/agent_run", {"src": "cg"}, la=False)["ok"])
                self.assertEqual(post("/api/agent_next", {"src": "fb"}), {})               # Muse CarGurus больше не берёт
        finally:
            server.shutdown()
        for part in ("🤖 CarGurus — сам (Muse)", "agentVia('claude')", "agentVia('muse')", "cgMuse()"):
            self.assertIn(part, app.PAGE)

    def test_extension_muse(self) -> None:
        ext = Path(__file__).resolve().parent.parent / "tools" / "kbb_extension"
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], app.EXTENSION_VERSION)
        self.assertIn("https://*.muse.ai/*", manifest["host_permissions"])
        self.assertIn({"matches": ["https://*.muse.ai/*"], "js": ["muse_page.js"], "run_at": "document_idle"}, manifest["content_scripts"])
        self.assertIn("'muse_auto.js'", (ext / "background.js").read_text(encoding="utf-8"))
        self.assertIn("agent-tick", (ext / "app_bridge.js").read_text(encoding="utf-8"))
        page = (ext / "muse_page.js").read_text(encoding="utf-8")
        self.assertEqual(page.count(".click("), page.count("b.click()"))        # нажимает только «Отправить» рядом с полем
        self.assertIn("muse-hello", page)                                         # только во вкладке задания
        auto = (ext / "muse_auto.js").read_text(encoding="utf-8")
        self.assertIn("'X-LA': '1'", auto)
        # 07.12: Muse — в своём окне на заднем плане, вас не перебрасывает; показать окно — только когда вы не за компьютером
        self.assertIn("chrome.windows.create({ url: url, focused: false", auto)
        self.assertNotIn("chrome.tabs.create({ url: url, active: false }", auto)
        self.assertIn("chrome.idle.queryState(60", auto)
        self.assertIn("idle", manifest["permissions"])
        self.assertNotIn("ask({ type: 'muse-show' })", page)
        self.assertIn("ask({ type: 'muse-back', prev: shownFor.prev })", page)
        self.assertIn("muse\\.ai", auto)


class ResaleTest(unittest.TestCase):
    """«🔁 Перепродажи»: машины, купленные на торгах CarMax, в выгрузке поиска Manheim — кто купил, где выставил, наценка (синтетика)."""

    HEADER = ("Inventory,Vin,Year,Make,Model,Trim,Interior Color,Exterior Color,Odometer Value,Odometer Units,Drivetrain,"
              "Transmission Type,Engine Type,MMR,Condition Report Grade,Seller Name,Auction House,Pickup Location,Starts At,"
              "Ends At,Lane,Run,Bid Amount,Buy Now Price,Event Sale Name,Seller Comments,Status,Notes")

    def setUp(self) -> None:
        from unittest import mock
        from lot_analyzer import resale, results
        self.rs, self.results = resale, results
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(resale, "PATH", self.tmp / "resale.json"),
                        mock.patch.object(results, "HISTORY_PATH", self.tmp / "auction_results.csv")]
        for x in self.patches:
            x.start()
        self.dl = self.tmp / "dl"
        self.dl.mkdir()
        rec = lambda vin, date, auction, price, buyer, outcome="Sold": {
            "key": f"{vin}-{date}-{auction}", "date": date, "auction": auction, "code": "", "lot": "A/3", "vin": vin, "year": "2018",
            "make": "Toyota", "model": "Camry XLE", "miles": "179545", "cr": "", "mmr": "", "outcome": outcome, "price": price,
            "source": "auction_all_x.csv", "remarks": "", "kbb": "", "buyer": buyer}
        self.history = {r["key"]: r for r in (
            rec("4T1B11HK9JU000001", "2026-11-16", "CarMax Oceanside", "8250", "WILLYS AUTO LLC"),
            rec("5TDXK3DC1FS000002", "2026-11-16", "CarMax Murrieta", "7400", "JS AUTO SALES LLC"),
            rec("JTDKN3DU0C5000003", "2026-11-16", "CarMax Murrieta", "3600", "WILLYS AUTO LLC"),       # на Manheim — раньше покупки
            rec("5TDXK3DC1FS000002", "2026-11-27", "Manheim Riverside", "9300", ""),                   # продана на Manheim потом
            rec("1HGCR2F35GA000004", "2026-11-17", "CarMax Pleasanton", "3500", "WILLYS AUTO LLC"))}  # на Manheim не нашлась
        rows = [
            'Simulcast,4T1B11HK9JU000001,2018,Toyota,Camry,XLE,Black,White,179900,mi,FWD,Automatic,"4 Cylinder",9800,3.1,'
            '"Willys Auto, LLC","Manheim Southern California","CA - Manheim Southern California",2026-11-26T16:00:00Z,2026-11-27T06:59:59Z,7,41,,,,,Live,',
            'Timed Sale,4T1B11HK9JU000001,2018,Toyota,Camry,XLE,Black,White,179900,mi,FWD,Automatic,"4 Cylinder",9800,3.1,'
            '"Willys Auto, LLC","Manheim Southern California","CA - Manheim Southern California",2026-11-20T07:00:00Z,2026-11-28T07:00:00Z,,,9100,9950,,,Live,',
            'Simulcast,5TDXK3DC1FS000002,2015,Toyota,Sienna,SE,Gray,Silver,219500,mi,FWD,Automatic,"6 Cylinder",8900,2.4,'
            '"Fast Lane Wholesale","Manheim Riverside","CA - Manheim Riverside",2026-11-27T17:00:00Z,2026-11-28T06:59:59Z,3,12,,,,,Live,',
            'Simulcast,JTDKN3DU0C5000003,2012,Toyota,Prius,Three,Gray,Blue,219000,mi,FWD,Automatic,"4 Cylinder",5200,2.0,'
            '"Someone","Manheim California","CA - Manheim California",2026-11-02T16:00:00Z,2026-11-03T06:59:59Z,2,5,,,,,Live,',
            'Simulcast,2T1BURHE0JC000099,2019,Toyota,Corolla,LE,Black,White,60000,mi,FWD,Automatic,"4 Cylinder",12000,,'
            '"Other","Manheim California","CA - Manheim California",2026-11-26T16:00:00Z,2026-11-27T06:59:59Z,8,40,,,,,Live,']
        self.export = self.dl / "manheim_search_1124.csv"
        self.export.write_bytes(("\r".join([self.HEADER] + rows) + "\r").encode("utf-8"))
        self.now = dt.datetime(2026, 11, 24, 12, 0).timestamp()
        os.utime(self.export, (self.now, self.now))

    def tearDown(self) -> None:
        for x in self.patches:
            x.stop()

    def test_match_markup_and_page(self) -> None:
        rs = self.rs
        sm = rs.refresh([self.dl], self.history, now=self.now)
        self.assertEqual((sm["cars"], sm["files"], sm["buys"]), (2, 1, 4))
        found = {r["vin"]: r for r in rs.rows(rs.load())}
        self.assertEqual(set(found), {"4T1B11HK9JU000001", "5TDXK3DC1FS000002"})   # Prius — на Manheim раньше покупки; Corolla — не с CarMax
        camry = found["4T1B11HK9JU000001"]
        self.assertTrue(camry["self"])                                        # «Willys Auto, LLC» на Manheim = WILLYS AUTO LLC на CarMax
        self.assertEqual((camry["ask"], camry["ask_kind"], camry["markup"], camry["days"]), (9950, "Buy Now", 1700, 8))
        self.assertEqual(len(camry["seen"]), 2)                               # живые торги и OVE
        sienna = found["5TDXK3DC1FS000002"]
        self.assertEqual((sienna["ask_kind"], sienna["markup"], sienna["self"]), ("продана", 1900, False))   # продана на Manheim $9,300
        self.assertEqual(sienna["sellers"], ["Fast Lane Wholesale"])
        willys = next(b for b in sm["by_buyer"] if b["buyer"] == "WILLYS AUTO LLC")
        self.assertEqual((willys["found"], willys["bought"], willys["self"], willys["markup"]), (1, 3, 1, 1700))
        # тот же файл второй раз не читается; новые итоги CarMax — сверка заново
        mtime = (self.tmp / "resale.json").stat().st_mtime_ns
        rs.refresh([self.dl], self.history, now=self.now)
        self.assertEqual((self.tmp / "resale.json").stat().st_mtime_ns, mtime)
        page = rs.page(rs.load(), rs.carmax_buys(self.history))
        for part in ("Перепродажи", "WILLYS AUTO LLC", "сам на Manheim", "Buy Now $9,950", "+$1,700", "Fast Lane Wholesale", "16.11 Oceanside"):
            self.assertIn(part, page)

    def test_window_and_endpoint(self) -> None:
        self.results.save_history(self.history)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.dl], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            page = urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/resale").read().decode("utf-8")
        finally:
            server.shutdown()
        self.assertIn("WILLYS AUTO LLC", page)
        self.assertIn("4T1B11HK9JU000001", page)
        for part in ("function drawResale(d)", '<div id="rsl"', 'href="/resale"', "Перепродажи"):
            self.assertIn(part, app.PAGE)
        empty = self.rs.page({"files": {}, "cars": {}, "listed": 0}, {})
        self.assertIn("Совпадений пока нет", empty)


class FollowupTest(unittest.TestCase):
    """«🔎 Повторный Carfax»: машины дилеров из списка через 21 день после CarMax — Carfax ещё раз, что стало после продажи (синтетика)."""

    def setUp(self) -> None:
        from unittest import mock
        from lot_analyzer import followup, results
        self.fu, self.results = followup, results
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(followup, "PATH", self.tmp / "followup.json"), mock.patch.object(carfax, "PATH", self.tmp / "carfax.json"),
                        mock.patch.object(carfax, "TEXT_DIR", self.tmp / "text"), mock.patch.object(results, "HISTORY_PATH", self.tmp / "results.csv"),
                        mock.patch.object(app, "CARFAX_AUTO_PATH", self.tmp / "carfax_auto.json"),
                        mock.patch.object(app, "CARFAX_LOGIN_PATH", self.tmp / "carfax_login.json")]
        for x in self.patches:
            x.start()
        app.CARFAX_STATUS.clear()
        app.CARFAX_AUTO_RECENT.clear()
        today = dt.date.today()
        self.d = {k: (today - dt.timedelta(days=n)).isoformat() for k, n in (("A", 22), ("B", 4), ("C", 22), ("D", 60))}
        rec = lambda vin, date, buyer: {"key": vin, "date": date, "auction": "CarMax Murrieta", "code": "", "lot": "A/7", "vin": vin, "year": "2015",
                                        "make": "Toyota", "model": "Sienna SE", "miles": "198500", "cr": "", "mmr": "", "outcome": "Sold",
                                        "price": "7400", "source": "x", "remarks": "", "kbb": "", "buyer": buyer}
        self.history = {r["key"]: r for r in (rec("5TDXK3DC1FS00000A", self.d["A"], "WILLYS AUTO LLC"),
                                               rec("5TDXK3DC1FS00000B", self.d["B"], "JS AUTO SALES LLC"),
                                               rec("5TDXK3DC1FS00000C", self.d["C"], "OTHER MOTORS LLC"),          # не в списке
                                               rec("5TDXK3DC1FS00000D", self.d["D"], "WILLYS AUTO LLC"))}          # слишком давно
        self.costs = load_costs(COSTS)

    def tearDown(self) -> None:
        for x in self.patches:
            x.stop()
        app.CARFAX_STATUS.clear()
        app.CARFAX_AUTO_RECENT.clear()

    def report(self, carmax_day: str) -> str:
        d0 = dt.date.fromisoformat(carmax_day)
        f = lambda n: (d0 + dt.timedelta(days=n)).strftime("%m/%d/%Y")
        return ("CARFAX Vehicle History Report for this 2015 Toyota Sienna SE. " * 8 + "\nDetailed History\n"
                f"{f(-200)}  150,000  Toyota of Riverside  Riverside, CA  Vehicle serviced - Oil and filter changed\n"
                f"{f(0)}  198,500  CarMax Auctions  Murrieta, CA  Sold at auction\n"
                f"{f(9)}  198,520  Manheim Riverside  Riverside, CA  Offered for sale at auction\n"
                f"{f(18)}  198,600  California Motor Vehicle Dept.  Riverside, CA  Title issued or updated - New owner reported\n")

    def test_queue_result_reminder(self) -> None:
        fu = self.fu
        sm = fu.refresh(self.history, self.costs)
        self.assertEqual((sm["cars"], sm["due"], sm["later"], sm["done"]), (2, 1, 1, 0))       # C — не наш дилер, D — давно
        self.assertEqual(sm["next"], (dt.date.fromisoformat(self.d["B"]) + dt.timedelta(days=21)).isoformat())
        self.results.save_history(self.history)
        nxt = app.carfax_next([], self.costs)                       # ваших машин в очереди нет — повторный Carfax
        self.assertEqual((nxt["vin"], nxt.get("followup")), ("5TDXK3DC1FS00000A", True))
        self.assertIn("повторно", nxt["car"])
        self.assertEqual(app.carfax_next([], self.costs)["vin"], "")             # по одной, с паузой
        self.assertIsNotNone(carfax.save("5TDXK3DC1FS00000A", "https://www.carfaxonline.com/x", self.report(self.d["A"])))
        sm = fu.refresh(self.history, self.costs)
        self.assertEqual((sm["done"], sm["new"]), (1, 1))
        car = fu.load()["cars"]["5TDXK3DC1FS00000A"]
        self.assertEqual(len(car["events"]), 2)                                  # сама продажа на CarMax и старый сервис — не считаются
        self.assertIn("аукцион Manheim Riverside", car["verdict"])
        self.assertIn("новый владелец (CA)", car["verdict"])
        self.assertIn("аукцион Manheim Riverside", sm["latest"][0]["verdict"])
        page = fu.page(fu.load(), self.costs)
        for part in ("WILLYS AUTO LLC", "Ждут проверки (1)", "JS AUTO SALES", "аукцион Manheim Riverside", "/carfax/5TDXK3DC1FS00000A", "🔁 ещё раз"):
            self.assertIn(part, page)
        fu.mark_viewed()
        self.assertEqual(fu.refresh(self.history, self.costs)["new"], 0)
        self.assertTrue(fu.again("5TDXK3DC1FS00000A"))
        self.assertEqual(fu.refresh(self.history, self.costs)["due"], 1)
        self.assertEqual(fu.set_buyers(remove="JS Auto Sales, LLC", costs=self.costs), ["WILLYS AUTO", "ARICAL AUTOS", "AUTO SALES EXIM", "AD AUTO HOUSE", "WHITTON LEASING",
                                                                                              "QUADRUM AUTO GROUP", "DRIVELINE", "MY CAR INC", "SYMBOLIC MOTOR CARS",
                                                                                              "AUTO EMPIRE", "GOSSLER MOTORS", "ROMCAR", "1 AUTO DEAL"])
        self.assertIn("DAMAS INC", fu.set_buyers(add="Damas Inc", costs=self.costs))
        # AD AUTO HOUSE добавлен позже: сняли сами — больше не возвращается
        self.assertNotIn("AD AUTO HOUSE", fu.set_buyers(remove="AD AUTO HOUSE", costs=self.costs))
        self.assertNotIn("AD AUTO HOUSE", fu.config(self.costs, fu.load())["buyers"])

    def test_dealer_added_later_joins_edited_list_once(self) -> None:
        """Список уже правили на странице до 01.12 (без AD AUTO HOUSE) — дилер добавляется один раз."""
        fu = self.fu
        fu.PATH.write_text(json.dumps({"cars": {}, "buyers": ["WILLYS AUTO", "DAMAS INC"]}), encoding="utf-8")
        buyers = fu.config(self.costs, fu.load())["buyers"]
        self.assertEqual(buyers[:3], ["WILLYS AUTO", "DAMAS INC", "AD AUTO HOUSE"])
        for name in ("AD AUTO HOUSE", "WHITTON LEASING LLC", "DRIVELINE USED CARS", "DRIVELINE PRE OWNED", "MY CAR INC", "QUADRUM AUTO GROUP", "AUTO EMPIRE", "GOSSLER MOTORS"):
            self.assertTrue(fu.watched(name, buyers), name)      # 15.12: AUTO EMPIRE, GOSSLER MOTORS
        from lot_analyzer import resale
        self.assertTrue(resale.watched("Gossler Motors"))              # 15.12: на Manheim под своим именем

    def test_endpoint_and_window(self) -> None:
        self.results.save_history(self.history)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(body: dict, la: bool = True) -> dict:
            req = urllib.request.Request(base + "/api/followup", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if la else {})})
            return json.loads(urllib.request.urlopen(req).read())
        try:
            page = urllib.request.urlopen(base + "/followup").read().decode("utf-8")
            self.assertIn("Повторный Carfax", page)
            self.assertIn("5TDXK3DC1FS00000A", page)
            with self.assertRaises(urllib.error.HTTPError):
                post({"add": "DAMAS INC"}, la=False)
            self.assertIn("DAMAS INC", post({"add": "DAMAS INC"})["buyers"])
        finally:
            server.shutdown()
        self.assertEqual(self.costs["followup"]["after_days"], 21)
        for part in ("function drawFollowup(d)", '<div id="fup"', 'href="/followup"', "Повторный Carfax"):
            self.assertIn(part, app.PAGE)


class FlipTest(unittest.TestCase):
    """«🔁 Опт на Manheim»: MMR машин CarMax по выгрузкам Manheim и потолок перепродажи на Manheim (синтетика)."""

    HEADER = ResaleTest.HEADER

    def setUp(self) -> None:
        from unittest import mock
        from lot_analyzer import flip, resale, results
        self.fl, self.results = flip, results
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(flip, "OBS_PATH", self.tmp / "mmr_obs.json"), mock.patch.object(resale, "PATH", self.tmp / "resale.json"),
                        mock.patch.object(results, "HISTORY_PATH", self.tmp / "results.csv")]
        for x in self.patches:
            x.start()
        self.dl = self.tmp / "dl"
        self.dl.mkdir()
        rows = []
        for i, (miles, mmr) in enumerate(((60000, 13000), (80000, 12000), (100000, 11000), (120000, 10000), (140000, 9000), (90000, 11600))):
            rows.append(f'Simulcast,2T1BURHE0HC00{i:04d},2017,Toyota,Corolla,LE,Black,White,{miles},mi,FWD,Automatic,"4 Cylinder",{mmr},3.5,'
                        f'"Dealer {i}","Manheim California","CA - Manheim California",2026-11-26T16:00:00Z,2026-11-27T06:59:59Z,8,{i + 1},,,,,Live,')
        (self.dl / "manheim_export.csv").write_bytes(("\r".join([self.HEADER] + rows) + "\r").encode("utf-8"))
        self.costs = load_costs(COSTS)

    def tearDown(self) -> None:
        for x in self.patches:
            x.stop()

    def test_estimate_and_flip(self) -> None:
        fl = self.fl
        obs = fl.refresh_obs([self.dl])
        self.assertEqual(len(obs["cars"]), 6)
        idx = fl.index(obs)
        est, n, how = fl.estimate("2017", "Toyota", "Corolla LE", "LE", "100000", idx)
        self.assertEqual((n, how), (6, "тот же год и комплектация"))
        self.assertAlmostEqual(est, 11000, delta=600)
        self.assertLess(fl.estimate("2017", "Toyota", "Corolla", "", "140000", idx)[0], fl.estimate("2017", "Toyota", "Corolla", "", "60000", idx)[0])
        self.assertIsNone(fl.estimate("2017", "Toyota", "Corolla", "", "1", idx)[0])           # пробег не указан
        self.assertIsNone(fl.estimate("2017", "Honda", "Civic", "", "90000", idx)[0])          # похожих нет
        self.assertGreater(fl.estimate("2018", "Toyota", "Corolla", "SE", "100000", idx)[0], est)   # год ±1: на год новее — дороже
        f = fl.flip(10000, "CarMax", self.costs, {}, price=8000)
        self.assertEqual((f["ratio"], f["proceeds"], f["costs"]["Сбор продавца Manheim"]), (1.0, 10000, 275))
        self.assertEqual(f["profit"], round(10000 - sum(f["costs"].values()) - 8000 - f["buy_fee"]))
        g = fl.flip(10000, "CarMax", self.costs, {}, price=f["ceiling"])
        self.assertGreaterEqual(g["profit"], 500 - 25)                                            # потолок — прибыль около $500
        stats = {"Manheim California": {"bands": [[5000, 1.05], [10000, 0.99], [20000, 1.0]], "median": 1.0}}
        self.assertEqual(fl.flip(8000, "CarMax", self.costs, stats)["ratio"], 0.99)               # «цена ÷ MMR» — по вашим итогам

    def test_attach_backtest_page(self) -> None:
        fl = self.fl
        items = json.dumps([["Продажа", 14000], ["Ремонт (major engine defect)", -3000], ["Доставка с аукциона", -200]], ensure_ascii=False)
        rows = [{"auction": "CarMax", "vin": "2T1BURHE0HC999991", "year": "2017", "make": "Toyota", "model": "Corolla", "trim": "LE",
                 "odometer_miles": "100000", "market_estimate_usd": "8000", "calc_profit_items": "[]"},
                {"auction": "CarMax", "vin": "2T1BURHE0HC999992", "year": "2017", "make": "Toyota", "model": "Corolla", "trim": "LE",
                 "odometer_miles": "100000", "market_estimate_usd": "8000", "calc_profit_items": items},
                {"auction": "CarMax", "vin": "2T1BURHE0HC999993", "year": "2017", "make": "Toyota", "model": "Corolla", "trim": "LE",
                 "odometer_miles": "100000", "mmr_manual": "1", "mmr_adjusted_usd": "15000", "calc_profit_items": "[]"},
                {"auction": "Manheim", "vin": "2T1BURHE0HC999994", "year": "2017", "make": "Toyota", "model": "Corolla", "odometer_miles": "100000"},
                {"auction": "CarMax", "vin": "2T1BURHE0HC999995", "year": "2017", "make": "Toyota", "model": "Corolla", "trim": "LE",
                 "odometer_miles": "100000", "market_estimate_usd": "8000", "calc_profit_items": "[]", "auction_notes": "Major transmission defect"}]
        fl.attach(rows, self.costs, [self.dl], history={})
        clean, recon, manual, manheim, notes = rows
        self.assertIn("Ремонт по замечаниям CarMax $2,500", notes["flip_note"])                      # в расчёте ремонта нет — по замечаниям CarMax
        self.assertTrue(clean["mmr_est_usd"] and clean["flip_ceiling_usd"] and clean["flip_profit_usd"])
        self.assertAlmostEqual(int(clean["flip_ceiling_usd"]) - int(recon["flip_ceiling_usd"]), 3200, delta=100)   # ремонт и доставка — из расчёта (сбор CarMax ниже при меньшей цене)
        self.assertIn("Ремонт по замечаниям CarMax $3,000", recon["flip_note"])
        self.assertEqual(manual["flip_mmr_usd"], "15000")                                          # вписанный MMR главнее прикидки
        self.assertIn("MMR вписан вами", manual["flip_note"])
        self.assertEqual(manheim["flip_ceiling_usd"], "")                                          # только машины CarMax
        today = dt.date.today().isoformat()
        hist = {f"k{i}": {"key": f"k{i}", "date": today, "auction": "CarMax Chino", "vin": f"2T1BURHE0HC88888{i}", "year": "2017", "make": "Toyota",
                          "model": "Corolla LE", "miles": "100000", "outcome": "Sold", "price": str(p), "buyer": "X", "lot": f"A/{i}"} for i, p in enumerate((7000, 9500, 12000, 4000))}
        bt = fl.backtest(hist, self.costs, fl.load_obs())
        self.assertEqual((bt["n"], bt["junk"], bt["ok"]), (3, 1, 1))                                 # $4,000 — дешевле половины MMR: не считаем
        self.results.save_history(hist)
        page = fl.page(hist, self.costs)
        for part in ("Опт на Manheim", "есть ли смысл", "сбор продавца Manheim", "По площадкам CarMax", "Chino"):
            self.assertIn(part, page)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.dl], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            self.assertIn("Опт на Manheim", urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/flip").read().decode("utf-8"))
        finally:
            server.shutdown()
        self.assertEqual(self.costs["manheim_flip"]["min_profit_usd"], 500)
        for part in ("function drawFlip(d)", '<div id="flp"', 'href="/flip"', "🔁 Manheim: до", "≈ MMR"):
            self.assertIn(part, app.PAGE)


class LiquidityTest(unittest.TestCase):
    """Ликвидность лота: ваши итоги торгов по модели + MMR ÷ KBB; MMR можно вписать в окне."""

    def test_liquidity_and_manual_mmr(self) -> None:
        from unittest import mock
        from lot_analyzer import liquidity
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(liquidity, "MMR_PATH", tmp / "mmr_manual.json"):
            hist = {}
            for i in range(14):
                hist[f"o{i}"] = {"date": "2026-11-10", "make": "Honda", "model": "Odyssey EX-L", "outcome": "Sold"}
            hist["o-ns"] = {"date": "2026-11-10", "make": "Honda", "model": "Odyssey", "outcome": "No Sale"}
            hist["old"] = {"date": "2026-01-10", "make": "Mazda", "model": "CX-9", "outcome": "Sold"}
            hist["cx"] = {"date": "2026-11-03", "make": "Mazda", "model": "CX-9 Touring", "outcome": "No Sale"}
            st = liquidity.model_stats(hist, today=dt.date(2026, 11, 22))
            self.assertEqual(st["honda|odyssey"], {"offered": 15, "sold": 14})
            self.assertTrue(liquidity.save_mmr("5FNRL5H65CB000001", "$9,800"))
            rows = [{"vin": "5FNRL5H65CB000001", "make": "Honda", "model": "Odyssey", "kbb_private_party_usd": "12500"},
                    {"vin": "JM3TB3CV0D0000001", "make": "Mazda", "model": "CX-9", "kbb_private_party_usd": "11000", "mmr_adjusted_usd": "5500"},
                    {"vin": "1G1ZD5ST0JF000001", "make": "Chevrolet", "model": "Malibu"}]
            liquidity.attach_mmr(rows)
            self.assertEqual((rows[0]["mmr_adjusted_usd"], rows[0]["mmr_manual"]), ("9800", "1"))
            self.assertEqual(rows[1]["mmr_manual"], "")                                    # свой MMR (Manheim) не трогаем
            liquidity.attach(rows, hist, today=dt.date(2026, 11, 22))
            self.assertEqual(rows[0]["liq"], "высокая")                                    # 14 из 15 продано, MMR/KBB 0.78
            self.assertIn("продано 14 из 15", rows[0]["liq_note"])
            self.assertEqual(rows[1]["liq"], "низкая")                                     # 0 из 1, MMR/KBB 0.50
            self.assertEqual(rows[2]["liq"], "")                                           # данных нет — не выдумываем
            self.assertTrue(liquidity.save_mmr("5FNRL5H65CB000001", ""))                  # пусто — убрать
            self.assertEqual(liquidity.load_mmr(), {})
        self.assertIn("function saveMmr(el)", app.PAGE)
        self.assertIn("💧", app.PAGE)


class CarGurusTest(unittest.TestCase):
    """CarGurus через Claude в Chrome: задание, ответ с IMV, цена продажи вместе с Facebook, ликвидность (синтетика)."""

    def test_task_answer_price_liquidity(self) -> None:
        from unittest import mock
        from lot_analyzer import cargurus, fb_market, liquidity
        tmp = Path(tempfile.mkdtemp())
        costs = load_costs(COSTS)
        rows = [{"vin": "A" * 17, "make": "Toyota", "model": "Sienna", "trim": "LE", "year": "2014", "odometer_miles": "120000",
                 "kbb_private_party_usd": "13000", "popular": "да"}]
        with mock.patch.object(cargurus, "PATH", tmp / "cargurus.json"), mock.patch.object(fb_market, "PATH", tmp / "fb.json"):
            t = cargurus.task(rows, costs, now=1_800_000_000)
            self.assertIn("Open CarGurus.com", t["text"])
            self.assertIn("within 50 miles", t["text"])
            self.assertIn("group,year,make,model,trim,miles,price,imv,deal,days_on_market,distance,city,seller,url", t["text"])
            self.assertIn("G1: Toyota Sienna 2013-2015, 120,000-160,000 miles", t["text"])
            self.assertIn("Do not contact dealers", t["text"])
            self.assertEqual(fb_market.task(rows, costs, now=1_800_000_000)["due"], 1)        # Facebook — отдельно, своя база
            cargurus.mark_asked(t["ids"], now=1_800_000_000)
            answer = "group,year,make,model,trim,miles,price,imv,deal,days_on_market,distance,city,seller,url\n" + "\n".join(
                f"G1,2014,Toyota,Sienna,LE,{118000 + i * 3000},{14500 + i * 300},{14000 + i * 200},{'Good Deal' if i % 2 else 'Fair Deal'},{20 + i * 5},{5 + i},Irvine,dealer,https://cg.example/{i}"
                for i in range(5))
            out = cargurus.add_answer(answer, now=1_800_000_100)
            self.assertEqual((out["ok"], out["added"]), (True, 5))
            self.assertEqual(cargurus.load()["listings"][0]["deal"], "fair")
            cargurus.attach(rows, costs, now=1_800_000_200)
            self.assertEqual((rows[0]["cg_imv_usd"], rows[0]["cg_n"], rows[0]["cg_days"]), ("14400", "5", "30"))
            self.assertIn("IMV $14,400", rows[0]["cg_note"])
            links = json.loads(rows[0]["cg_links"])                                        # номера 1 … 5 — ссылки на объявления
            self.assertEqual(len(links), 5)
            self.assertEqual(links[0]["u"], "https://cg.example/1")                          # ближе всех по пробегу (121,000 ↔ 120,000)
            self.assertIn("121,000 mi · $14,800 · IMV $14,200 · good deal", links[0]["t"])
        # цена продажи: CarGurus IMV 14,400 × 0,9 = 12,960; вместе с Facebook 11,750 × 0,93 = 10,927 — среднее 11,944, вес 50%
        from lot_analyzer.bid import BidInput, calculate
        only_cg = calculate(BidInput(auction="CarMax", kbb_private_party=13000, cg_price=14400), costs)
        self.assertEqual(round(only_cg.sale_price), round(13000 + 0.5 * (14400 * 0.9 - 13000)))
        both = calculate(BidInput(auction="CarMax", kbb_private_party=13000, cg_price=14400, fb_price=11750), costs)
        self.assertEqual(round(both.sale_price), round(13000 + 0.5 * ((14400 * 0.9 + 11750 * 0.93) / 2 - 13000)))
        self.assertIn("CarGurus: IMV $14,400 × 0.9", both.sale_source)
        self.assertIn("Facebook: объявления $11,750", both.sale_source)
        # ликвидность: в продаже ~30 дней — плюс
        liquidity.attach(rows, {}, today=dt.date(2026, 11, 22))
        self.assertIn("CarGurus: 5 похожих в 50 милях, в продаже ~30 дн.", rows[0]["liq_note"])
        # файл ответа в «Загрузках» — с любым именем со словом CarGurus; в окне — «📂 Выбрать файл» и перетаскивание
        dl = Path(tempfile.mkdtemp())
        (dl / "CarGurus Results (1).csv").write_text(answer.replace("cg.example", "cg2.example"), encoding="utf-8")
        (dl / "other.csv").write_text(answer, encoding="utf-8")
        with mock.patch.object(cargurus, "PATH", tmp / "cargurus2.json"):
            self.assertEqual(cargurus.import_files([dl]), 1)
            self.assertEqual(len(cargurus.load()["listings"]), 5)
        # заголовки «как получилось» (Mileage, Deal Rating, Instant Market Value), без колонки group — тоже читаем
        loose = ("Year,Make,Model,Trim,Mileage,Price,Instant Market Value,Deal Rating,Days on CarGurus,Distance (mi),City,Seller Type,Link\n"
                 "2014,Toyota,Sienna,LE,121000,\"$14,900\",\"$14,300\",Good Deal,12,8,Tustin,Dealer,https://cg.example/x\n")
        got = fb_market.parse_answer(loose, cargurus.CG)
        self.assertEqual((got[0]["price"], got[0]["imv"], got[0]["miles"], got[0]["deal"], got[0]["days"]), (14900, 14300, 121000, "good", 12))
        md = ("| Vehicle | Mileage | Price | IMV | Deal Rating |\n|---|---|---|---|---|\n"
              "| 2014 Toyota Sienna LE 8-Passenger | 119,500 | $14,900 | $14,200 | Good Deal |\n"
              "| 2015 Toyota Sienna XLE | 125,000 | $15,500 | $15,100 | Fair Deal |\n")
        got = fb_market.parse_answer(md, cargurus.CG)
        self.assertEqual([(g["year"], g["make"], g["model"], g["miles"], g["price"], g["imv"]) for g in got],
                         [(2014, "Toyota", "Sienna", 119500, 14900, 14200), (2015, "Toyota", "Sienna", 125000, 15500, 15100)])
        tsv = "Year\tMake\tModel\tMileage\tPrice\n2014\tToyota\tToyota Sienna LE\t120000\t14000\n"
        x = fb_market.parse_answer(tsv, cargurus.CG)[0]
        self.assertTrue(fb_market.comps({"make": "Toyota", "model": "Sienna", "year": "2014", "odometer_miles": "121000"},
                                        [dict(x, at=time.time())], {"max_age_days": 30, "min_listings": 1}, time.time()))   # «Toyota Sienna LE» = Sienna
        self.assertIn('type="file"', app.PAGE)
        self.assertIn("function srcFile(s,f)", app.PAGE)
        self.assertIn("ondrop=", app.PAGE)
        for part in ("🅲 CarGurus'", "📋 Задание для CarGurus", "🅲 CG", "function cmpLinks(raw)"):
            self.assertIn(part, app.PAGE)


class SafetyTest(unittest.TestCase):
    """Сбой дополнения (Carfax, CarGurus, Facebook, ликвидность) не роняет список; ошибка — в журнал и в окно."""

    def test_optional_step_failure_keeps_list(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        pages = tmp / "pages"
        pages.mkdir()
        shutil.copy(FIXTURES / "carmax_list_detailed_table.html", pages / "CarMax_Search_test.html") if (FIXTURES / "carmax_list_detailed_table.html").exists() else None
        app._RECENT_ERRORS.clear()
        with mock.patch.object(app, "ERRORS_PATH", tmp / "errors.log"), \
             mock.patch.object(app.carfax, "attach", side_effect=ValueError("плохая запись Carfax")):
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([pages], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                d = json.loads(urllib.request.urlopen(base + "/api/rows?hours=100000&passed=1").read())
                self.assertIn("rows", d)                                                    # список есть
                self.assertTrue(any("Carfax: ValueError: плохая запись Carfax" in e for e in d["errors"]))
                self.assertIn("плохая запись Carfax", (tmp / "errors.log").read_text(encoding="utf-8"))
                with mock.patch.object(app, "find_pages", side_effect=RuntimeError("сломалось")):
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        urllib.request.urlopen(base + "/api/rows?hours=24")
                    self.assertEqual(err.exception.code, 500)
                    self.assertIn("RuntimeError: сломалось", json.loads(err.exception.read())["error"])
            finally:
                server.shutdown()
        self.assertIn('id="progerr"', app.PAGE)


class PhoneAppSigningTest(unittest.TestCase):
    """Приложение на телефон: одна постоянная подпись — новая версия ставится поверх, адрес Mac и токен не пропадают."""

    def test_stable_signing(self) -> None:
        gradle = (ROOT / "tools" / "android_voice" / "app" / "build.gradle").read_text(encoding="utf-8")
        self.assertIn("signingConfig signingConfigs.stable", gradle)
        self.assertIn('rootProject.file("voice-app.keystore")', gradle)
        flow = (ROOT / ".github" / "workflows" / "android-voice.yml").read_text(encoding="utf-8")
        self.assertLess(flow.index("name: Signing key"), flow.index("name: Build APK"))
        self.assertIn("gh release create voice-app-key", flow)
        self.assertIn("--draft", flow.split("gh release create voice-app-key")[1].split("\n")[0])   # ключ — не в открытом релизе
        self.assertIn("*.keystore", (ROOT / ".gitignore").read_text(encoding="utf-8"))
        self.assertEqual(list((ROOT / "tools" / "android_voice").rglob("*.keystore")), [])          # ключа в репозитории нет

if __name__ == "__main__":
    unittest.main()


class PopularTest(unittest.TestCase):
    def test_popular_models(self):
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        from lot_analyzer.popular import is_popular
        costs = load_costs(DEFAULT_COSTS_PATH)
        yes = [("2014", "Honda", "Civic", "LX"), ("2018", "Toyota", "Camry", "Hybrid LE"), ("2016", "MAZDA", "MAZDA3", "i Sport"),
               ("2019", "Honda", "CR-V", "Hybrid EX"), ("2017", "Toyota", "RAV4", "Hybrid XLE"), ("2015", "Toyota", "Prius", "Two"),
               ("2022", "Tesla", "Model 3", "Standard Range"), ("2020", "Mazda", "CX-5", "Touring"), ("2012", "Toyota", "Corolla", "LE"),
               ("2014", "Lexus", "CT", "CT 200h"), ("2013", "Lexus", "CT 200h", "Base"), ("2016", "Lexus", "RX 450h", ""), ("2018", "Lexus", "RX", "350"),
               ("2016", "Lexus", "IS", "200t Base"), ("2014", "Lexus", "IS 250", ""), ("2017", "Lexus", "ES 350", ""), ("2020", "Lexus", "ES", "300h"), ("2018", "Honda", "Clarity Plug-in Hybrid", "Base"), ("2017", "Honda", "Clarity", "Electric"),
               ("2019", "Honda", "Insight", "EX"), ("2012", "Mazda", "Mazda3", "i Touring"),
               ("2018", "Lexus", "GX", "460"), ("2019", "Lexus", "NX", "300"), ("2015", "Lexus", "LS 460", "")]   # все Lexus
        no = [("2021", "Toyota", "Corolla Cross", "LE"), ("2022", "Tesla", "Model 3", "Long Range"), ("2023", "Tesla", "Model 3", "Standard Range"),
              ("2018", "Honda", "Civic Type R", "Touring"), ("2015", "Toyota", "Prius v", "Three"), ("2020", "Mazda", "CX-30", ""), ("2016", "Ford", "Focus", "SE"),
              ("2011", "Mazda", "Mazda3", "s Sport")]
        for y, mk, md, tr in yes:
            self.assertTrue(is_popular({"year": y, "make": mk, "model": md, "trim": tr}, costs), md)
        for y, mk, md, tr in no:
            self.assertFalse(is_popular({"year": y, "make": mk, "model": md, "trim": tr}, costs), f"{y} {md} {tr}")

    def test_acura_scion(self):
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        from lot_analyzer.popular import DEFAULT, is_popular
        for costs in (load_costs(DEFAULT_COSTS_PATH), {"popular_models": DEFAULT}):
            yes = [("2009", "Scion", "xB", ""), ("2016", "Scion", "iM", ""), ("2013", "Acura", "TSX", ""), ("2016", "Acura", "ILX", "Premium"),
                   ("2016", "Acura", "TLX", "Tech"), ("2015", "Acura", "RDX", "AWD"), ("2014", "Acura", "MDX", "Tech")]
            no = [("2008", "Acura", "TL", ""), ("2016", "Acura", "TLX", "V6 Tech"), ("2019", "Acura", "TLX", "SH-AWD A-Spec"),
                  ("2019", "Acura", "RDX", "A-Spec"), ("2005", "Acura", "MDX", "Touring"), ("2021", "Acura", "MDX", "")]
            for y, mk, md, tr in yes:
                self.assertTrue(is_popular({"year": y, "make": mk, "model": md, "trim": tr}, costs), f"{y} {md} {tr}")
            for y, mk, md, tr in no:
                self.assertFalse(is_popular({"year": y, "make": mk, "model": md, "trim": tr}, costs), f"{y} {md} {tr}")

    def test_buyable(self):
        from lot_analyzer import app
        self.assertTrue(app.buyable({"calc_max_bid_usd": "6000", "market_estimate_usd": "5800"}))
        self.assertFalse(app.buyable({"calc_max_bid_usd": "5000", "market_estimate_usd": "5800"}))
        self.assertTrue(app.buyable({"calc_max_bid_usd": "5000", "calc_max_bid_if_defect_usd": "6000", "market_estimate_usd": "5800"}))
        self.assertFalse(app.buyable({"calc_max_bid_usd": "6000", "market_estimate_usd": ""}))


class PickupTest(unittest.TestCase):
    def test_pickups(self):
        from lot_analyzer.popular import is_pickup
        for mk, md, tr in [("Ford", "F-150", "XLT"), ("Ram", "1500", "Big Horn"), ("Chevrolet", "Silverado 2500HD", "LT"),
                           ("Toyota", "Tacoma", "SR5"), ("GMC", "Sierra 1500", ""), ("Honda", "Ridgeline", "RTL"), ("Jeep", "Gladiator", "Sport")]:
            self.assertTrue(is_pickup({"make": mk, "model": md, "trim": tr}), md)
        for mk, md, tr in [("Toyota", "RAV4", "XLE"), ("Ford", "Explorer", "XLT"), ("Jeep", "Wrangler", "Sport"), ("BMW", "3 Series", "330i")]:
            self.assertFalse(is_pickup({"make": mk, "model": md, "trim": tr}), md)


class PlaceTest(unittest.TestCase):
    def test_place_names_and_filter(self):
        self.assertEqual(app.place_of_row({"auction": "CarMax", "location": "Murrieta"}), "CarMax Murrieta")
        self.assertEqual(app.place_of_row({"auction": "CarMax", "location": "Chino, CA"}), "CarMax Chino")
        self.assertEqual(app.place_of_row({"auction": "Manheim", "location": "CA - Manheim California"}), "Manheim California")
        self.assertEqual(app.place_of_row({"auction": "Manheim", "location": "CA - SANTA ANA"}), "Manheim — у продавца (не на площадке)")
        rows = [{"place": "CarMax Murrieta", "kbb_private_party_usd": "9000"}, {"place": "CarMax Murrieta"}, {"place": "CarMax Oceanside"}]
        only, places = app.by_place(rows, {"place": "CarMax Murrieta"})
        self.assertEqual(len(only), 2)
        self.assertEqual(places, [["CarMax Murrieta", 2], ["CarMax Oceanside", 1]])
        self.assertEqual(len(app.by_place(rows, {"place": "CarMax Murrieta", "picked": "1"})[0]), 1)
        rows.append({"place": "CarMax Chino"})
        self.assertEqual(len(app.by_place(rows, {"place": "CarMax Murrieta|CarMax Chino"})[0]), 3)    # несколько площадок сразу
        self.assertEqual(len(app.by_place(rows, {"place": "CarMax Oceanside|CarMax Chino"})[0]), 2)


class PassedTest(unittest.TestCase):
    def test_auction_passed_after_noon(self):
        import datetime as dt
        from lot_analyzer.schedule import passed
        saved = dt.datetime(2026, 10, 4, 15, 52)                          # список сохранён в воскресенье
        monday_morning, monday_noon = dt.datetime(2026, 10, 5, 11, 0), dt.datetime(2026, 10, 5, 12, 30)
        self.assertEqual(passed({"sale_date": "Oct 5, 9:00am PT"}, saved, monday_morning), "")
        self.assertEqual(passed({"sale_date": "Oct 5, 9:00am PT"}, saved, monday_noon), "")      # день торгов — весь день в окне (сверка)
        self.assertTrue(passed({"sale_date": "Oct 5, 9:00am PT"}, saved, dt.datetime(2026, 10, 6, 0, 5)))   # на следующий день — прошли
        self.assertEqual(passed({"sale_date": "Oct 6, 9:00am PT"}, saved, monday_noon), "")      # завтрашние — остаются
        self.assertTrue(passed({"sale_date": "Ends Mon 10/05 11:00 a.m."}, saved, monday_morning.replace(hour=11, minute=30)))
        self.assertEqual(passed({"sale_date": "Make Offer", "lot_status": "Make Offer"}, saved, monday_noon), "")
        self.assertTrue(passed({"sale_date": "16:48:07"}, saved, monday_noon))                   # ACV: отсчёт от сохранения

    def test_stats_targets(self):
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        from lot_analyzer.popular import is_stats_target
        costs = load_costs(DEFAULT_COSTS_PATH)
        self.assertTrue(is_stats_target({"year": "2023", "make": "Tesla", "model": "Model 3", "trim": "Long Range"}, costs))
        self.assertTrue(is_stats_target({"year": "2014", "make": "Honda", "model": "Civic", "trim": "LX"}, costs))
        self.assertFalse(is_stats_target({"year": "2020", "make": "Tesla", "model": "Model 3", "trim": "Long Range"}, costs))


class PageScriptTest(unittest.TestCase):
    def test_window_script_has_no_syntax_errors(self):
        """Ошибка в скрипте окна гасит всё окно (кнопки аукционов, список) — ловим её до выпуска."""
        import re
        import shutil
        import subprocess
        import tempfile
        from lot_analyzer import app
        node = shutil.which("node")
        if not node:
            self.skipTest("нет node")
        scripts = re.findall(r"<script>(.*?)</script>", app.PAGE, re.S)
        self.assertTrue(scripts)
        for code in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
                handle.write(code)
            result = subprocess.run([node, "--check", handle.name], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


class ExtensionVersionTest(unittest.TestCase):
    def test_window_knows_extension_version(self):
        import json
        from pathlib import Path
        from lot_analyzer import app
        manifest = json.loads((Path(__file__).resolve().parent.parent / "tools" / "kbb_extension" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], app.EXTENSION_VERSION)

    def test_no_announcements_is_not_a_remark(self):
        from lot_analyzer.notes import lot_note
        note = lot_note({"kbb_private_party_usd": "12850", "kbb_date": "2026-10-05", "auction": "CarMax", "auction_notes": "no announcements"})
        self.assertEqual(note, "KBB 12,850$ 10/5/26")


class CarmaxTableWithDateTest(unittest.TestCase):
    def test_new_export_with_date_column(self):
        """CarMax добавил колонку «Date» — файл всё равно итоги торгов (и уходит Claude)."""
        import tempfile
        from pathlib import Path
        from lot_analyzer import results
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "carmax_auction_results_full_10062026.csv"
            path.write_text("Location,Lane,Lot #,Date,Year/Make/Model,VIN,Color,Mileage,Status,Sale Price (USD)\n"
                            "CarMax Chino Auction Center,A,1,10/6/2026,2025 Land Rover Range Rover Velar S,SALYJ2EX1SA392364,Black,20902,Sold,31000\n",
                            encoding="utf-8")
            self.assertTrue(results.is_results_file(path))
            rec = results.read_file(path)[0]
            self.assertEqual((rec["date"], rec["auction"], rec["lot"], rec["make"], rec["price"]),
                             ("2026-10-06", "CarMax Chino", "A/1", "Land Rover", "31000"))


class HybridTest(unittest.TestCase):
    def test_hybrid_detection_and_own_model(self):
        from lot_analyzer.bid import is_hybrid
        from lot_analyzer.normalize import split_model
        for model, trim in [("Civic Hybrid", "Base"), ("Prius", "Two"), ("Accord", "Plug in Hybrid"), ("ES", "300h Base"), ("Insight", "EX"), ("Clarity", "Plug in Hybrid")]:
            self.assertTrue(is_hybrid({"make": "Honda", "model": model, "trim": trim}), model)
        for make, model, trim in [("Honda", "Civic", "LX"), ("Tesla", "Model 3", ""), ("Chevrolet", "Bolt EV", "LT"), ("Lexus", "ES", "350")]:
            self.assertFalse(is_hybrid({"make": make, "model": model, "trim": trim}), model)
        self.assertEqual(split_model("Civic Hybrid Base"), ("Civic Hybrid", "Base"))

    def test_high_miles_hybrid_gets_battery_reserve_and_market_factor(self):
        from lot_analyzer.bid import BidInput, DEFAULT_COSTS_PATH, calculate, expected_market_price, load_costs
        costs = load_costs(DEFAULT_COSTS_PATH)
        costs["market"] = {**(costs.get("market") or {}), "kbb_clean": 0.8}
        costs["hybrid"] = {"high_miles": 130000, "battery_reserve_usd": 750, "market_factor_default": 0.9}
        base = dict(auction="CarMax", kbb_private_party=8000, consider=True)
        plain = calculate(BidInput(**base, miles=135000), costs)
        hybrid = calculate(BidInput(**base, miles=135000, hybrid=True), costs)
        young = calculate(BidInput(**base, miles=60000, hybrid=True), costs)
        # резерв на батарею — только если о ней написано (CarMax примет машину обратно за 7 дней)
        self.assertEqual(plain.max_bid, hybrid.max_bid)
        sick = calculate(BidInput(**base, miles=135000, hybrid=True, defects_text="Check hybrid system light on"), costs)
        self.assertEqual(plain.max_bid - sick.max_bid, 750)
        self.assertEqual(plain.max_bid, young.max_bid)
        costs["hybrid"]["battery_only_if_reported"] = False                  # по-старому: всегда при большом пробеге
        self.assertEqual(plain.max_bid - calculate(BidInput(**base, miles=135000, hybrid=True), costs).max_bid, 750)
        price, note = expected_market_price(BidInput(**base, miles=135000, hybrid=True), costs)
        self.assertAlmostEqual(price, 8000 * round(0.76 * 0.9, 3))      # доля KBB $8–12k (0,76) × гибрид с пробегом 0,9
        self.assertIn("гибрид", note)


class ManheimAllPagesTest(unittest.TestCase):
    def test_listings_from_api_in_any_key_order(self):
        """Закладка собирает Manheim из API: поля объявления могут идти в любом порядке."""
        import json
        from lot_analyzer import manheim
        items = [{"id": f"Simulcast.RAA.{i}", "vin": f"1HGCM82633A00{i:04d}", "source": "Simulcast", "year": 2015} for i in range(3)]
        page = ('<html><body><div id="lot-analyzer-all-pages" style="display:none">'
                + "".join(f'<div class="StockWaveInfo stockwave-vehicle-info">{json.dumps(x)}</div>' for x in items) + "</div></body></html>")
        self.assertEqual([x["vin"] for x in manheim.find_listings(page)], [x["vin"] for x in items])


class TmuTest(unittest.TestCase):
    def test_tmu_is_flagged_not_skipped(self):
        """TMU / Not actual miles — пометка «особое внимание», а не «пропустить»."""
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, assess_history, load_costs
        costs = load_costs(DEFAULT_COSTS_PATH)
        flags = assess_history("Not actual miles, Prior lease", costs)
        self.assertEqual(flags.skip, [])
        self.assertTrue(any("TMU" in n for n in flags.notes))
        self.assertTrue(assess_history("Odometer rollback", costs).skip)


class ManheimLanesTest(unittest.TestCase):
    def test_all_lanes_export(self):
        import tempfile
        from pathlib import Path
        from lot_analyzer import results
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Manheim_California_All_13_Lanes_Auction_Results.csv"
            path.write_text("Lane,Lane Name,Lot,Year/Make/Model,VIN,Color (Ext/Int),CR,Odometer,Engine,Trans,Adj MMR Range,Adj MMR,Result\n"
                            '01,Lane 01 - TRA,97-1,2019 TOYOTA CAMRY LE,4T1B11HK0KU000001,Gray / Gry,4.1,61000,4G,AT,"$15,950 - $17,500","$16,700",Sold $15200\n'
                            '01,Lane 01 - TRA,97-2,2013 HONDA CIVIC LX,19XFB2F50DE000002,Black / Blk,3.2,140000,4G,AT,"$5,700 - $8,450","$7,075","IF Sale $5,500"\n',
                            encoding="utf-8")
            self.assertTrue(results.is_results_file(path))
            a, b = results.read_file(path)
            self.assertEqual((a["auction"], a["outcome"], a["price"], a["mmr"], a["make"]), ("Manheim California", "Sold", "15200", "16700", "Toyota"))
            self.assertEqual((b["outcome"], b["price"]), ("If Sale", "5500"))


class SavedTimeTest(unittest.TestCase):
    def test_copied_old_page_stays_old(self):
        """Скопированный (с новым временем файла) старый список не становится «свежим»: время — из заголовка или имени."""
        import tempfile
        import time
        from pathlib import Path
        from lot_analyzer import app
        with tempfile.TemporaryDirectory() as tmp:
            header = Path(tmp) / "CarMax_Search_page.html"
            header.write_text("<!DOCTYPE html>\n<!-- saved-by: lot_analyzer bookmarklet; version: 2026-10-07.1; saved-at: 2026-10-01T18:00:00.000Z; url: x -->\n<html></html>")
            named = Path(tmp) / "CarMax_Search_2026-10-01_1757.html"
            named.write_text("<html></html>")
            plain = Path(tmp) / "CarMax_Search.html"
            plain.write_text("<html></html>")
            self.assertLess(app.saved_time_from_file(header), time.time() - 86400)
            self.assertLess(app.saved_time_from_file(named), time.time() - 86400)
            self.assertAlmostEqual(app.saved_time_from_file(plain), plain.stat().st_mtime)


class RemovedFavoritesListTest(unittest.TestCase):
    def test_unstarred_car_leaves_main_list(self):
        """Сняли звёздочку на CarMax — машина уходит из общего списка в «☆ Убранные из избранного», окно узнаёт сразу."""
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        app.FAVORITES_PATH.unlink(missing_ok=True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            before = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1").read())
            files_before = urllib.request.urlopen(base + "/api/files").read()
            vin = next(r["vin"] for r in before["rows"] if r.get("vin"))
            self.assertEqual(app.remove_favorites([{"vin": vin}]), 1)
            after = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1").read())
            removed = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&removed=1").read())
            self.assertNotIn(vin, [r["vin"] for r in after["rows"]])
            self.assertEqual([r["vin"] for r in removed["rows"]], [vin])
            self.assertEqual(after["removed_total"], 1)
            self.assertNotEqual(urllib.request.urlopen(base + "/api/files").read(), files_before)   # окно пересчитает сразу
        finally:
            server.shutdown()
            app.FAVORITES_PATH.unlink(missing_ok=True)
            shutil.rmtree(tmp)


class PhotoWaitTest(unittest.TestCase):
    def test_wait_pictures_then_arrived(self):
        from lot_analyzer import photo_wait
        data = {}
        day1, day2 = time.mktime((2026, 10, 22, 14, 0, 0, 0, 0, -1)), time.mktime((2026, 10, 23, 12, 0, 0, 0, 0, -1))
        row = {"vin": "WBAPH5G5XBNM00001", "no_photos": "да"}
        self.assertTrue(photo_wait.update([row], data, now=day1))
        self.assertEqual(row["photo_wait"], "2026-10-22")
        row = {"vin": "WBAPH5G5XBNM00001", "no_photos": ""}
        self.assertTrue(photo_wait.update([row], data, now=day2))
        self.assertEqual((row.get("photo_wait"), row["photo_arrived"]), (None, "2026-10-23"))
        row = {"vin": "WBAPH5G5XBNM00001", "no_photos": ""}
        photo_wait.update([row], data, now=day2 + 8 * 86400)      # через неделю пометка уходит
        self.assertNotIn("photo_arrived", row)


class OwnersTest(unittest.TestCase):
    def test_owners_saved_needed_and_shown(self):
        app.OWNERS_PATH.unlink(missing_ok=True)
        try:
            rows = [{"auction": "CarMax", "vin": "1HGCR2F30FA000001", "group": "popular", "calc_verdict": "МОЖНО до $5,000", "calc_profit_market_usd": "900"},
                    {"auction": "CarMax", "vin": "1HGCR2F30FA000002", "group": "other", "calc_verdict": "ПРОПУСТИТЬ: рама"},
                    {"auction": "Manheim", "vin": "1HGCR2F30FA000003", "group": "popular", "calc_verdict": "МОЖНО"}]
            self.assertEqual(app.owners_needed(rows), ["1HGCR2F30FA000001"])
            self.assertEqual(app.save_owners([{"vin": "1HGCR2F30FA000001", "owners": 3, "note": "Number of Owners 3", "accidents": 1}]), 1)
            self.assertEqual(app.load_owners()["1HGCR2F30FA000001"]["accidents"], 1)
            self.assertEqual(app.save_owners([{"vin": "1HGCR2F30FA000001", "owners": 0, "note": "не нашёл"}]), 0)   # не затирает
            self.assertEqual(app.load_owners()["1HGCR2F30FA000001"]["owners"], 3)
            self.assertEqual(app.owners_needed(rows), [])
            app.OWNERS_SCOPE.update(vins=["1HGCR2F30FA000001", "1HGCR2F30FA000009"], at=time.time())   # список окна
            self.assertEqual(app.owners_needed(rows), ["1HGCR2F30FA000009"])          # известные — пропускаем
        finally:
            app.OWNERS_SCOPE.update(vins=[], at=0.0)
            app.OWNERS_PATH.unlink(missing_ok=True)


class SaleDateFromOlderPageTest(unittest.TestCase):
    def test_newest_page_without_date_takes_it_from_older(self):
        """Свежая страница (watch list) без даты торгов, на вчерашней — «Oct 26»: машина не прячется как «без даты»."""
        from unittest import mock
        vin = "JTDS4RCE7LJ000001"
        old = {"auction": "CarMax", "vin": vin, "year": "2020", "make": "Toyota", "model": "Corolla", "sale_date": "Oct 26, 9:00am PT"}
        new = {**old, "sale_date": ""}
        tmp = Path(tempfile.mkdtemp())
        p_old, p_new = tmp / "CarMax_Search_2026-10-22_2047.html", tmp / "CarMax_Search_2026-10-23_1215.html"
        p_old.write_text("x"), p_new.write_text("x")
        cache = app.PageCache()
        with mock.patch.object(cache, "rows", side_effect=lambda p: [dict(new if p == p_new else old)]):
            (row,) = app._search_rows([p_new, p_old], cache, load_costs(COSTS), "")
        self.assertEqual(row["sale_date"], "Oct 26, 9:00am PT")
        self.assertNotIn("без даты", row.get("passed", ""))
        shutil.rmtree(tmp)


class PrintListNoPicturesTest(unittest.TestCase):
    def test_no_pictures_in_print_list_with_notes(self):
        from lot_analyzer.inspection import render_html
        base = {"auction": "CarMax", "location": "Murrieta, CA", "sale_date": "Oct 26, 9:00am PT", "favorite_known": "1"}
        rows = [dict(base, vin="V1", lot_number="A/1", year="2015", make="Honda", model="Civic", no_photos="да", calc_verdict="НУЖЕН KBB",
                     site_notes="KBB 9,000$ 10/22/26\nправая дверь помята", kbb_private_party_usd="9100", kbb_date="2026-10-25"),
                dict(base, vin="V2", lot_number="A/2", no_photos="да", calc_verdict="ПРОПУСТИТЬ: нет титула"),     # не смотрим
                dict(base, vin="V3", lot_number="A/3", no_photos="да", calc_verdict="МОЖНО", favorite_removed="1"),  # сняли звёздочку
                dict(base, vin="V4", lot_number="A/4", calc_verdict="МОЖНО", favorite="1", my_proxy_usd="5200")]
        page = render_html(rows)
        self.assertIn("data-id='V1'", page)
        self.assertIn("NO PICTURES", page)
        self.assertIn("Мои заметки: правая дверь помята", page)
        self.assertNotIn("Мои заметки: KBB", page)            # строка программы — не «моя»
        self.assertNotIn("data-id='V2'", page)
        self.assertNotIn("data-id='V3'", page)
        self.assertIn("data-id='V4'", page)
        self.assertIn("$5,200", page)                          # моя ставка (MP)


class MyBidsFilterTest(unittest.TestCase):
    def test_only_cars_with_my_bid_by_profit(self):
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        old_bids = app.BIDS_PATH.read_bytes() if app.BIDS_PATH.exists() else None
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            allrows = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1").read())["rows"]
            vins = [r["vin"] for r in allrows if r.get("vin")][:3]
            app.BIDS_PATH.write_text(json.dumps({v: {"usd": 1000 + 500 * i} for i, v in enumerate(vins)}), encoding="utf-8")
            got = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&bids=1&sort=market").read())
            rows = got["rows"]
            had_mp = [r["vin"] for r in allrows if r.get("my_proxy_usd")]     # ставка уже в заметке (MP)
            self.assertEqual(sorted(r["vin"] for r in rows), sorted(set(vins) | set(had_mp)))
            profits = [float(r.get("profit_at_my_bid_usd") or -1e9) for r in rows]
            self.assertEqual(profits, sorted(profits, reverse=True))     # сверху — самая прибыльная при ставке
            lanes = json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&sort=lane").read())["rows"]
            keys = [(app.place_of_row(r), *(r.get("lot_number") or "~/999999").split("/")) for r in lanes if r.get("group") == "popular"]
            keys = [(pl, a.strip(), int(b)) for pl, a, b in keys if b.strip().isdigit()]
            self.assertEqual(keys, sorted(keys))                         # по площадкам; внутри — A/1, A/2 … B/1 …
        finally:
            server.shutdown()
            if old_bids is None:
                app.BIDS_PATH.unlink(missing_ok=True)
            else:
                app.BIDS_PATH.write_bytes(old_bids)
            shutil.rmtree(tmp)


class VoiceNotesTest(unittest.TestCase):
    def test_list_to_phone_and_notes_back(self):
        """«📱 На телефон» кладёт список в закрытый репозиторий; заметки с телефона — в строки и в Notes («Голос: …»)."""
        import base64
        from unittest import mock
        from lot_analyzer import inbox, voice
        from lot_analyzer.notes import lot_note, strip_own
        voice.LOCAL_PATH.unlink(missing_ok=True)
        calls = []
        notes_file = {"notes": {"1hgcr2f30fa000001": {"text": "коробка переключается мягко", "tags": ["дефекта нет", "беру"]}}}

        def fake(method, url, token, body=None):
            calls.append((method, url.split("/contents/")[-1], body))
            if method == "GET" and url.endswith("voice/notes.json"):
                return 200, {"content": base64.b64encode(json.dumps(notes_file).encode()).decode()}
            return (404, {}) if method == "GET" else (201, {})
        rows = [{"auction": "CarMax", "vin": "1HGCR2F30FA000001", "lot_number": "A/5", "place": "CarMax Murrieta", "favorite_known": "1",
                 "favorite": "1", "year": "2015", "make": "Honda", "model": "Accord", "kbb_private_party_usd": "9100", "calc_verdict": "МОЖНО"}]
        with mock.patch.object(inbox, "load_settings", return_value={"repo": "me/inbox", "token": "t"}), \
             mock.patch.object(inbox, "_is_private", return_value=True), mock.patch.object(inbox, "_request", side_effect=fake):
            self.assertEqual(voice.push_list(rows), {"ok": True, "cars": 1})
            sent = json.loads(base64.b64decode(calls[-1][2]["content"]))
            self.assertEqual((calls[-1][1], sent["cars"][0]["lot"], sent["cars"][0]["car"]), ("voice/list.json", "A/5", "2015 Honda Accord"))
            self.assertTrue(voice.pull())
        voice.attach(rows)
        self.assertEqual(rows[0]["voice_notes"], "дефекта нет, беру · коробка переключается мягко")
        self.assertIn("Голос: дефекта нет, беру · коробка переключается мягко", lot_note(rows[0]))
        self.assertEqual(strip_own("мой текст\nГолос: беру"), "мой текст")
        with mock.patch.object(inbox, "load_settings", return_value={"repo": "me/inbox", "token": "t"}), \
             mock.patch.object(inbox, "_is_private", return_value=False):
            self.assertFalse(voice.push_list(rows)["ok"])            # открытый репозиторий — никогда
        voice.LOCAL_PATH.unlink(missing_ok=True)


class NoPicturesNoteTest(unittest.TestCase):
    def test_photo_on_page_beats_old_no_pictures_note(self):
        from lot_analyzer.parsers import empty_row
        from lot_analyzer.sites_text import row_from_carmax_card
        base = {"vin": "1HGCR2F87DA000001", "title": "2013 Honda Accord EX-L", "lane_run": "B/128", "location": "Murrieta, CA",
                "miles": "120000", "announcements": "", "notes": "no pictures", "start": "Oct 26, 9:00am PT"}
        row = empty_row()
        row_from_carmax_card(row, dict(base, photo="https://img2.carmax.com/assets/1/image/1.jpg"))
        self.assertNotEqual(row.get("no_photos"), "да")        # фото появились — заметка устарела
        row = empty_row()
        row_from_carmax_card(row, dict(base, photo=""))
        self.assertEqual(row.get("no_photos"), "да")
        row = empty_row()
        row_from_carmax_card(row, dict(base, photo="x"))       # по странице не видно — верим заметке
        self.assertEqual(row.get("no_photos"), "да")


class CeilingBidTest(unittest.TestCase):
    def test_mp_equals_ceiling_rounded_down(self):
        self.assertEqual(app.ceiling_bid({"calc_max_bid_usd": "8275"}), 8250)
        self.assertEqual(app.ceiling_bid({"calc_max_bid_usd": "3575"}), 3500)
        self.assertEqual(app.ceiling_bid({"calc_max_bid_usd": "1625"}), 1600)
        self.assertEqual(app.ceiling_bid({"calc_max_bid_usd": "14200", "calc_max_bid_if_defect_usd": "11225"}), 11000)   # Major defect
        self.assertIsNone(app.ceiling_bid({"calc_max_bid_usd": ""}))


class SaleDayTest(unittest.TestCase):
    def test_todays_lots_stay_until_end_of_day(self):
        import datetime as dt
        from unittest import mock
        from lot_analyzer import results
        now = dt.datetime(2026, 10, 26, 18, 0)
        row = {"vin": "1HGCR2F87DA000001", "sale_date": "Oct 26, 9:00am PT", "lot_status": "Ended", "_saved": dt.datetime(2026, 10, 26, 8).timestamp()}
        with mock.patch.object(results, "load_history", return_value={}):
            app.mark_passed([row], now)
            self.assertEqual(row["passed"], "")                          # торги сегодня — до конца дня в списке
            self.assertTrue(row["today_done"])
            app.mark_passed([row], dt.datetime(2026, 10, 27, 9, 0))
            self.assertTrue(row["passed"])                               # на следующий день — в прошедших


class NewerPageWinsTest(unittest.TestCase):
    def test_photos_added_today_not_no_photo(self):
        """Вчера фото не было, сегодня появились: фильтр «без фото» не берёт вчерашнюю строку этой машины."""
        from unittest import mock
        vin = "WBAPH5G5XBNM00001"
        old = {"auction": "CarMax", "vin": vin, "year": "2011", "make": "BMW", "model": "328i", "no_photos": "да", "source_file": "old"}
        new = {**old, "no_photos": "", "photo_main_url": "https://img2.carmax.com/x/1.jpg", "source_file": "new"}
        tmp = Path(tempfile.mkdtemp())
        p_old, p_new = tmp / "CarMax_Search_2026-10-22_1408.html", tmp / "CarMax_Search_2026-10-23_1248.html"
        p_old.write_text("x"), p_new.write_text("x")
        cache = app.PageCache()
        with mock.patch.object(cache, "rows", side_effect=lambda p: [dict(new if p == p_new else old)]):
            rows = app._search_rows([p_new, p_old], cache, load_costs(COSTS), "", only_no_photos=True)
        self.assertEqual([r["vin"] for r in rows], [])
        shutil.rmtree(tmp)


class CarmaxNoPhotoTest(unittest.TestCase):
    def test_check_back_for_images_means_no_photos(self):
        from lot_analyzer.sites_text import find_carmax_cards
        card = ('<html><body>carmax<div id="28670552"><button><span>Check back for images</span></button>'
                '<p class="MuiTypography-caption">B/119 • Oxnard, CA</p><button>2014 Chevrolet Sonic LT</button>'
                '<p><span>1G1JC5SH6E4000000</span><button data-testid="copy-vin-button"></button></p><p>98,000 mi</p></div></body></html>')
        cards = find_carmax_cards(card)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["photo"], "")


class KbbFromOwnBaseTest(unittest.TestCase):
    def test_kbb_from_base_by_vin_when_page_is_gone(self):
        """KBB, полученный раньше, подставляется по VIN из своей базы — страницы KBB в «Загрузках» уже нет."""
        import datetime as dt
        from lot_analyzer import analytics, app
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        tmp = Path(tempfile.mkdtemp())
        (tmp / "ADESA_ADESA_2026-09-29_1421.html").write_bytes((FIXTURES / "adesa_civic_lot.html").read_bytes())
        pages = app.find_pages([tmp], 24)
        if not pages:
            self.skipTest("нет образца страницы")
        row = next(r for r in app.PageCache().rows(pages[0]) if r.get("vin"))
        row["kbb_private_party_usd"] = ""
        log = {row["vin"]: {"vin": row["vin"], "date": dt.date.today().isoformat(), "year": row["year"], "make": row["make"], "model": row["model"],
                            "trim": "", "miles": row["odometer_miles"], "kbb": "11111", "mmr": "", "auction": "", "location": "", "remarks": "", "source": "test"}}
        analytics.save_kbb_log(log)
        rows = app.search_rows(pages, app.PageCache(), load_costs(DEFAULT_COSTS_PATH))
        hit = next(r for r in rows if r["vin"] == row["vin"])
        self.assertEqual(hit["kbb_private_party_usd"], "11111")
        self.assertIn("из вашей базы KBB", hit["kbb_entered"])


class PreKbbTest(unittest.TestCase):
    def test_preliminary_kbb_from_similar_in_own_base(self):
        from lot_analyzer import analytics
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        costs = load_costs(DEFAULT_COSTS_PATH)
        log = {f"VIN{i:014d}": {"vin": f"VIN{i:014d}", "date": "2026-10-01", "year": "2016", "make": "Honda", "model": "Civic", "trim": "LX",
                                "miles": "100000", "kbb": "10000", "mmr": "", "auction": "", "location": "", "remarks": "", "source": "t"} for i in range(3)}
        log["TESLA000000000001"] = {**log["VIN00000000000000"], "vin": "TESLA000000000001", "make": "Tesla", "model": "Model X", "kbb": "30000"}
        est = analytics.PreKbb(log, costs)
        civic = est.estimate("Honda", "Civic", 2016, 100000, vin="NEW")
        self.assertAlmostEqual(civic.value, 10000)
        self.assertIn("вашей базе KBB", civic.source)
        self.assertLess(est.estimate("Honda", "Civic", 2016, 150000, vin="NEW").value, 10000)      # больше пробег — дешевле
        self.assertIsNone(est.estimate("Tesla", "Model 3", 2016, 100000, vin="NEW"))             # Model X — не похожая на Model 3


class SkipOrderTest(unittest.TestCase):
    def test_structural_above_no_title_above_branded(self):
        from lot_analyzer.app import verdict_rank
        structural = verdict_rank("ПРОПУСТИТЬ: повреждение рамы / кузова")
        branded = verdict_rank("ПРОПУСТИТЬ: брендированный титул (salvage/rebuilt/lemon…)")
        no_title = verdict_rank("ПРОПУСТИТЬ: повреждение рамы / кузова, нет титула на руках (Title Absent) — продать нельзя")
        self.assertLess(structural, no_title)
        self.assertLess(no_title, branded)                                  # брендированный титул — в самом низу
        self.assertLess(branded, verdict_rank("ПРОДАНА за $5,000 — купить нельзя"))


class PastSalesNoteTest(unittest.TestCase):
    def test_past_sales_go_to_auction_notes(self):
        from lot_analyzer.notes import lot_note, strip_own
        row = {"kbb_private_party_usd": "6610", "kbb_date": "2026-10-05", "auction": "CarMax", "auction_notes": "Prior lease",
               "seen_before": "был на аукционе 9/27/26 CarMax Murrieta — итога нет; был на аукционе 9/28/26 CarMax Murrieta — продана $1,600; "
                              "был на аукционе 10/5/26 CarMax Murrieta — не продана"}
        self.assertEqual(lot_note(row), "KBB 6,610$ 10/5/26\nБыл: 9/28/26 CarMax Murrieta — продана $1,600\nБыл: 10/5/26 CarMax Murrieta — не продана\nCarMax: Prior lease")
        # Без KBB и ставки — тоже пишем, если машина уже была на торгах.
        self.assertEqual(lot_note({"seen_before": "был на аукционе 9/28/26 CarMax Chino — продана $10,250"}), "Был: 9/28/26 CarMax Chino — продана $10,250")
        self.assertEqual(strip_own("мой текст\nБыл: 9/28/26 CarMax Chino — продана $10,250"), "мой текст")


class ReturnedAfterSaleTest(unittest.TestCase):
    def test_car_sold_before_and_back_on_sale(self):
        """Продана 10/5, снова на торгах 10/19 — «вернулась после продажи»; итог самого лота 10/19 — не «раньше»."""
        import datetime as dt
        from lot_analyzer import app, results
        old = results.HISTORY_PATH.read_bytes() if results.HISTORY_PATH.exists() else None
        vin = "19XFC2F50GE000001"
        hist = {}
        results.merge(hist, [
            {"key": f"CarMax Murrieta|2026-10-05|{vin}", "date": "2026-10-05", "auction": "CarMax Murrieta", "lot": "A/1", "vin": vin, "outcome": "Sold", "price": "7000"},
            {"key": f"CarMax Murrieta|2026-10-19|{vin}", "date": "2026-10-19", "auction": "CarMax Murrieta", "lot": "A/117", "vin": vin, "outcome": "Sold", "price": "4500"}])
        results.save_history(hist)
        try:
            saved = dt.datetime(2026, 10, 18, 12).timestamp()
            row = {"vin": vin, "sale_date": "Oct 19, 9:00am PT", "_saved": saved, "auction": "CarMax"}
            undated = {"vin": vin, "sale_date": "", "_saved": dt.datetime(2026, 10, 5, 8).timestamp(), "auction": "CarMax"}
            app.attach_results([row, undated], [], app.PageCache(), {})
            self.assertEqual((row["returned"], row["returned_price"]), ("10/5/26 CarMax Murrieta — продана $7,000", "7000"))
            self.assertEqual(undated["returned"], "")          # сохранена в день своих торгов — свой итог не «раньше»
        finally:
            if old is None:
                results.HISTORY_PATH.unlink(missing_ok=True)
            else:
                results.HISTORY_PATH.write_bytes(old)


class CarmaxRunListPdfTest(unittest.TestCase):
    def test_runlist_pdf_is_ignored(self):
        """«CarMaxList (8).pdf» — печать готового списка с сайта CarMax: ни машин, ни итогов из него не берём.
        Данные выдуманные: настоящие PDF в открытый репозиторий не кладём."""
        from unittest import mock
        from lot_analyzer import app, market
        fake = [market.Result(date="2026-10-10", auction="CarMax", location="Murrieta", lane="A", run="44", year="2008",
                              vehicle="Honda Accord EX", vin="1HGCP36708A000000", miles="194172",
                              announcements="Major Engine Defect", notes="", kbb="", mmr="", est_retail="", my_max="",
                              price="", status="", source="x.pdf")]
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "CarMaxList (8).pdf"
        path.write_bytes(b"%PDF-1.4 test")
        with mock.patch.object(market, "read_results", return_value=fake):
            cache = app.PageCache()
            self.assertEqual(cache.rows(path), [])
            self.assertIsNone(cache.kbb(path))                   # и в базу итогов не идёт
            self.assertEqual(app.find_pages([tmp], 24), [])


class VelocicastExportTest(unittest.TestCase):
    def test_export_csv_read_as_results(self):
        """«velocicast-auction-detailed-….csv»: SOLD / NOSALE, цена, день торгов по времени ставок (Калифорния). Данные выдуманные."""
        from lot_analyzer import results
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "Carmax_auctions_ results_19102026.csv"
        path.write_text("site,laneId,run,finalStatus,finalAmount,highMoney,bidFirstTs,year,make,model,trim,vin,miles,announcement,myNote,myPrebid\n"
                        "CarMax Oceanside,14104,97,SOLD,2750,,2026-10-20T01:10:00Z,2004,Lexus,RX 330,(no trim),JTJHA31U000000001,128341,"
                        "MAJOR ENGINE DEFECT | PRIOR RENTAL,\"KBB 5,140$ 10/16/26\",2800\n"
                        "CarMax Roseville Auction Center,14063,5,NOSALE,0,4600,,2015,Honda,Civic,LX,19XFB2F50FE000002,90000,,,\n", encoding="utf-8")
        self.assertTrue(results.is_results_file(path))
        sold, nosale = results.read_file(path)
        self.assertEqual((sold["date"], sold["auction"], sold["outcome"], sold["price"], sold["kbb"]), ("2026-10-19", "CarMax Oceanside", "Sold", "2750", "5140"))
        self.assertIn("Major engine defect", sold["remarks"])
        self.assertIn("ваша представка $2,800", sold["remarks"])
        self.assertEqual((nosale["auction"], nosale["outcome"], nosale["price"], nosale["date"]), ("CarMax Roseville", "No Sale", "", "2026-10-19"))
        self.assertIn("высшая ставка $4,600", nosale["remarks"])


class CarmaxRuTableTest(unittest.TestCase):
    def test_russian_headers_table(self):
        """«Carmax_results_10202026.csv» с русскими колонками: продана / не продана / не торговалась (Pending). Данные выдуманные."""
        from lot_analyzer import results
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "Carmax_results_10202026.csv"
        path.write_text('"Аукцион","Лейн","Лот","Год","Марка","Модель","Полное наименование","VIN","Цвет","Пробег (миль)","Пробег число",'
                        '"Статус","Продана/Не продана","Цена продажи","Цена число","Покупатель","Бейдж покупателя"\n'
                        '"CarMax Chino Auction Center","A","1","2014","Volkswagen","Jetta TDI","2014 Volkswagen Jetta TDI","3VWLL7AJ1EM000001","Silver","115,358","115358","Sold","Продана","$1,600","1600","",""\n'
                        '"CarMax Fremont","A","2","2015","Honda","Civic LX","2015 Honda Civic LX","19XFB2F50FE000002","Black","90,000","90000","Pending","Не торговалась","","","",""\n',
                        encoding="utf-8")
        self.assertTrue(results.is_results_file(path))
        sold, pending = results.read_file(path)
        self.assertEqual((sold["date"], sold["auction"], sold["lot"], sold["outcome"], sold["price"], sold["miles"]),
                         ("2026-10-20", "CarMax Chino", "A/1", "Sold", "1600", "115358"))
        self.assertEqual((pending["outcome"], pending["price"]), ("нет итога", ""))


class KbbLearningTest(unittest.TestCase):
    def test_prelim_then_real_kbb_is_a_lesson(self):
        """Прикидка $10,000 запомнена; пришёл настоящий KBB $9,000 — «прикидка была ≈ $10,000 (+11%)», поправка ×0.9."""
        from lot_analyzer import kbb_learning
        data = {"prelim": {}, "learned": {}}
        cars = [(f"1HGCR2F3XFA00000{i}", 10000, 9000) for i in range(5)]
        for vin, est, _ in cars:
            self.assertTrue(kbb_learning.update([{"vin": vin, "make": "Honda", "model": "Accord", "kbb_estimate_usd": str(est)}], data))
        self.assertEqual(len(data["prelim"]), 5)
        row = {}
        for vin, _, real in cars:
            row = {"vin": vin, "make": "Honda", "model": "Accord", "kbb_private_party_usd": str(real)}
            kbb_learning.update([row], data)
        self.assertEqual((row["kbb_prelim_usd"], row["kbb_prelim_pct"]), ("10000", "+11"))
        self.assertEqual((len(data["prelim"]), len(data["learned"])), (0, 5))
        table = kbb_learning.factors(data["learned"])
        self.assertAlmostEqual(table["*"][0], 0.9)
        factor, note = kbb_learning.correction(table, "Honda", "Accord EX")
        self.assertAlmostEqual(factor, 0.9)
        self.assertIn("этой модели", note)
        self.assertEqual(kbb_learning.summary(data["learned"]), {"n": 5, "bias": 11, "abs": 11, "factor": 0.9})


class CarmaxSaleResultsTest(unittest.TestCase):
    def test_sale_lane_run_finalbid_format(self):
        """«carmax-velocicast-results-10262026.csv»: Sale, Lane, Run, VIN, Status, FinalBid … Данные выдуманные."""
        from lot_analyzer import results
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "carmax-velocicast-results-10262026.csv"
        path.write_text("Sale,Lane,EventID,SaleStatus,SaleTime,Run,ItemID,VIN,Stock,Year,Make,Model,Trim,Miles,OdoUnits,Announcements,Status,FinalBid,WinnerBadge\n"
                        "CarMax Murrieta,B,14141,FINISHED,12:00PM EDT,128,1,1HGCR2F87DA000001,7031,2013,Honda,Accord,EX-L,122962,M,PRIOR LEASE; MAJOR ENGINE DEFECT,SOLD,6400,600\n"
                        "CarMax Murrieta,B,14141,FINISHED,12:00PM EDT,129,2,1HGCR2F87DA000002,7032,2014,Honda,Civic,LX,90000,M,,NOSALE,4100,\n",
                        encoding="utf-8")
        self.assertTrue(results.is_results_file(path))
        sold, nosale = results.read_file(path)
        self.assertEqual((sold["date"], sold["auction"], sold["lot"], sold["outcome"], sold["price"]), ("2026-10-26", "CarMax Murrieta", "B/128", "Sold", "6400"))
        self.assertIn("Major engine defect", sold["remarks"])
        self.assertEqual((nosale["outcome"], nosale["price"]), ("No Sale", ""))
        path.write_text("Sale,Date,Lane,Run,VIN,Year,Make,Model,Miles,Announcements,Status,FinalBid,HighBid,MyBid\n"
                        "CarMax Oceanside,10/27/2026,A,5,1HGCR2F87DA000003,2015,Honda,Civic,90000,,NOSALE,0,4100,3900\n", encoding="utf-8")
        (rec,) = results.read_file(path)
        self.assertEqual((rec["date"], rec["lot"]), ("2026-10-27", "A/5"))
        self.assertIn("высшая ставка $4,100", rec["remarks"])
        self.assertIn("ваша ставка $3,900", rec["remarks"])
        path.write_text("Sale,Date,Lane,Run,VIN,Status,FinalBid\nCarMax Chino,10/27/2026,A,7,1HGCR2F87DA000004,NOTRUN,0\n", encoding="utf-8")
        self.assertEqual(results.read_file(path)[0]["outcome"], "нет итога")      # не выставлялась


class KbbMilesCapTest(unittest.TestCase):
    def test_low_miles_not_extrapolated(self):
        """Corolla 2022 с 14 тыс. миль по похожим со 100 тыс.: не ×2, а не больше ×1.6."""
        from lot_analyzer.kbb import Comp, KbbEstimator
        est = KbbEstimator([], {})
        value = est._adjust(Comp("Toyota", "Corolla", 2022, 100000, 15000, ""), 2022, 14000)
        self.assertLessEqual(value, 15000 * 1.6 + 1)
        self.assertAlmostEqual(est._adjust(Comp("Toyota", "Corolla", 2022, 100000, 15000, ""), 2022, 100000), 15000)


class ReviewTest(unittest.TestCase):
    def test_forecast_frozen_and_compared_with_results(self):
        import datetime as dt
        from lot_analyzer import review
        review.FORECASTS_PATH.unlink(missing_ok=True)
        row = {"vin": "1HGCM82633A000001", "auction": "CarMax", "location": "Oceanside, CA", "lot_number": "A/1", "year": "2014",
               "make": "Honda", "model": "Accord", "sale_date": "Oct 5, 9:00am PT", "_saved": dt.datetime(2026, 10, 4, 12).timestamp(),
               "kbb_private_party_usd": "10000", "market_estimate_usd": "8000", "calc_max_bid_usd": "8500", "calc_profit_market_usd": "1000",
               "calc_verdict": "МОЖНО до $8,500; …", "my_proxy_usd": "8200"}
        self.assertTrue(review.remember([row], now=dt.datetime(2026, 10, 4, 20)))
        self.assertFalse(review.remember([{**row, "market_estimate_usd": "9999"}], now=dt.datetime(2026, 10, 6, 9)))   # после торгов — заморожен
        history = {"k": {"vin": row["vin"], "date": "2026-10-05", "auction": "CarMax Oceanside", "outcome": "Sold", "price": "7600"}}
        (block,) = review.compare(review.load(), history)
        self.assertEqual((block["place"], block["day"], block["sold"]), ("CarMax Oceanside", "2026-10-05", 1))
        self.assertAlmostEqual(block["err_median"], 0.05)
        (f, r, profit, _), = block["could"]
        self.assertEqual(profit, 1400)                          # 1000 + (8000 − 7600)
        (_, _, enough, _), = block["bids"]
        self.assertTrue(enough)
        self.assertIn("Разбор торгов", review.render(history))


class CarmaxSiteCsvTest(unittest.TestCase):
    def test_auction_site_export(self):
        from lot_analyzer import results
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "carmax_auction_results_Oceanside__Murietta_10122026.csv"
        path.write_text('Auction_Site,Lane,Lot,Year,Make,Model,Mileage,Status,Price,VIN\n'
                        '"Murrieta","A","1","2021","Nissan","Sentra S","49,162","Sold","$8,200","3N1AB8BV9MY000001"\n'
                        '"Murietta","B","7","2015","Honda","Civic LX","90,000","Sold (You Win)","$6,100","19XFB2F50FE000002"\n', encoding="utf-8")
        self.assertTrue(results.is_results_file(path))
        a, b = results.read_file(path)
        self.assertEqual((a["auction"], a["date"], a["lot"], a["price"]), ("CarMax Murrieta", "2026-10-12", "A/1", "8200"))
        self.assertEqual((b["auction"], b["outcome"], b["remarks"]), ("CarMax Murrieta", "Sold", "купили вы"))


class ManheimSwitchTest(unittest.TestCase):
    def test_manheim_off_by_default_and_not_computed(self):
        """01.12: «Аукцион Manheim для ежедневной работы не нужен» — по умолчанию его файлы не считаются (быстрее), по VIN — всегда."""
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        shutil.copy(FIXTURES / "manheim_search_list.html", tmp / "Manheim_Search_Results_2026-09-29_1425.html")
        (tmp / "Export (5).csv").write_text("Inventory,Vin,Year,Make,Model,Trim,Odometer Value,MMR,Condition Report Grade,Auction House,Pickup Location,Starts At,Lane,Run\n"
                                            "Simulcast,5TDKK3DC0BS086142,2011,Toyota,Sienna,LE,120000,6000,3.1,Manheim Riverside,CA - Manheim Riverside,2026-12-01T16:30:00Z,12,40\n",
                                            encoding="utf-8")
        pages = app.find_pages([tmp], 24 * 3650)
        self.assertEqual(sum(app.is_manheim_lots(p) for p in pages), 2)
        with mock.patch.object(app, "LIST_SETTINGS_PATH", tmp / "no_settings.json"):
            app._LIST_SETTINGS.clear()
            self.assertFalse(app.manheim_on())                                  # нет настройки — выключен
            self.assertEqual([p.name for p in app.list_pages(pages)], ["CarMax_Member_Dashboard_2026-09-29_1430.html"])
            rows = app.search_rows(pages, app.PageCache(), load_costs(COSTS), "")
            self.assertTrue(rows)
            self.assertNotIn("Manheim", {r["auction"] for r in rows})
            app.set_manheim(True)
            self.assertTrue(app.manheim_on())
            self.assertIn("Manheim", {r["auction"] for r in app.search_rows(pages, app.PageCache(), load_costs(COSTS), "")})
            app.set_manheim(False)
            self.assertFalse(app.manheim_on())
        app._LIST_SETTINGS.clear()
        shutil.rmtree(tmp)


class WatchRefreshTest(unittest.TestCase):
    def test_new_file_does_not_cancel_list(self):
        """30.11: KBB-автопилот сохранял файл каждые 2–3 с, пересчёт длился ~6 с — каждый новый файл отменял его, список не приходил."""
        self.assertIn("async function refresh(watch){if(watch===true&&refreshCtl){refreshAgain=true;return}", app.PAGE)
        self.assertIn("if(t!==seenFiles){seenFiles=t;refresh(true)}", app.PAGE)
        self.assertIn("if(refreshAgain){refreshAgain=false;setTimeout(()=>refresh(true),300)}", app.PAGE)


class ManheimExportListTest(unittest.TestCase):
    def test_export_rows_do_not_flood_list(self):
        """30.11: выгрузки Manheim (10 тыс. строк) заняли весь список — теперь только по площадке, галочке или VIN."""
        carmax = {"auction": "CarMax", "place": "CarMax Chino", "vin": "1HGCR2F30FA000101"}
        export = {"auction": "Manheim", "place": "Manheim Riverside", "vin": "5TDKK3DC0BS086142", "from_export": "1"}
        mine = {**export, "vin": "5TDKK3DC0BS086143", "my_proxy_usd": "5000"}           # ваша ставка — видна всегда
        rows = [carmax, export, mine]
        shown, places = app.by_place([dict(r) for r in rows], {})
        self.assertEqual([r["vin"] for r in shown], [carmax["vin"], mine["vin"]])
        self.assertEqual(dict(places), {"CarMax Chino": 1, "Manheim Riverside": 2})     # кнопка площадки Manheim осталась
        self.assertEqual(len(app.by_place([dict(r) for r in rows], {"place": "Manheim Riverside"})[0]), 2)
        self.assertEqual(len(app.by_place([dict(r) for r in rows], {"mhcsv": "1"})[0]), 3)
        self.assertEqual(app.export_places([carmax, export]), {"Manheim Riverside"})
        self.assertFalse(app.export_places([carmax, export, mine]))
        car = {**export, "year": "2015", "make": "Toyota", "model": "Sienna", "odometer_miles": "90000", "kbb_private_party_usd": "9000",
               "kbb_entered": "автопилот", "popular": "1"}
        self.assertFalse(app.kbb_week_pool(car))
        self.assertFalse(app.carfax_auto_pool(car))
        self.assertTrue(app.carfax_auto_pool({**car, "from_export": ""}))

    def test_export_csv_rows_marked(self):
        from lot_analyzer import manheim_csv
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "Export (5).csv"
        path.write_text("Inventory,Vin,Year,Make,Model,Trim,Odometer Value,MMR,Condition Report Grade,Seller Name,Auction House,Pickup Location,Starts At,Lane,Run\n"
                        "Simulcast,5TDKK3DC0BS086142,2011,Toyota,Sienna,LE,120000,6000,3.1,Dealer,Manheim Riverside,CA - Manheim Riverside,2026-12-01T16:30:00Z,12,40\n",
                        encoding="utf-8")
        rows = manheim_csv.read_export(path)
        self.assertEqual(rows[0]["from_export"], "1")
        shutil.rmtree(tmp)


class VanishingFileTest(unittest.TestCase):
    def test_file_renamed_while_reading_downloads(self):
        """30.11: «Export (5).csv» переименовали, пока программа читала «Загрузки», — окно падало (FileNotFoundError)."""
        tmp = Path(tempfile.mkdtemp())
        page = tmp / "CarMax_Member_Dashboard_2026-11-30_1117.html"
        shutil.copy(FIXTURES / "carmax_watchlist.html", page)
        ghost = tmp / "Export (5).csv"
        real_iter, real_is_file = Path.iterdir, Path.is_file
        with mock.patch.object(Path, "iterdir", lambda self: iter(list(real_iter(self)) + ([ghost] if self == tmp else []))), \
                mock.patch.object(Path, "is_file", lambda self: True if self == ghost else real_is_file(self)):
            found = app.find_pages([tmp], 24 * 365)
        self.assertEqual([p.name for p in found], [page.name])
        self.assertEqual((app.saved_time(ghost), app.saved_time_from_file(ghost)), (0.0, 0.0))
        cache = app.PageCache()
        self.assertTrue(cache.rows(page))
        moved = tmp / "renamed.html"
        page.rename(moved)
        self.assertTrue(cache.rows(page))                 # прежний разбор, а не ошибка
        self.assertEqual(app.PageCache().rows(page), [])
        shutil.rmtree(tmp)


class FavoritesTest(unittest.TestCase):
    def test_star_on_carmax_adds_car_and_asks_kbb(self):
        from lot_analyzer import app
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        app.FAVORITES_PATH.unlink(missing_ok=True)
        costs = load_costs(DEFAULT_COSTS_PATH)
        answer = app.add_favorites([{"vin": "1HGCR2F35FA000001", "title": "2015 Honda Accord LX", "miles": "120,500",
                                     "lane_run": "A/5", "location": "Murrieta, CA", "stock": "123456", "start": "Oct 20, 9:00am PT"},
                                    {"vin": "1HGCR2F35FA000002", "title": "2015 Honda Accord LX", "miles": "120,500", "notes": "KBB 9,100$ 10/14/26"}], costs)
        self.assertEqual((answer["added"], answer["need_kbb"]), (2, 1))           # у второй KBB уже в заметке
        self.assertIn("kbb.com/honda/accord/2015", answer["url"])
        rows = {r["vin"]: r for r in app.favorite_rows(set())}
        self.assertEqual(rows["1HGCR2F35FA000001"]["lot_number"], "A/5")
        self.assertEqual(rows["1HGCR2F35FA000002"]["kbb_private_party_usd"], "9100")
        app.FAVORITES_PATH.unlink(missing_ok=True)

    def test_star_removed_drops_car_from_print_list_and_notes(self):
        """Сняли звёздочку на CarMax — машины нет в списке на печать и заметку ей не пишем; поставили снова — вернулась."""
        from lot_analyzer import app
        from lot_analyzer.inspection import inspection_rows
        app.FAVORITES_PATH.unlink(missing_ok=True)
        vin = "1HGCR2F35FA000003"
        row = {"auction": "CarMax", "vin": vin, "carmax_favorite": "1", "site_notes": "KBB 9,100$ 10/14/26"}
        page_time = time.time() - 3600
        app.set_favorite(row, page_time, None)
        self.assertEqual((row["favorite"], row["favorite_known"]), ("1", "1"))
        self.assertEqual(len(inspection_rows([row])), 1)
        self.assertEqual(app.remove_favorites([{"vin": vin}]), 1)
        row = {"auction": "CarMax", "vin": vin, "carmax_favorite": "1", "site_notes": "KBB 9,100$ 10/14/26"}
        app.set_favorite(row, page_time, app.load_favorites()[vin])      # щелчок свежее страницы
        self.assertEqual((row["favorite"], row.get("favorite_removed")), ("", "1"))
        self.assertEqual(inspection_rows([row]), [])
        self.assertFalse(app.favorite_rows(set()))
        # страница, сохранённая после щелчка, со звёздочкой — снова в избранном
        row = {"auction": "CarMax", "vin": vin, "carmax_favorite": "1"}
        app.set_favorite(row, time.time() + 5, app.load_favorites()[vin])
        self.assertEqual(row["favorite"], "1")
        # заметка есть, а звёздочки на странице нет — убрали сами
        row = {"auction": "CarMax", "vin": "1HGCR2F35FA000004", "carmax_favorite": "0", "site_notes": "KBB 5,000$"}
        app.set_favorite(row, page_time, None)
        self.assertEqual(row.get("favorite_removed"), "1")
        app.FAVORITES_PATH.unlink(missing_ok=True)

    def test_star_state_read_from_saved_carmax_card(self):
        from bs4 import BeautifulSoup
        from lot_analyzer.sites_text import _carmax_star
        on = BeautifulSoup('<div id="70139392"><button data-click-event="FavoriteRemove" data-vehicle-id="70139392"></button></div>', "lxml").div
        off = BeautifulSoup('<div id="70139393"><button data-click-event="FavoriteAdd" data-vehicle-id="70139393"></button></div>', "lxml").div
        self.assertEqual((_carmax_star(on), _carmax_star(off), _carmax_star(BeautifulSoup("<div></div>", "lxml").div)), ("1", "0", ""))


class TidyDownloadsTest(unittest.TestCase):
    def test_moves_program_files_into_own_folder(self):
        import os
        import tempfile
        from lot_analyzer import app
        with tempfile.TemporaryDirectory() as tmp:
            downloads = Path(tmp)
            archive = downloads / app.ARCHIVE_NAME
            (downloads / "KBB_2014_honda_civic_19XFB2F90EE245529.html").write_text("<html>kbb</html>")
            (downloads / "CarMax_Search_2026-10-30_0702.html").write_text("<html>cm</html>")
            os.utime(downloads / "CarMax_Search_2026-10-30_0702.html", (1700000000, 1700000000))
            (downloads / "Kelley Blue Book Civic.html").write_text("<html>kbb</html>")
            (downloads / "Kelley Blue Book Civic_files").mkdir()
            (downloads / "Kelley Blue Book Civic_files" / "a.js").write_text("x")
            (downloads / "carmax-results-Multi-10272026.csv").write_text("Sale\n")      # итоги — ваш файл, остаётся
            (downloads / "letter.pdf").write_text("x")
            archive.mkdir()
            (archive / "KBB_2014_honda_civic_19XFB2F90EE245529.html").write_text("<html>old</html>")
            self.assertEqual(app.tidy_downloads(downloads, archive), 3)
            self.assertEqual(sorted(p.name for p in downloads.iterdir()), ["Lot Analyzer", "carmax-results-Multi-10272026.csv", "letter.pdf"])
            self.assertTrue((archive / "KBB_2014_honda_civic_19XFB2F90EE245529 (1).html").exists())
            self.assertEqual(int((archive / "CarMax_Search_2026-10-30_0702.html").stat().st_mtime), 1700000000)
            self.assertTrue((archive / "Kelley Blue Book Civic_files" / "a.js").exists())
            self.assertEqual(app.tidy_downloads(downloads, archive), 0)


class SalesPreKbbTest(unittest.TestCase):
    def test_no_similar_kbb_uses_carmax_sales(self):
        from lot_analyzer import analytics
        from lot_analyzer.bid import DEFAULT_COSTS_PATH, load_costs
        history = {}
        for i, (price, remarks) in enumerate([(8000, ""), (8400, "Prior lease"), (7600, ""), (2000, "Major engine defect"), (8200, "")]):
            history[str(i)] = {"auction": "CarMax Murrieta", "outcome": "Sold", "price": str(price), "year": "2016", "make": "Acura",
                               "model": "MDX Base", "miles": "120000", "vin": f"VIN{i}", "remarks": remarks, "kbb": ""}
        pre = analytics.PreKbb({}, load_costs(DEFAULT_COSTS_PATH), {}, history)
        est = pre.estimate("Acura", "MDX Tech", 2016, 120000)
        self.assertIsNotNone(est)
        self.assertIn("по продажам CarMax", est.source)
        self.assertAlmostEqual(est.value, 8100 / 0.79 * analytics.SALES_FACTOR_DEFAULT, delta=300)   # дефектная за $2000 не в счёт
        self.assertIsNone(pre.estimate("Acura", "TLX", 2016, 120000))


class RejectAndNotesTest(unittest.TestCase):
    def test_reject_note_and_auto_kbb(self):
        import tempfile
        from unittest import mock
        from lot_analyzer import app, inspection, voice
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(app, "REJECTED_PATH", Path(tmp) / "rejected.json"), mock.patch.object(voice, "WINDOW_PATH", Path(tmp) / "w.json"), \
                    mock.patch.object(voice, "LOCAL_PATH", Path(tmp) / "v.json"):
                self.assertTrue(app.set_rejected("abc123", True, "2016 Toyota Corolla"))
                self.assertIn("ABC123", app.load_rejected())
                voice.save_window_note("ABC123", "  ржавчина   на пороге ")
                rows = [{"vin": "ABC123"}]
                voice.attach(rows)
                self.assertEqual(rows[0]["voice_notes"], "ржавчина на пороге")
                voice.save_window_note("ABC123", "")
                self.assertEqual(voice.load_window(), {})
                app.set_rejected("ABC123", False)
                self.assertEqual(app.load_rejected(), {})
        self.assertFalse(inspection.wanted({"rejected": "2026-10-30", "no_photos": "да", "favorite": "1"}))
        car = {"popular": "да", "no_photos": "да", "vin": "V1", "year": "2016", "make": "Toyota", "model": "Corolla", "odometer_miles": "100000"}
        costs = {}
        self.assertEqual([c["vin"] for c in app.auto_kbb_cars([car, {**car, "vin": "V2", "kbb_private_party_usd": "9000"},
                                                               {**car, "vin": "V3", "rejected": "1"}, {**car, "vin": "V4", "no_photos": ""}], costs)], ["V1"])


class InspectionRuleTest(unittest.TestCase):
    def test_who_goes_to_the_print_list(self):
        from lot_analyzer.inspection import wanted
        base = {"auction": "CarMax", "favorite_known": "1", "calc_verdict": "МОЖНО: до $5,000"}
        self.assertFalse(wanted({**base, "no_photos": "да"}))                                     # без фото, не популярная
        self.assertTrue(wanted({**base, "no_photos": "да", "popular": "да"}))
        self.assertFalse(wanted({**base, "no_photos": "да", "popular": "да", "calc_verdict": "НЕВЫГОДНО"}))
        self.assertTrue(wanted({**base, "kbb_private_party_usd": "9000"}))                         # просчитана — в списке
        self.assertFalse(wanted({**base, "kbb_private_party_usd": "9000", "kbb_from_window_field": "1"}))
        self.assertTrue(wanted({**base, "my_proxy_usd": "5000"}))                                  # ставка — в списке
        self.assertTrue(wanted({**base, "my_proxy_usd": "5000", "rejected": "1", "favorite_removed": "1", "calc_verdict": "ПРОПУСТИТЬ"}))
        self.assertFalse(wanted({**base, "kbb_private_party_usd": "9000", "rejected": "2026-10-31"}))
        self.assertFalse(wanted({**base, "kbb_private_party_usd": "9000", "favorite_removed": "1"}))
        self.assertTrue(wanted({**base, "favorite": "1"}))
        self.assertFalse(wanted(base))


class GoalBidTest(unittest.TestCase):
    def test_goal_bid_under_ceiling(self):
        from lot_analyzer import app
        costs = {"profit_tiers": [[9999999, 0.10]], "profit_goal_pct": 0.15}
        rows = [{"calc_max_bid_usd": "6000", "sale_estimate_usd": "10000"}, {"calc_max_bid_usd": "", "sale_estimate_usd": "9000"}]
        app.goal_bids(rows, costs)
        self.assertEqual(rows[0]["calc_bid_goal_usd"], "5500")          # 6000 − 5% × 10000, шаг $250
        self.assertEqual(rows[0]["calc_goal_pct"], "15%")
        self.assertNotIn("calc_bid_goal_usd", rows[1])


class SiteNotesTest(unittest.TestCase):
    def test_live_carmax_notes_saved(self):
        import tempfile
        from unittest import mock
        from lot_analyzer import app
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(app, "SITE_NOTES_PATH", Path(tmp) / "s.json"):
            vin = "1HGCM82633A004352"
            self.assertEqual(app.save_site_notes([{"vin": vin.lower(), "text": "сколы на капоте\nKBB 9,000$ 10/30/26"}, {"vin": "bad", "text": "x"}]), 1)
            self.assertEqual(app.save_site_notes([{"vin": vin, "text": "сколы на капоте\nKBB 9,000$ 10/30/26"}]), 0)
            self.assertIn("сколы", app.load_site_notes()[vin]["text"])


class LotPhotosTest(unittest.TestCase):
    def test_lot_page_photos_beat_older_search_page(self):
        import tempfile
        from unittest import mock
        from lot_analyzer import app
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(app, "PHOTOS_PATH", Path(tmp) / "p.json"):
            self.assertEqual(app.save_photos([{"stock": "70330000", "vin": "jtnkarjexgj521246", "count": 24, "photo": "https://img2.carmax.com/assets/70330000/image/1.jpg"},
                                              {"stock": "x", "count": 3}]), 1)
            photos = app.load_photos()
        row = {"vin": "JTNKARJEXGJ521246", "lot_url": "https://www.carmaxauctions.com/vehicledetail/70330000", "no_photos": "да",
               "photo_main_url": "", "_saved": time.time() - 3600}
        app.apply_lot_photos(row, photos)
        self.assertEqual((row["no_photos"], row["photo_count"]), ("", "24"))
        self.assertIn("70330000", row["photo_main_url"])
        newer = {"vin": "JTNKARJEXGJ521246", "lot_url": "https://www.carmaxauctions.com/vehicledetail/70330000", "no_photos": "да", "_saved": time.time() + 60}
        app.apply_lot_photos(newer, photos)                       # страница поиска свежее карточки — решает она
        self.assertEqual(newer["no_photos"], "да")

    def test_photos_needed(self):
        import tempfile
        from unittest import mock
        from lot_analyzer import app
        base = {"auction": "CarMax", "no_photos": "да", "lot_url": "https://www.carmaxauctions.com/vehicledetail/1"}
        rows = [dict(base, vin="A"), dict(base, vin="B", lot_url=".../vehicledetail/2", my_proxy_usd="5000"),
                dict(base, vin="C", lot_url=".../vehicledetail/3", no_photos=""), dict(base, vin="D", lot_url=".../vehicledetail/4", passed="торги прошли"),
                dict(base, vin="E", lot_url=".../vehicledetail/5")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(app, "PHOTOS_PATH", Path(tmp) / "p.json"):
            app.save_photos([{"stock": "5", "count": 0}])                   # проверена только что — не снова
            self.assertEqual([c["stock"] for c in app.photos_needed(rows)], ["2", "1"])     # сначала со ставкой


class CarfaxTest(unittest.TestCase):
    REPORT = ("CARFAX Vehicle History Report 2014 HONDA ACCORD LX VIN: 1HGCR2F31EA090990\n"
              "2 Previous owners. Accident reported. 14 Service history records. Last reported odometer reading: 159,841\n"
              "Owner 1 Purchased: 2014 Type: Personal Vehicle Owned in: Ohio\nOwner 2 Owned in: California Lease vehicle\n"
              "Accident reported: Damage Severity: Moderate Point of Impact: Front Airbags deployed\n"
              "No indication of an odometer rollback. No title problems reported. " + "x" * 600)

    # Как в настоящем отчёте Carfax (vin-reports-pro.com): перечни титулов с «No Problem», справочник со штатами в конце.
    CLEAN = ("CARFAX Vehicle History Report for this 2013 HONDA CR-V EX-L: 5J6RM3H77DL016886\nNo Accidents or Damage Reported to CARFAX\n"
             "carfax value\n$11,480\n32\n Service History Records\nCARFAX 1-Owner Vehicle\nPersonal Vehicle\nLast Owned in California\n"
             "Total Loss\nNo total loss reported to CARFAX.\nStructural Damage\nNo structural damage reported to CARFAX.\n"
             "Airbag Deployment\nNo airbag deployment reported to CARFAX.\nOdometer Check\nNo indication of an odometer rollback.\n"
             "Accident / Damage\nNo accidents or damage reported to CARFAX.\nTitle History\nDamage Brands\n"
             "Salvage | Junk | Rebuilt | Fire | Flood | Hail | Lemon\nGuaranteed\nNo Problem\nOdometer Brands\n"
             "Not Actual Mileage | Exceeds Mechanical Limits\nGuaranteed\nNo Problem\nGuaranteed\n - \nNone of these title problems\n"
             "Ownership History\nOwner 1\nOwned in the following states/provinces\nCalifornia\nEstimated miles driven per year\n"
             "Last reported odometer reading\n151,503\n" + "x" * 600 + "\nFull Glossary\nrequired in the following states: Maine, Massachusetts, Ohio")

    def test_real_report_layout(self):
        from lot_analyzer import carfax
        s = carfax.parse(self.CLEAN)
        self.assertEqual(carfax.line(s), "1 owner · No accidents · owned in California · 32 service records")
        self.assertEqual(carfax.flags(s), [])
        self.assertEqual(s["last_miles"], 151503)
        bad = carfax.parse(self.CLEAN.replace("Lemon\nGuaranteed\nNo Problem", "Lemon\nGuaranteed\nProblem Reported")
                           .replace("Personal Vehicle", "Personal Vehicle\n05/01/2020 Salvage title issued"))
        self.assertEqual(bad["title"], ["salvage"])

    def test_parse_and_attach(self):
        import tempfile
        from unittest import mock
        from lot_analyzer import carfax, notes
        s = carfax.parse(self.REPORT)
        self.assertEqual((s["owners"], s["accidents"], s["severity"], s["impact"]), (2, 1, ["среднее"], ["спереди"]))
        self.assertEqual(s["salt"], ["Ohio"])
        self.assertFalse(s["rollback"])
        self.assertEqual(s["title"], [])
        self.assertIn("severe accident", carfax.flags(s))                            # подушки сработали
        clean = carfax.parse("CARFAX 1-Owner. No accidents or damage reported to CARFAX. Owned in: California. Personal vehicle." + "x" * 600)
        self.assertEqual(carfax.line(clean), "1 owner · No accidents · owned in California")
        self.assertEqual(carfax.flags(clean), [])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(carfax, "PATH", Path(tmp) / "c.json"):
            self.assertIsNone(carfax.save("bad", "u", self.REPORT))
            carfax.save("1hgcr2f31ea090990", "https://www.vin-reports-pro.com/share/abc", self.REPORT)
            rows = [{"vin": "1HGCR2F31EA090990", "auction": "CarMax"}]
            carfax.attach(rows)
        self.assertTrue(rows[0]["carfax"].startswith("2 owners"))
        self.assertEqual(rows[0]["carfax_url"], "https://www.vin-reports-pro.com/share/abc")
        self.assertIn("Carfax: 2 owners", notes.lot_note(rows[0]))


class AuctionLoggerTest(unittest.TestCase):
    """Итоги записи аукциона (навык velocicast-auction-logger): CSV «auction_all_…» и Excel «auction_results_…»."""

    HEAD = ["Аукцион", "Штат", "Лейн", "Лот #", "Год", "Марка / модель", "VIN", "Цвет", "Пробег, mi", "Строка", "Результат", "Цена продажи",
            "Бейдж покупателя", "Покупатель", "Примечание", "2-й участник (андербиддер)", "Ставка андербиддера", "Макс. ставка дилера", "Кол-во дилеров"]
    ROWS = [["CarMax Chino Auction Center", "CA", "A", "12", "2016", "Mazda CX-5 Touring", "JM3KE2CY0G0000001", "Blue", "98000", "ИТОГ", "Продано", "8250",
             "138", "ROMCAR", "", "AUTOANTS LLC", "8000", "8250", "4"],
            ["CarMax Chino Auction Center", "CA", "A", "12", "2016", "Mazda CX-5 Touring", "JM3KE2CY0G0000001", "Blue", "98000", "ставка", "Продано", "8250",
             "", "", "", "", "", "", ""],
            ["CarMax Oxnard", "CA", "B", "3", "2014", "Mercedes-Benz GLK 350 (no trim)", "WDCGG5HB2FG000002", "Gray", "120000", "ИТОГ", "Не продано", "",
             "", "", "", "", "", "6100", "2"]]

    def check(self, recs):
        self.assertEqual(len(recs), 2)
        a, b = recs
        self.assertEqual((a["date"], a["auction"], a["lot"], a["make"], a["outcome"], a["price"], a["buyer"]),
                         ("2026-11-03", "CarMax Chino", "A/12", "Mazda", "Sold", "8250", "ROMCAR"))
        self.assertIn("2-й: AUTOANTS LLC $8,000", a["remarks"])
        self.assertEqual((b["make"], b["outcome"], b["price"]), ("Mercedes-Benz", "No Sale", ""))
        self.assertIn("высшая ставка $6,100", b["remarks"])

    def test_csv_and_xlsx(self):
        import csv
        import tempfile
        import openpyxl
        from lot_analyzer import results
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "auction_all_2026-11-03_1752.csv"
            with p.open("w", encoding="utf-8-sig", newline="") as handle:
                w = csv.writer(handle)
                w.writerow(self.HEAD)
                w.writerows(self.ROWS)
            self.assertTrue(results.is_results_file(p))
            self.check(results.read_file(p))
            x = Path(tmp) / "auction_results_2026-11-03_1752.xlsx"
            book = openpyxl.Workbook()
            sheet = book.active
            sheet.title = "Итоги"
            head = [h for h in self.HEAD if h != "Строка"]
            sheet.append(head)
            for row in self.ROWS:
                if row[9] == "ИТОГ":
                    sheet.append([v for h, v in zip(self.HEAD, row) if h != "Строка"])
            book.save(x)
            self.assertTrue(results.is_results_file(x))
            self.check(results.read_file(x))
            self.assertFalse(results.is_results_file(Path(tmp) / "report.xlsx"))

    def test_auction_date_and_old_columns(self):
        import csv
        import tempfile
        from lot_analyzer import results
        self.assertEqual(results._logger_date(Path("auction_all_2026-11-04_0855.csv")), "2026-11-03")   # среда утром — вторник
        self.assertEqual(results._logger_date(Path("auction_all_2026-11-03_0700.csv")), "2026-11-02")   # вторник до торгов — понедельник
        self.assertEqual(results._logger_date(Path("auction_all_2026-11-02_1332.csv")), "2026-11-02")
        self.assertEqual(results._logger_date(Path("auction_all_2026-11-08_1000.csv")), "2026-11-03")   # воскресенье — вторник
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "auction_all_2026-11-04_0855.csv"
            head = [h.replace("Пробег, mi", "Пробег (mi)") for h in self.HEAD] + ["Дата торгов"]
            with p.open("w", encoding="utf-8-sig", newline="") as handle:
                w = csv.writer(handle)
                w.writerow(head)
                w.writerow(self.ROWS[0] + ["2026-11-03"])
            rec = results.read_file(p)[0]
            self.assertEqual((rec["date"], rec["miles"]), ("2026-11-03", "98000"))

    def test_summary_for_notebooklm(self):
        """«Итоги для NotebookLM»: строка на машину, без «Строка» и ставок; программа читает, а из «Загрузок» не уносит."""
        import csv
        import tempfile
        from lot_analyzer import results
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "auction_summary_2026-11-03_0933.csv"
            with p.open("w", encoding="utf-8-sig", newline="") as handle:
                w = csv.writer(handle)
                w.writerow(["Дата торгов"] + [h for h in self.HEAD if h != "Строка"])
                for row in self.ROWS:
                    if row[9] == "ИТОГ":
                        w.writerow(["2026-11-03"] + [v for h, v in zip(self.HEAD, row) if h != "Строка"])
            self.assertTrue(results.is_results_file(p))
            self.check(results.read_file(p))
            self.assertIsNone(results.LOGGER_NAME.match(p.name))          # остаётся в «Загрузках» — оттуда в NotebookLM


class CarfaxPdfTest(unittest.TestCase):
    """Carfax в PDF (кнопка «Open PDF» на vin-reports-pro): сумма Retail перед подписью, события «Event 1»."""
    PDF = ("2018 Honda Accord LX\n171,655 mi | VIN: 1HGCV1F14JA234675\nCARFAX 1-Owner Vehicle\nPersonal Vehicle\nLast Owned in California\n"
           "18 Service History Records\nAccident / Damage History\n   Event 1\n 03/02/2023\n Damage reported: minor damage     Damage Severity Scale\n"
           " Minor   Moderate   Severe\n$12,180      History events affecting this vehicle's value\n  CARFAX Retail Value\n  $5,860   1-Owner Vehicle\n"
           "  CARFAX Wholesale Value\nAdditional History\nTotal Loss\n     No Issues Reported\nNo total loss reported to CARFAX.\nStructural Damage\n"
           "     No Issues Reported\nCARFAX recommends that you have this vehicle inspected by a collision repair specialist.\nAirbag Deployment\n"
           "No airbag deployment reported to CARFAX.\nOdometer Check\nNo indication of an odometer rollback.\n" + "x" * 600)

    def test_pdf_layout(self):
        from lot_analyzer import carfax
        s = carfax.parse(self.PDF)
        self.assertEqual(carfax.line(s), "1 owner · 1 minor accident · owned in California · 18 service records")
        self.assertEqual(carfax.flags(s), [])

    def test_pdf_text_without_columns(self):
        """PDF, прочитанный без колонок: «No Problem» до подписей групп титула, обе суммы подряд, пробег по владельцам столбиком."""
        from lot_analyzer import carfax
        text = ("2015 Lexus IS 250\n160,563 mi | VIN: X\n14 Service History Records\n4 Previous Owners\nLast Owned in Arizona\n"
                "History-Based Value\n\n$13,750\n\nHistory events affecting this vehicle's value\n\n$6,960\n\nNo Accidents Reported\n\n"
                "CARFAX Retail Value\n\nCARFAX Wholesale Value\n\nService History\n"
                "Title History\nOwners 1-2\n\nOwner 3\n\nOwner 4\n" + "Guaranteed\nNo Problem\n\n" * 6 +
                "Damage Brands\nSalvage | Junk | Rebuilt | Fire | Flood | Hail | Lemon\nOdometer Brands\n"
                "Not Actual Mileage | Exceeds Mechanical Limits\n\nGUARANTEED - None of these title problems were reported by a U.S. state DMV.\n"
                "Ownership History\nLast reported odometer reading\n\n94,438\n\n152,023\n\n160,563\n" + "x" * 600)
        s = carfax.parse(text)
        self.assertEqual((s["title"], s["value"], s["last_miles"]), ([], 13750, 160563))
        self.assertEqual(carfax.flags(s), ["4 owners"])
        # блок «Structural Damage» только с общей рекомендацией, статусы — ниже в таблице: рамы нет
        s = carfax.parse(text.replace("Title History", "Additional History\nStructural Damage\nCARFAX recommends that you have this vehicle inspected "
                                      "by a collision repair specialist.\nAirbag Deployment\nNo airbag deployment reported to CARFAX.\nTitle History"))
        self.assertFalse(s["structural"])
        s = carfax.parse(text.replace("Title History", "Structural Damage\nCARFAX recommends that you have this vehicle inspected by a collision "
                                      "repair specialist.\nAirbag Deployment\nTitle History\nStructural damage reported\n"))
        self.assertTrue(s["structural"])


class SaleDayButtonsTest(unittest.TestCase):
    """Кнопки дней торгов: прошедших дней нет; пустой список из-за фильтров — окно говорит, сколько машин скрыто."""

    def test_days_and_hidden(self) -> None:
        import datetime as dt
        from unittest import mock
        day = lambda n: (dt.date.today() + dt.timedelta(days=n))
        label = lambda d: f"{d.strftime('%b')} {d.day}, 9:00am PT"
        base = {"auction": "CarMax", "place": "CarMax Murrieta", "group": "popular", "year": "2016", "make": "Honda", "model": "Civic"}
        rows = [dict(base, vin="OLD1", sale_date=label(day(-4)), passed="торги прошли"),
                dict(base, vin="NEW1", sale_date=label(day(3))),
                dict(base, vin="NEW2", sale_date=label(day(4)))]
        tmp = tempfile.mkdtemp()
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([Path(tmp)], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        get = lambda q: json.loads(urllib.request.urlopen(base_url + "/api/rows?" + q).read())
        try:
            with mock.patch.object(app, "search_rows", side_effect=lambda *a, **k: [dict(r) for r in rows]):
                d = get("hours=24")
                self.assertEqual([k for k, _ in d["days"]], [day(3).strftime("%m-%d"), day(4).strftime("%m-%d")])   # прошедшего дня нет
                self.assertEqual(d["version"], app.PROGRAM_VERSION)
                stale = get("hours=24&day=" + day(-4).strftime("%m-%d"))          # день с прошлой недели в памяти окна — не сужает список
                self.assertEqual(sorted(r["vin"] for r in stale["rows"]), ["NEW1", "NEW2"])
                hidden = get("hours=24&bids=1")                                   # «Мои ставки» с прошлых торгов — новых машин не видно
                self.assertEqual((len(hidden["rows"]), hidden["hidden_total"]), (0, 2))
        finally:
            server.shutdown()


class SavePageTest(unittest.TestCase):
    """Автосбор: расширение отдаёт страницу программе — файл сразу в «Загрузки/Lot Analyzer», мимо загрузок Chrome."""

    def test_save_page(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        folder = tmp / app.ARCHIVE_NAME
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([folder, tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/api/save_page"

        def post(body: dict, header: bool = True) -> tuple[int, dict]:
            req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if header else {})})
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as err:
                return err.code, {}
        html = "<!-- saved-at: 2026-11-06T05:05:00.000Z -->" + "<html>" + "x" * 1000 + "</html>"
        try:
            self.assertEqual(post({"name": "CarMax_Search_2026-11-05_2105.html", "html": html}, header=False)[0], 403)   # не от расширения
            self.assertEqual(post({"name": "../evil.sh", "html": html})[0], 400)
            code, got = post({"name": "CarMax_Search_2026-11-05_2105.html", "html": html})
            again = post({"name": "CarMax_Search_2026-11-05_2105.html", "html": html})[1]
        finally:
            server.shutdown()
        self.assertEqual((code, got["ok"]), (200, True))
        self.assertEqual(Path(got["path"]), folder / "CarMax_Search_2026-11-05_2105.html")
        self.assertEqual(Path(again["path"]).name, "CarMax_Search_2026-11-05_2105 (1).html")     # тот же час — не затирает
        self.assertEqual(Path(got["path"]).read_text(encoding="utf-8"), html)


class ManualInspectTest(unittest.TestCase):
    """«На осмотр» в окне: машина в списке на осмотр всегда, с пометкой «вручную из программы»."""

    def test_manual(self) -> None:
        from unittest import mock
        from lot_analyzer import inspection
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(app, "MANUAL_PATH", tmp / "inspect_manual.json"), mock.patch.object(app, "REJECTED_PATH", tmp / "rejected.json"):
            app.set_rejected("1HGCR2F38DA104530", True)
            self.assertTrue(app.set_manual("1hgcr2f38da104530", True, "2013 Honda Accord"))
            self.assertIn("1HGCR2F38DA104530", app.load_manual())
            self.assertNotIn("1HGCR2F38DA104530", app.load_rejected())          # добавили после отбоя — отбой снят
            app.set_manual("1HGCR2F38DA104530", False)
            self.assertTrue(app.load_manual()["1HGCR2F38DA104530"]["off"])          # убрали — помним (по KBB не вернётся)
        car = {"auction": "CarMax", "vin": "V1", "year": "2013", "make": "Honda", "model": "Accord", "lot_number": "A/3",
               "favorite_known": "1", "favorite": "", "calc_verdict": "ПРОПУСТИТЬ: повреждение рамы / кузова"}
        self.assertEqual(inspection.why(car), "")                                    # не в избранном, стоп-фактор — не в списке
        self.assertEqual(inspection.why(dict(car, inspect_manual="2026-11-06")), "вручную из программы")
        self.assertEqual(inspection.why(dict(car, inspect_manual="2026-11-06", rejected="2026-11-07")), "")   # отбой позже — нет
        self.assertEqual(inspection.why(dict(car, my_proxy_usd="5000")), "ставка")
        page = inspection.render_html([dict(car, inspect_manual="2026-11-06", sale_date="Nov 9, 9:00am PT", location="Murrieta, CA")])
        self.assertNotIn("<th>Добавлено</th>", page)
        self.assertIn("<div class='manual'>✋ Добавлено вручную — смотреть внимательно</div>", page)
        self.assertNotIn("избранное CarMax", page)


class CarfaxPdfImportTest(unittest.TestCase):
    """Кнопка «📄 Carfax»: PDF от расширения — в data/carfax/<VIN>.pdf и в расчёт (ДТП — скидка, рама — стоп-фактор)."""

    def test_history_text_and_calc(self) -> None:
        from lot_analyzer import carfax
        from lot_analyzer.bid import assess_history
        costs = load_costs(COSTS)
        minor = {"owners": 1, "accidents": 1, "severity": ["лёгкое"], "usage": ["личная"]}
        self.assertEqual(carfax.history_text(minor), "Carfax: 1 owners; 1 accidents minor")
        self.assertEqual(assess_history(carfax.history_text(minor), costs).discounts, {"мелкое ДТП": 0.05})
        severe = {"owners": 4, "accidents": 1, "severity": ["сильное"], "usage": ["аренда"]}
        self.assertEqual(assess_history(carfax.history_text(severe), costs).discounts, {"сильное ДТП": 0.15, "4 владельцев": 0.03, "аренда/флит": 0.03})
        frame = assess_history(carfax.history_text({"accidents": 2, "structural": True, "title": ["salvage"]}), costs)
        self.assertIn("повреждение рамы / кузова", frame.skip)
        self.assertIn("брендированный титул (salvage/rebuilt/lemon…)", frame.skip)
        self.assertEqual(carfax.history_text({"owners": 1, "accidents": 0}), "Carfax: 1 owners")          # «без ДТП» — ничего не скидываем

    def test_save_pdf(self) -> None:
        from unittest import mock
        from lot_analyzer import carfax
        tmp = Path(tempfile.mkdtemp())
        text = CarfaxPdfTest.PDF
        with mock.patch.object(carfax, "PATH", tmp / "carfax.json"), mock.patch.object(carfax, "PDF_DIR", tmp / "carfax"), \
                mock.patch.object(carfax, "pdf_text", return_value=text):
            self.assertIsNone(carfax.save_pdf("1HGCV1F14JA234675", "", b"<html>not a pdf</html>" * 200))
            rec = carfax.save_pdf("", "https://www.vin-reports-pro.com/pro/report/x", b"%PDF-1.7" + b"0" * 3000)   # VIN — из отчёта
            self.assertEqual(rec["source"], "pdf")
            self.assertTrue((tmp / "carfax" / "1HGCV1F14JA234675.pdf").exists())
            later = carfax.save("1HGCV1F14JA234675", "u", text + " Owner 2 ")       # текст страницы следом — PDF не затирает
            self.assertEqual(later["source"], "pdf")
            row = {"vin": "1HGCV1F14JA234675", "carfax_autocheck": ""}
            carfax.attach([row])
        self.assertEqual(row["carfax_pdf"], "/carfax/1HGCV1F14JA234675.pdf")
        self.assertEqual(row["carfax_autocheck"], "Carfax: 1 owners; 1 accidents minor")


class VrpLoginTest(unittest.TestCase):
    """«🔑 Вход Carfax»: логин и пароль vin-reports-pro — только на этом компьютере; окну пароль не отдаётся."""

    def test_vrp_login(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(app, "VRP_PATH", tmp / "vrp.json"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def post(path: str, body: dict, headers: dict) -> tuple[int, dict]:
                req = urllib.request.Request(base + path, method="POST", data=json.dumps(body).encode(), headers=headers)
                try:
                    with urllib.request.urlopen(req) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as err:
                    return err.code, {}
            try:
                self.assertEqual(post("/api/vrp", {"email": "a@b.c", "password": "x"}, {"Content-Type": "text/plain"})[0], 415)
                self.assertEqual(post("/api/vrp", {"email": "a@b.c", "password": "secret1"}, {"Content-Type": "application/json"})[1], {"email": "a@b.c", "saved": True})
                post("/api/vrp", {"email": "new@b.c", "password": ""}, {"Content-Type": "application/json"})        # пусто — пароль прежний
                shown = json.loads(urllib.request.urlopen(base + "/api/vrp").read())
                self.assertEqual(shown, {"email": "new@b.c", "saved": True})                                       # без пароля
                self.assertEqual(post("/api/vrp_login", {}, {"Content-Type": "application/json"})[0], 403)          # не от расширения
                self.assertEqual(post("/api/vrp_login", {}, {"Content-Type": "application/json", "X-LA": "1"})[1], {"email": "new@b.c", "password": "secret1"})
            finally:
                server.shutdown()
            self.assertEqual(oct((tmp / "vrp.json").stat().st_mode & 0o777), "0o600")


class PhoneNoteTextTest(unittest.TestCase):
    """С телефона: «Беру» / «Не беру», оценка 1–5 и текст — одной строкой в окне и в Notes."""

    def test_rating(self) -> None:
        from lot_analyzer import voice
        self.assertEqual(voice.text_of({"tags": ["Беру"], "rating": 4, "text": "мотор ровный"}), "Беру · оценка 4/5 · мотор ровный")
        self.assertEqual(voice.text_of({"rating": "x", "text": "ок"}), "ок")
        self.assertEqual(voice.car_of({"vin": "V1", "inspect_manual": "2026-11-06"})["manual"], True)


class ProfitAtBidTest(unittest.TestCase):
    """Прибыль при вашей ставке: KBB − ставка − сбор аукциона − дилер − смог (− ремонт по объявлению и пр.)."""

    def test_profit_at_bid(self) -> None:
        from lot_analyzer.bid import apply_to_rows, auction_fee
        costs = load_costs(COSTS)
        base = {"auction": "CarMax", "location": "Murrieta, CA", "year": "2016", "make": "Honda", "model": "Civic", "odometer_miles": "90000"}
        row = dict(base, kbb_private_party_usd="10000", my_proxy_usd="6000")
        apply_to_rows([row], costs, estimator=None)
        fee = auction_fee(6000, "CarMax", costs)
        self.assertEqual(row["profit_at_my_bid_usd"], f"{10000 - 6000 - fee - 300 - 40:.0f}")
        self.assertIn("ставка $6,000", row["profit_at_my_bid_items"])
        self.assertIn("дилер $300", row["profit_at_my_bid_items"])
        # «НЕВЫГОДНО» (потолок не выходит) — прибыль при ставке всё равно видна
        poor = dict(base, kbb_private_party_usd="2000", my_proxy_usd="1500")
        apply_to_rows([poor], costs, estimator=None)
        self.assertTrue(poor["calc_verdict"].startswith("НЕВЫГОДНО"), poor["calc_verdict"])
        self.assertEqual(poor["profit_at_my_bid_usd"], f"{2000 - 1500 - auction_fee(1500, 'CarMax', costs) - 300 - 40:.0f}")


class PhoneRatingInWindowTest(unittest.TestCase):
    """«Моя оценка» в окне (вместо CR): звёзды и «Беру» / «Не беру» с телефона."""

    def test_rating_fields(self) -> None:
        from unittest import mock
        from lot_analyzer import voice
        row = {"vin": "V1"}
        with mock.patch.object(voice, "load", return_value={"V1": {"tags": ["Беру"], "rating": 4, "text": "ок"}}), \
                mock.patch.object(voice, "load_window", return_value={}):
            voice.attach([row])
        self.assertEqual((row["phone_rating"], row["phone_take"]), ("4", "Беру"))
        page = app.PAGE
        self.assertIn(">Моя оценка</th>", page)
        self.assertNotIn("<th>CR</th>", page)


class VisitPlacesTest(unittest.TestCase):
    """Список на осмотр: только Oceanside, Murrieta, Chino; каждый аукцион — с новой страницы; строка не рвётся."""

    def test_places_and_print_layout(self) -> None:
        from unittest import mock
        base = {"auction": "CarMax", "sale_date": "Nov 9, 9:00am PT", "year": "2016", "make": "Honda", "model": "Civic", "kbb_private_party_usd": "9000",
                "odometer_miles": "90000"}
        rows = [dict(base, vin="V1", lot_number="A/1", location="Oceanside, CA"), dict(base, vin="V2", lot_number="A/2", location="Murrieta, CA"),
                dict(base, vin="V3", lot_number="A/3", location="Fresno, CA", sale_date="Nov 10, 9:00am PT", my_proxy_usd="5000"),
                dict(base, vin="V4", lot_number="A/4", location="Fresno, CA", sale_date="Nov 10, 9:00am PT", inspect_manual="2026-11-07"),
                dict(base, vin="V5", lot_number="A/5", location="Chino, CA", sale_date="Nov 10, 9:00am PT")]
        with mock.patch.object(_inspection, "VISIT_PLACES", _REAL_VISIT_PLACES):
            vins = [r["vin"] for r in _inspection.inspection_rows(rows)]
            page = _inspection.render_html(rows)
        self.assertEqual(vins, ["V1", "V2", "V5", "V4"])           # Fresno со ставкой — нет; добавленная вручную — есть (после Chino)
        self.assertIn("<h2>Oceanside — ", page)
        self.assertIn("<h2 class=newpage>Murrieta — ", page)      # новый аукцион — с новой страницы
        self.assertIn("ноября", page)
        self.assertIn("tr{break-inside:avoid", page)
        self.assertIn('<h1 class="noprint">', page)


class AllInModelsTest(unittest.TestCase):
    """Civic, Corolla, Accord, Camry, CT 200h считаем все: стоп-факторы — «РИСК» с расчётом; брендированный титул — из списка совсем."""

    def test_civic_corolla_all_in(self) -> None:
        from lot_analyzer.bid import apply_to_rows
        costs = load_costs(COSTS)
        base = {"auction": "CarMax", "year": "2016", "odometer_miles": "90000", "kbb_private_party_usd": "", "kbb_estimate_usd": "",
                "retail_estimate_usd": "11000"}
        frame = dict(base, vin="V1", make="Honda", model="Civic", trim="EX", damage_primary="Structural damage")
        accord = dict(base, vin="V2", make="Nissan", model="Altima", trim="S", damage_primary="Flood damage")
        salvage = dict(base, vin="V3", make="Toyota", model="Corolla", trim="LE", title_type="Salvage")
        salvage_bid = dict(salvage, vin="V4", my_proxy_usd="3000")
        cross = dict(base, vin="V5", make="Toyota", model="Corolla Cross", trim="LE", title_type="Salvage")
        rows = [frame, accord, salvage, salvage_bid, cross]
        apply_to_rows(rows, costs, estimator=None)
        self.assertTrue(frame["calc_verdict"].startswith("РИСК: повреждение рамы"), frame["calc_verdict"])
        self.assertTrue(frame["calc_max_bid_usd"] and frame["all_in"])
        self.assertTrue(accord["calc_verdict"].startswith("ПРОПУСТИТЬ"))          # остальные модели — как раньше (затопление)
        frame_other = dict(base, vin="V6", make="Nissan", model="Altima", trim="S", damage_primary="Structural damage", popular="1")
        apply_to_rows([frame_other], costs, estimator=None)
        self.assertTrue(frame_other["calc_verdict"].startswith("РИСК: повреждение рамы"), frame_other["calc_verdict"])   # рама — в общем списке
        self.assertEqual(frame_other["risk_soft"], "1")
        self.assertEqual(app.list_tier(frame_other), 0 if not frame_other["calc_verdict"].split("; ")[1].startswith(("НЕВЫГОДНО", "НЕТ")) else 1)
        self.assertEqual((salvage["branded_hidden"], salvage_bid["branded_hidden"], cross["branded_hidden"]), ("1", "", ""))

    def test_kbb_for_all_civic_corolla(self) -> None:
        self.assertIn("const allIn=shown.filter(x=>x.all_in&&need(x));", app.PAGE)

    def test_five_models(self) -> None:
        """Accord, Camry, Lexus CT 200h — тоже «считаем все»; Camry Solara, Accord Crosstour, Corolla Cross — нет."""
        from lot_analyzer.bid import all_in_model
        costs = load_costs(COSTS)
        yes = [("Honda", "Civic", "EX"), ("Toyota", "Corolla", "LE"), ("Honda", "Accord", "Sport"), ("Honda", "Accord Hybrid", "EX-L"),
               ("Toyota", "Camry", "SE"), ("Toyota", "Camry Hybrid", "LE"), ("Lexus", "CT 200h", "Premium"), ("Lexus", "Ct 200H Hybrid", "")]
        no = [("Toyota", "Camry Solara", "SE"), ("Honda", "Accord Crosstour", "EX"), ("Toyota", "Corolla Cross", "LE"),
              ("Lexus", "ES 300h", ""), ("Honda", "CR-V", "EX"), ("Toyota", "Avalon", "XLE")]
        for make, model, trim in yes:
            self.assertTrue(all_in_model({"make": make, "model": model, "trim": trim}, costs), (make, model))
        for make, model, trim in no:
            self.assertFalse(all_in_model({"make": make, "model": model, "trim": trim}, costs), (make, model))

    def test_kbb_right_after_lists(self) -> None:
        """Вне «KBB на неделю» (любой день): пачка KBB — только эти пять моделей, сразу; в общей пачке — они первыми;
        в очереди Carfax — тоже первыми."""
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        car = {"year": "2018", "odometer_miles": "90000", "popular": "1", "sale_date": "Nov 16"}
        rows = [dict(car, vin="2HGFC2F50JH000001", make="Honda", model="Civic", all_in="1", sale_date="Nov 17"),
                dict(car, vin="JTDKBRFU0J3000002", make="Toyota", model="Prius", sale_date="Nov 16"),
                dict(car, vin="JTHKD5BH0E2000003", make="Lexus", model="CT 200h", all_in="1", sale_date="Nov 18"),
                dict(car, vin="1HGCV1F30JA000004", make="Honda", model="Accord", all_in="1", kbb_private_party_usd="15000")]
        with mock.patch.object(app, "KBB_WEEK_PATH", tmp / "kbb_week.json"), mock.patch.object(app, "kbb_week_summary", return_value={}):
            only = app.kbb_week_batch([dict(r) for r in rows], load_costs(COSTS), 25, only_all_in=True)
            self.assertEqual([c["v"] for c in only["cars"]], ["2HGFC2F50JH000001", "JTHKD5BH0E2000003"])   # Prius — ждёт четверга
        with mock.patch.object(app, "KBB_WEEK_PATH", tmp / "kbb_week2.json"), mock.patch.object(app, "kbb_week_summary", return_value={}):
            week = app.kbb_week_batch([dict(r) for r in rows], load_costs(COSTS), 25)
            self.assertEqual([c["v"] for c in week["cars"]], ["2HGFC2F50JH000001", "JTHKD5BH0E2000003", "JTDKBRFU0J3000002"])
        with mock.patch.object(app, "CARFAX_AUTO_PATH", tmp / "carfax_auto.json"):
            app.CARFAX_STATUS.clear()
            app.CARFAX_AUTO_RECENT.clear()
            both = [dict(car, vin="JTDKBRFU0J3000005", make="Toyota", model="Prius", kbb_private_party_usd="12000", sale_date="Nov 16"),
                    dict(car, vin="1HGCV1F30JA000006", make="Honda", model="Accord", all_in="1", kbb_private_party_usd="15000", sale_date="Nov 18")]
            self.assertEqual(app.carfax_next(both, load_costs(COSTS), now=1_800_000_000.0)["vin"], "1HGCV1F30JA000006")
            app.CARFAX_AUTO_RECENT.clear()
        week_js = (ROOT / "tools" / "kbb_extension" / "kbb_week.js").read_text(encoding="utf-8")
        self.assertIn("only_all_in: prio", week_js)
        self.assertIn("var prio = !thu && !manual;", week_js)


class NotTakeTest(unittest.TestCase):
    """«Не беру» на осмотре (телефон): отдельный список; сверху — где ставка ещё стоит; не в «MP = потолок»."""

    def test_not_take_filter_and_bid_warning(self) -> None:
        from unittest import mock
        from lot_analyzer import voice
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1431.html")
        old_bids = app.BIDS_PATH.read_bytes() if app.BIDS_PATH.exists() else None
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with mock.patch.object(app, "mark_passed", lambda rows: None):
                allrows = json.loads(urllib.request.urlopen(base + "/api/rows").read())["rows"]
                vins = [r["vin"] for r in allrows if r.get("vin") and not r.get("my_proxy_usd")][:3]
                phone = {vins[0]: {"tags": ["Не беру", "Смог не проходит"]}, vins[1]: {"tags": ["Не беру"]}, vins[2]: {"tags": ["Беру"]}}
                app.BIDS_PATH.write_text(json.dumps({vins[1]: {"usd": 4000}}), encoding="utf-8")
                with mock.patch.object(voice, "load", return_value=phone), mock.patch.object(voice, "load_window", return_value={}):
                    got = json.loads(urllib.request.urlopen(base + "/api/rows?nottake=1&hours=1000").read())
                    rows = got["rows"]
                    self.assertEqual([r["vin"] for r in rows], [vins[1], vins[0]])            # сверху — со ставкой
                    self.assertEqual(got["nottake_total"], 2)
                    self.assertEqual([b["vin"] for b in got["nottake_bids"]], [vins[1]])
                    self.assertEqual(rows[1]["phone_smog"], "не проходит")
                    # «Беру» на осмотре, а ставки нет — в оранжевой плашке и сверху списка «📱 Беру»
                    self.assertEqual(got["take_total"], 1)
                    self.assertEqual([b["vin"] for b in got["take_nobid"]], [vins[2]])
                    taken = json.loads(urllib.request.urlopen(base + "/api/rows?take=1&hours=1000&maxbid=1").read())
                    self.assertEqual([r["vin"] for r in taken["rows"]], [vins[2]])        # фильтр бюджета «Беру» не прячет
                    req = urllib.request.Request(base + "/api/bids_ceiling", data=json.dumps({"vins": vins, "hours": 1000}).encode(),
                                                 headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req).read()
                    saved = json.loads(app.BIDS_PATH.read_text(encoding="utf-8"))
                    self.assertEqual(saved.get(vins[1], {}).get("usd"), 4000)                  # «Не беру» — ставку не трогаем
                    self.assertNotIn(vins[0], saved)                                            # и не ставим
        finally:
            server.shutdown()
            if old_bids is None:
                app.BIDS_PATH.unlink(missing_ok=True)
            else:
                app.BIDS_PATH.write_bytes(old_bids)
        page = app.PAGE
        self.assertIn("function notTakeBanner(d)", page)
        self.assertIn("function takeBanner(d)", page)
        self.assertIn("⚠ Беру — ставки нет!", page)
        self.assertIn("📱 Не беру <span class=\"cnt\">", page)


class PhotosStatusTest(unittest.TestCase):
    """«📷 Проверить фото»: расширение (2.18+) сообщает ход проверки, окно его показывает."""

    def test_status_roundtrip(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        body = json.dumps({"state": "running", "total": 4, "done": 1, "found": 1, "failed": 1, "pass": 1, "current": "1003"}).encode()
        try:
            with self.assertRaises(urllib.error.HTTPError):          # без заголовка расширения — нельзя
                urllib.request.urlopen(urllib.request.Request(base + "/api/photos_status", data=body, headers={"Content-Type": "application/json"}))
            urllib.request.urlopen(urllib.request.Request(base + "/api/photos_status", data=body,
                                                          headers={"Content-Type": "application/json", "X-LA": "1"})).read()
            got = json.loads(urllib.request.urlopen(base + "/api/photos_status").read())
            self.assertEqual((got["state"], got["total"], got["done"], got["found"], got["failed"]), ("running", 4, 1, 1, 1))
        finally:
            server.shutdown()
            app.PHOTOS_STATUS.clear()
        page = app.PAGE
        self.assertIn("type:'photos-start'", page)
        self.assertIn("function photosLine(s)", page)


class RemovedBidTest(unittest.TestCase):
    """Стёрли ставку в окне — «MP …» из Notes на CarMax (сохранённые страницы) её не возвращает; Notes чистит расширение."""

    def test_removed_bid_stays_removed(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1432.html")
        old_bids = app.BIDS_PATH.read_bytes() if app.BIDS_PATH.exists() else None
        app.BIDS_PATH.unlink(missing_ok=True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        rows = lambda: {r["vin"]: r for r in json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&hours=100000").read())["rows"] if r.get("vin")}
        post = lambda body: urllib.request.urlopen(urllib.request.Request(base + "/api/bid", data=json.dumps(body).encode(),
                                                                         headers={"Content-Type": "application/json"})).read()
        try:
            before = rows()
            vin, mp = next((v, r["my_proxy_usd"]) for v, r in before.items() if r.get("my_proxy_usd"))   # «MP …» в Notes на CarMax
            post({"vin": vin, "usd": "", "was": mp})
            self.assertEqual(rows()[vin]["my_proxy_usd"], "")                      # не вернулась со страницы
            saved = json.loads(app.BIDS_PATH.read_text(encoding="utf-8"))[vin]
            self.assertEqual((saved["usd"], saved["was"]), (None, float(mp)))
            # Торги машин образца (сентябрь) прошли: здесь — как будто они впереди (машинам архива заметки не пишутся — ниже).
            upcoming = lambda rows, now=None: [r.update(passed="") for r in rows]
            app._ROWS_MEMO.clear()                     # окно уже посчитало эти машины архивом
            with mock.patch.object(app, "mark_passed", upcoming):
                notes_new = json.loads(urllib.request.urlopen(base + "/api/notes?ext=2.19&hours=100000").read())
                notes_old = json.loads(urllib.request.urlopen(base + "/api/notes?hours=100000").read())
            app._ROWS_MEMO.clear()
            self.assertNotIn(vin, json.loads(urllib.request.urlopen(base + "/api/notes?ext=2.19&hours=100000").read()))
            self.assertIn("MP —", notes_new.get(vin, ""))                          # расширению: убрать строку «MP …»
            self.assertNotIn("MP —", notes_old.get(vin, ""))                       # старое расширение записало бы её на сайт
            post({"vin": vin, "usd": "7000"})                                       # новая ставка — как обычно
            self.assertEqual(rows()[vin]["my_proxy_usd"], "7000")
        finally:
            server.shutdown()
            if old_bids is None:
                app.BIDS_PATH.unlink(missing_ok=True)
            else:
                app.BIDS_PATH.write_bytes(old_bids)


class MajorDefectInInspectionTest(unittest.TestCase):
    """Список на осмотр: Major Engine / Transmission Defect — жирно в графе «Машина», под пробегом."""

    def test_major_defect_in_car_cell(self) -> None:
        base = {"auction": "CarMax", "sale_date": "Nov 10, 9:00am PT", "year": "2016", "make": "Honda", "model": "Civic",
                "kbb_private_party_usd": "9000", "odometer_miles": "90000", "location": "Oceanside, CA"}
        rows = [dict(base, vin="V1", lot_number="A/1", auction_notes="Major engine defect, Major Transmission Defect"),
                dict(base, vin="V2", lot_number="A/2", auction_notes="no announcements")]
        page = _inspection.render_html(rows)
        car1 = page.split("data-id='V1'")[1].split("<td class='info'>")[0]
        self.assertIn("<div class='miles'>90,000 mi</div><div class='major'>⚠ MAJOR ENGINE DEFECT</div><div class='major'>⚠ MAJOR TRANSMISSION DEFECT</div>", car1)
        car2 = page.split("data-id='V2'")[1].split("<td class='info'>")[0]
        self.assertNotIn("class='major'", car2)
        self.assertIn("td.car .major{margin-top:4px;padding:2px 5px;font-weight:800", page)

    def test_major_defect_to_phone(self) -> None:
        from lot_analyzer import voice
        car = voice.car_of({"vin": "V1", "auction": "CarMax", "auction_notes": "Major Transmission Defect, Major engine defect"})
        self.assertEqual(car["major"], ["engine", "transmission"])
        self.assertEqual(voice.car_of({"vin": "V2", "auction": "CarMax", "auction_notes": "no announcements"})["major"], [])
        app_js = (Path(__file__).resolve().parents[1] / "tools/android_voice/app/src/main/assets/app.js").read_text(encoding="utf-8")
        self.assertIn('<div class="major">⚠ MAJOR ', app_js)


class AuctionRecorderTest(unittest.TestCase):
    """Запись торгов (расширение 2.20): итоги логгера — файлом в папку программы; ход записи — окну; страница — для разбора."""

    def test_auction_log_status_and_page(self) -> None:
        from lot_analyzer import results
        tmp = Path(tempfile.mkdtemp()) / app.ARCHIVE_NAME
        tmp.mkdir()
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        post = lambda path, body, xla=True: urllib.request.urlopen(urllib.request.Request(
            base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **({"X-LA": "1"} if xla else {})})).read()
        text = (FIXTURES / "auction_all_logger_sample.csv").read_text(encoding="utf-8")
        old_pages = set(app.DATA_DIR.glob("logger_page_*.html")) if app.DATA_DIR.exists() else set()
        try:
            with self.assertRaises(urllib.error.HTTPError):                       # без заголовка расширения — нельзя
                post("/api/auction_log", {"name": "auction_all_2026-11-09_0800.csv", "text": text}, xla=False)
            with self.assertRaises(urllib.error.HTTPError):                       # только auction_all_<дата>_<время>.csv
                post("/api/auction_log", {"name": "../evil.csv", "text": text})
            # днём — резервная копия в данных программы, в «Загрузках» ничего
            post("/api/auction_log", {"name": "auction_all_2026-11-09_0800.csv", "text": text[:2000], "backup": True})
            post("/api/auction_log", {"name": "auction_all_2026-11-09_0800.csv", "text": text, "backup": True})
            backup = app.LOGGER_BACKUP_DIR / "auction_all_2026-11-09_0800.csv"
            self.assertEqual(backup.read_text(encoding="utf-8"), text)
            self.assertEqual(list(tmp.iterdir()), [])
            # 16:00 — один файл дня, копия удалена
            post("/api/auction_log", {"name": "auction_all_2026-11-09_1600.csv", "text": text, "final_of": "auction_all_2026-11-09_0800.csv"})
            saved = tmp / "auction_all_2026-11-09_1600.csv"
            self.assertEqual(saved.read_text(encoding="utf-8"), text)
            self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["auction_all_2026-11-09_1600.csv"])
            self.assertFalse(backup.exists())
            # вкладку закрыли днём — файл дня из резервной копии
            post("/api/auction_log", {"name": "auction_all_2026-11-16_0800.csv", "text": text, "backup": True})
            post("/api/auction_log", {"name": "auction_all_2026-11-16_1600.csv", "promote": "auction_all_2026-11-16_0800.csv"})
            self.assertEqual((tmp / "auction_all_2026-11-16_1600.csv").read_text(encoding="utf-8"), text)
            self.assertFalse((app.LOGGER_BACKUP_DIR / "auction_all_2026-11-16_0800.csv").exists())
            (tmp / "auction_all_2026-11-16_1600.csv").unlink()
            rows = results.read_auction_logger(saved)
            self.assertTrue(rows and rows[0]["date"] == "2026-11-09" and rows[0]["buyer"])      # итоги понедельника
            post("/api/logger_status", {"step": "logging", "file": saved.name, "stats": {"lots": 5, "sold": 4, "bids": 20, "secret": "x"}})
            got = json.loads(urllib.request.urlopen(base + "/api/logger_status").read())
            self.assertEqual((got["step"], got["stats"]["sold"]), ("logging", 4))
            self.assertNotIn("secret", got["stats"])
            post("/api/logger_page", {"step": "lanes", "html": "<html>vc</html>"})
            new = set(app.DATA_DIR.glob("logger_page_lanes_*.html")) - old_pages
            self.assertEqual(len(new), 1)
        finally:
            server.shutdown()
            app.LOGGER_STATUS.clear()
            for p in set(app.DATA_DIR.glob("logger_page_*.html")) - old_pages:
                p.unlink()
        page = app.PAGE
        self.assertIn("function drawJoin(a)", page)
        self.assertIn("type:'join-run'", page)

    def test_extension_files(self) -> None:
        ext = Path(__file__).resolve().parents[1] / "tools/kbb_extension"
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], app.EXTENSION_VERSION)
        self.assertIn("https://*.velocicast.io/*", manifest["host_permissions"])
        self.assertIn("auction_join.js", (ext / "background.js").read_text(encoding="utf-8"))
        logger = (ext / "velocicast_logger.js").read_bytes().decode("utf-8")
        self.assertNotIn("￾", logger)                                          # Chrome не грузит файл с U+FFFE / U+FFFF
        self.assertNotIn("￿", logger)
        self.assertIn("A.combinedCSV = function", logger)
        # логгер — как в обновлённом навыке: три кнопки, «Дата торгов» первой колонкой, итоги для NotebookLM
        for want in ("Скачать итоги (Excel)", "Скачать итоги (CSV)", "Итоги для NotebookLM (CSV)", "A.auctionDate = function",
                     "A.summaryCSV = function", "['Дата торгов', ...S.cols.slice(0, ID)"):
            self.assertIn(want, logger)
        self.assertIn("var LANE_TIMES = [[8, 25], [8, 55]];", (ext / "velocicast_join.js").read_text(encoding="utf-8"))   # линии заранее: 7:55, 8:25, 8:55
        # Нажимаются только Join Auction, выбор линий и подтверждение — ничего со «bid» / «buy».
        for name in ("carmax_join.js", "velocicast_join.js"):
            self.assertIn("bid", (ext / name).read_text(encoding="utf-8").split("NEVER = ")[1].split(";")[0])


class CarmaxGateTest(unittest.TestCase):
    """27.12: нет доступа к CarMax — после первой неудачи фоновые задачи (автосбор, заметки, фото, запись торгов) больше сами
    не ходят на CarMax; в окне — плашка «🔒 Нет доступа к CarMax» и «🔄 Попробовать снова»; кнопки задач снимают замок."""

    def test_gate_in_extension(self) -> None:
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("нет node")
        ext = ROOT / "tools" / "kbb_extension"
        mock = """
var store={}, calls=[], windows=0;
var noop={addListener(){}};
var chrome={storage:{local:{get(k,cb){cb({[k]:store[k]})},set(o,cb){Object.assign(store,o);cb&&cb()},remove(k,cb){delete store[k];cb&&cb()}},
                     session:{get(k,cb){cb({})},set(){}}},
  alarms:{get(){},create(){},onAlarm:noop},runtime:{onMessage:noop,onStartup:noop,getPlatformInfo(){},lastError:null},
  tabs:{onUpdated:noop,onCreated:noop,onRemoved:noop,create(o,cb){cb({id:1})},remove(){},update(){}},
  windows:{create(o,cb){windows++;chrome.runtime.lastError={message:'test'};cb(null);chrome.runtime.lastError=null},remove(){}},
  scripting:{executeScript(){}},downloads:{onChanged:noop},contentSettings:{popups:{set(){}}}};
function fetch(url,opt){calls.push([url,opt&&opt.body||'']);return Promise.resolve({json:()=>Promise.resolve({cars:[],cfg:{}})})}
"""
        code = mock + "".join((ext / f).read_text(encoding="utf-8") for f in ("carmax_gate.js", "auto_collect.js", "notes_bg.js", "photo_check.js")) + """
(async()=>{
 const out={};
 out.free=await new Promise(r=>cmGateAllow(false,r));
 cmGateBlock('автосбор',{why:'войдите на carmaxauctions.com в Chrome',url:'https://www.carmaxauctions.com/login'});
 await new Promise(r=>setTimeout(r,10));
 out.blocked=!!store['cm-gate']; out.reported=calls.some(c=>c[0].endsWith('/api/carmax_access')&&c[1].includes('"blocked":true'));
 calls.length=0; windows=0;
 out.autoSelf=await autoRun(false); out.windowsSelf=windows;
 notesBgStart('сам'); photosStart(null,'авто'); photosStart(null,'после автосбора');
 await new Promise(r=>setTimeout(r,10));
 out.selfCalls=calls.length; out.stillBlocked=!!store['cm-gate'];
 notesStarting=0; photoStarting=0;
 notesBgStart('кнопка'); await new Promise(r=>setTimeout(r,10));
 out.buttonCleared=!store['cm-gate']; out.buttonQueue=calls.some(c=>c[0].endsWith('/api/notes_queue'));
 out.unblockReported=calls.some(c=>c[0].endsWith('/api/carmax_access')&&c[1].includes('"blocked":false'));
 out.denied=CM_GATE_DENIED.test("Access Denied — You don't have permission to access this server");
 out.normal=CM_GATE_DENIED.test('Search results · 312 vehicles · Sign out · My account');
 console.log(JSON.stringify(out));
})();"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
            handle.write(code)
        result = subprocess.run([node, handle.name], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(out, {"free": True, "blocked": True, "reported": True, "autoSelf": False, "windowsSelf": 0, "selfCalls": 0, "stillBlocked": True,
                               "buttonCleared": True, "buttonQueue": True, "unblockReported": True, "denied": True, "normal": False})
        bg = (ext / "background.js").read_text(encoding="utf-8")
        self.assertLess(bg.index("'carmax_gate.js'"), bg.index("'auto_collect.js'"))          # замок — до задач
        self.assertIn("cmGateAllow(!!manual", (ext / "auction_join.js").read_text(encoding="utf-8"))
        self.assertIn("cm-retry", (ext / "remote_cmd.js").read_text(encoding="utf-8"))

    def test_window_banner(self) -> None:
        tmp, old = Path(tempfile.mkdtemp()), app.CARMAX_ACCESS_PATH
        app.CARMAX_ACCESS_PATH = Path(tempfile.mkdtemp()) / "carmax_access.json"
        self.addCleanup(setattr, app, "CARMAX_ACCESS_PATH", old)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(body: dict, la: bool = True) -> dict:
            req = urllib.request.Request(base + "/api/carmax_access", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if la else {})})
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read())
        try:
            with self.assertRaises(urllib.error.HTTPError):
                post({"blocked": True, "job": "автосбор"}, la=False)                             # только расширение
            self.assertTrue(post({"blocked": True, "at": 1797000000000, "job": "автосбор", "why": "войдите на carmaxauctions.com"})["blocked"])
            with urllib.request.urlopen(base + "/api/rows?passed=1") as r:
                acc = json.loads(r.read())["carmax_access"]
            self.assertEqual((acc["blocked"], acc["job"]), (True, "автосбор"))
            self.assertTrue(app.load_carmax_access())                                              # плашка остаётся после перезапуска
            with urllib.request.urlopen(base + "/") as r:
                page = r.read().decode("utf-8")
            for part in ("function cmAccessBanner(d)", "Нет доступа к CarMax", "🔄 Попробовать снова", "cmAccessBanner(d)+dayReviewBanner(d)", "'cm-retry'"):
                self.assertIn(part, page)
            self.assertFalse(post({"blocked": False})["blocked"])
            with urllib.request.urlopen(base + "/api/rows?passed=1") as r:
                self.assertEqual(json.loads(r.read())["carmax_access"], {})
        finally:
            server.shutdown()
        self.assertIn("cm-retry", __import__("lot_analyzer.remote", fromlist=["COMMANDS"]).COMMANDS)


class KbbWeekTest(unittest.TestCase):
    """«KBB на неделю» (расширение 2.23, чт 18:00 → пт 9:00): кандидаты, пачки, попытки, ход для окна."""

    def car(self, vin: str, **extra) -> dict:
        row = {"vin": vin, "year": "2018", "make": "Honda", "model": "Accord", "trim": "LX", "odometer_miles": "90000", "popular": "да",
               "auction": "CarMax", "location": "Murrieta, CA", "lot_number": "A/1", "sale_date": "Nov 16, 9:00am PT",
               "calc_verdict": "НУЖЕН KBB: предварительно до $9,000"}
        row.update(extra)
        return row

    def setUp(self) -> None:
        if app.KBB_WEEK_PATH.exists():
            app.KBB_WEEK_PATH.unlink()

    def test_pool(self) -> None:
        self.assertTrue(app.kbb_week_pool(self.car("V1")))
        self.assertFalse(app.kbb_week_pool(self.car("V1", popular="")))                                   # не популярная
        self.assertFalse(app.kbb_week_pool(self.car("V1", passed="торги прошли")))
        self.assertFalse(app.kbb_week_pool(self.car("V1", rejected="да")))
        self.assertFalse(app.kbb_week_pool(self.car("V1", calc_verdict="ПРОПУСТИТЬ: повреждение рамы / кузова")))
        self.assertFalse(app.kbb_week_pool(self.car("V1", auction_notes="Major Engine Defect")))
        self.assertFalse(app.kbb_week_pool(self.car("V1", odometer_miles="")))
        # Civic / Corolla — считаем все, даже с рамой; брендированный титул — нет
        self.assertTrue(app.kbb_week_pool(self.car("V1", all_in="1", calc_verdict="РИСК: повреждение рамы / кузова")))
        self.assertFalse(app.kbb_week_pool(self.car("V1", all_in="1", branded_hidden="1")))

    def test_batches_and_tries(self) -> None:
        costs = load_costs(COSTS)
        rows = [self.car(f"VIN{i}") for i in range(5)] + [self.car("HAVE", kbb_private_party_usd="12000"), self.car("SKIP", popular="")]
        first = app.kbb_week_batch(rows, costs, limit=2)
        self.assertEqual(len(first["cars"]), 2)
        self.assertIn("#la=", first["url"])
        self.assertEqual(first["cars"][0]["mi"], "90000")
        self.assertEqual((first["pool"], first["have"], first["left"], first["failed"]), (6, 1, 5, 0))
        second = app.kbb_week_batch(rows, costs, limit=2)
        self.assertFalse({c["v"] for c in first["cars"]} & {c["v"] for c in second["cars"]})          # сначала ещё не спрошенные
        # KBB пришёл у первой машины — её больше не спрашиваем
        rows[0]["kbb_private_party_usd"] = "11000"
        for _ in range(6):
            app.kbb_week_batch(rows, costs, limit=10)
        last = app.kbb_week_batch(rows, costs, limit=10)
        self.assertEqual(last["cars"], [])                                               # две попытки — и хватит
        self.assertEqual((last["have"], last["left"], last["failed"]), (2, 0, 4))
        self.assertEqual(len(last["failed_cars"]), 4)

    def test_endpoint_only_for_extension(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        post = lambda body, xla=True: urllib.request.urlopen(urllib.request.Request(
            base + "/api/kbb_week", data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **({"X-LA": "1"} if xla else {})})).read()
        try:
            with self.assertRaises(urllib.error.HTTPError):                       # без заголовка расширения — нельзя
                post({"action": "batch"}, xla=False)
            got = json.loads(post({"action": "batch", "limit": 25}))
            self.assertEqual((got["cars"], got["pool"]), ([], 0))                # пустая папка — машин нет
            post({"action": "status", "state": {"week": "2026-11-12", "batches": 3, "asked": 60, "busy": True, "secret": "x"}})
            self.assertEqual(app.KBB_WEEK_STATUS["batches"], 3)
            self.assertNotIn("secret", app.KBB_WEEK_STATUS)
            rows = json.loads(urllib.request.urlopen(base + "/api/rows").read())
            self.assertEqual(rows["kbb_week"]["status"]["asked"], 60)
            self.assertIn("win_level", rows)
        finally:
            server.shutdown()

    def test_extension_schedule(self) -> None:
        """Расширение: окно «KBB на неделю» чт 18:00 → пт 12:00 (срок 9:00); автосбор — чт 18:00 и ещё раз пт 7:00."""
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("нет node")
        ext = ROOT / "tools" / "kbb_extension"
        code = ("var chrome={storage:{local:{},session:{}},alarms:{get(){},onAlarm:{addListener(){}}},runtime:{onMessage:{addListener(){}}},tabs:{onRemoved:{addListener(){}}}};"
                + (ext / "auto_collect.js").read_text(encoding="utf-8").split("chrome.runtime.onMessage.addListener")[0]
                + (ext / "kbb_week.js").read_text(encoding="utf-8").split("/* Вкладка пачки закрылась")[0] + """
const D=(d,h,m)=>new Date(2026,10,d,h,m||0);   // ноябрь 2026: 12 — четверг, 13 — пятница, 16 — понедельник
const out={
 thu17:!!kwWeekStart(D(12,17,59)), thu18:!!kwWeekStart(D(12,18)), fri8:!!kwWeekStart(D(13,8,59)), fri12:!!kwWeekStart(D(13,12)), mon:!!kwWeekStart(D(16,10)),
 deadline:kwDeadline(kwWeekStart(D(12,20))).getHours(), deadlineDay:kwDeadline(kwWeekStart(D(13,1))).getDate(),
 targetsThu17:Object.keys(autoTargets(D(12,17))).length, targetsThu18:autoTargets(D(12,18)),
 passThu:new Date(autoPassStart('2026-11-16',D(12,23))).getHours(), passFri:new Date(autoPassStart('2026-11-16',D(13,7,30))).getHours(),
 retryNight:autoRetryMs(D(12,22)), retryDay:autoRetryMs(D(13,11))};
console.log(JSON.stringify(out));""")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
            handle.write(code)
        result = subprocess.run([node, handle.name], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertEqual((got["thu17"], got["thu18"], got["fri8"], got["fri12"], got["mon"]), (False, True, True, False, False))
        self.assertEqual((got["deadline"], got["deadlineDay"]), (9, 13))
        self.assertEqual(got["targetsThu17"], 0)
        self.assertEqual(got["targetsThu18"], {"mon": "2026-11-16", "tue": "2026-11-17"})
        self.assertEqual((got["passThu"], got["passFri"]), (18, 7))
        self.assertEqual((got["retryNight"], got["retryDay"]), (3600000, 3 * 3600000))
        self.assertIn("'kbb_week.js'", (ext / "background.js").read_text(encoding="utf-8"))
        self.assertIn("kbbweek-run", (ext / "app_bridge.js").read_text(encoding="utf-8"))


class KbbShareTest(unittest.TestCase):
    """Доля от KBB: средняя покупка и ставка — «0,76 KBB»; шанс при ставке; уровень победителей прошлых торгов."""

    def test_row_shares(self) -> None:
        from lot_analyzer.bid import apply_to_rows
        costs = load_costs(COSTS)
        row = {"auction": "CarMax", "location": "Murrieta, CA", "year": "2018", "make": "Honda", "model": "Accord", "trim": "LX",
               "odometer_miles": "90000", "kbb_private_party_usd": "12000", "my_proxy_usd": "8400"}
        apply_to_rows([row], costs, estimator=None)
        self.assertEqual(row["share_base"], "KBB")
        self.assertAlmostEqual(float(row["market_share"]), float(row["market_estimate_usd"]) / 12000, places=2)
        self.assertEqual(row["my_bid_share"], "0.70")
        self.assertTrue(0 <= int(row["my_bid_win_pct"]) <= 100)
        higher = {**row, "my_proxy_usd": "11000"}
        apply_to_rows([higher], costs, estimator=None)
        self.assertGreater(int(higher["my_bid_win_pct"]), int(row["my_bid_win_pct"]))       # выше ставка — больше шанс
        nobid = {k: v for k, v in row.items() if k != "my_proxy_usd"}
        apply_to_rows([nobid], costs, estimator=None)
        self.assertEqual((nobid["my_bid_share"], nobid["my_bid_win_pct"]), ("", ""))

    def test_win_level(self) -> None:
        import datetime as dt
        from lot_analyzer import review
        forecasts, history = {}, {}
        for i in range(12):
            kbb = 8000 if i < 6 else 14000
            price = kbb * (0.70 if i < 6 else 0.86)
            vin = f"VIN{i:014d}"
            forecasts[f"{vin}|2026-11-09"] = {"vin": vin, "sale_day": "2026-11-09", "kbb_kind": "KBB", "kbb_private_party_usd": str(kbb),
                                              "market_estimate_usd": str(kbb * 0.76), "my_proxy_usd": str(kbb * 0.7) if i % 2 else ""}
            history[f"k{i}"] = {"vin": vin, "date": "2026-11-09", "outcome": "Sold", "price": str(price)}
        forecasts["X|2026-11-09"] = {"vin": "X", "sale_day": "2026-11-09", "kbb_kind": "≈", "kbb_estimate_usd": "9000"}     # прикидка — не считаем
        got = review.win_level(forecasts, history, today=dt.date(2026, 11, 11))
        self.assertEqual((got["day"], got["n"]), ("2026-11-09", 12))
        self.assertEqual((got["lo"]["median"], got["hi"]["median"]), (0.70, 0.86))
        self.assertEqual(got["program"]["median"], 0.76)
        self.assertEqual((got["mp"]["n"], got["mp"]["median"]), (6, 0.70))
        self.assertEqual(review.win_level(forecasts, history, today=dt.date(2026, 11, 11), minimum=20), {})     # мало машин — не показываем
        self.assertEqual(review.win_level(forecasts, history, today=dt.date(2027, 1, 30)), {})                  # старые торги — не показываем

    def test_window_shows_shares(self) -> None:
        for want in ("function bidShare(x)", "function winLevelBanner(d)", "function drawKbbWeek(d)", "winLevelBanner(d)+titleBidBanner(d)+notTakeBanner(d)", "${bidShare(x)}",
                     "x.market_share?", 'id="kbbweek"', "kbbweek-run"):
            self.assertIn(want, app.PAGE)


class RemoteAccessTest(unittest.TestCase):
    """Окно с телефона (Tailscale): вход по PIN, настройки и адреса расширения — только на Mac, кнопки — очередью расширению."""

    def setUp(self) -> None:
        from lot_analyzer import remote
        self.remote = remote
        remote._fails.clear()
        remote.take_commands()
        if remote.SETTINGS_PATH.exists():
            remote.SETTINGS_PATH.unlink()

    def serve(self, handler) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, url, body=None, headers=None):
        req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json", **(headers or {})})
        opener = urllib.request.build_opener(type("NoRedirect", (urllib.request.HTTPRedirectHandler,), {"redirect_request": lambda *a, **k: None}))
        try:
            with opener.open(req) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read()

    def test_without_pin(self) -> None:
        """Без PIN: одна кнопка «Включить» — телефон из вашей сети Tailscale заходит сразу; PIN — по желанию."""
        r = self.remote
        tmp = Path(tempfile.mkdtemp())
        phone = self.serve(app.make_remote_handler([tmp], COSTS, app.PageCache()))
        mac = self.serve(app.make_handler([tmp], COSTS, app.PageCache()))
        self.assertEqual(self.call(phone + "/")[0], 302)                                   # выключено — не пускает
        got = json.loads(self.call(mac + "/api/remote_settings", {"enabled": True})[2])
        self.assertTrue(got["enabled"] and not got["pin"])
        self.assertTrue(r.enabled())
        status, _, page = self.call(phone + "/")
        self.assertEqual(status, 200)                                                      # без PIN — сразу окно
        self.assertIn(b"const REMOTE=", page)
        self.assertEqual(self.call(phone + "/api/rows")[0], 200)
        self.assertEqual(self.call(phone + "/api/remote_settings", {"enabled": False})[0], 403)   # выключить — только на Mac
        self.call(mac + "/api/remote_settings", {"pin": "246813"})                          # PIN по желанию — тогда спросит
        self.assertEqual(self.call(phone + "/api/rows")[0], 401)
        self.call(mac + "/api/remote_settings", {"pin": ""})                                # убрали PIN — снова без него
        self.assertEqual(self.call(phone + "/api/rows")[0], 200)
        self.call(mac + "/api/remote_settings", {"enabled": False})
        self.assertFalse(r.enabled())
        self.assertEqual(self.call(phone + "/api/rows")[0], 401)
        for want in ('id="ron" onclick="remoteOn(true)"', "PIN — по желанию", "button[hidden],.btn[hidden],.tab[hidden]{display:none!important}"):
            self.assertIn(want, app.PAGE)

    def test_pin(self) -> None:
        r = self.remote
        self.assertEqual(r.set_pin("12a4"), "PIN — от 6 до 12 цифр")
        self.assertFalse(r.enabled())
        self.assertEqual(r.set_pin("246813"), "")
        self.assertTrue(r.enabled())
        self.assertNotIn("246813", r.SETTINGS_PATH.read_text(encoding="utf-8"))          # PIN не хранится открыто
        self.assertIsNone(r.login("111111"))
        token = r.login("246813")
        self.assertTrue(r.authorized(f"x=1; {r.COOKIE}={token}"))
        self.assertFalse(r.authorized(f"{r.COOKIE}=nope"))
        r.set_pin("135791")                                                               # новый PIN — старые входы недействительны
        self.assertFalse(r.authorized(f"{r.COOKIE}={token}"))
        self.assertEqual(r.set_pin(""), "")
        self.assertFalse(r.enabled())
        self.assertIn(r.tailscale_ip(), ("",) if not r.tailscale_ip() else (r.tailscale_ip(),))
        self.assertTrue(r.tailscale_ip() == "" or r.tailscale_ip().startswith("100."))

    def test_commands(self) -> None:
        r = self.remote
        self.assertEqual(r.add_command({"type": "rm -rf"}), "такой команды нет")
        self.assertTrue(r.add_command({"type": "open-bg", "url": "https://evil.example.com/"}))
        self.assertTrue(r.add_command({"type": "carfax-order", "vin": "123"}))
        self.assertEqual(r.add_command({"type": "auto-run", "which": "mon"}), "")
        self.assertEqual(r.add_command({"type": "open-bg", "url": "https://www.kbb.com/honda/accord/2018/#la=%5B%5D", "cars": "[]"}), "")
        got = r.take_commands({"version": "2.24", "auto": {"busy": False}, "secret": "x"})
        self.assertEqual([c["type"] for c in got], ["auto-run", "open-bg"])
        self.assertEqual(got[0]["which"], "mon")
        self.assertEqual(r.take_commands(), [])
        self.assertEqual(r.EXT_STATUS["version"], "2.24")
        self.assertNotIn("secret", r.EXT_STATUS)
        self.assertTrue(r.status()["ext"]["fresh"])

    def test_phone_window(self) -> None:
        r = self.remote
        tmp = Path(tempfile.mkdtemp())
        phone = self.serve(app.make_remote_handler([tmp], COSTS, app.PageCache()))
        mac = self.serve(app.make_handler([tmp], COSTS, app.PageCache()))
        status, headers, _ = self.call(phone + "/")
        self.assertEqual((status, headers.get("Location")), (302, "/login"))             # без входа — страница PIN
        self.assertEqual(self.call(phone + "/api/rows")[0], 401)
        self.assertEqual(self.call(phone + "/login")[0], 200)
        self.assertEqual(self.call(phone + "/api/login", {"pin": "000000"})[0], 401)       # PIN не задан
        r.set_pin("246813")
        self.assertEqual(self.call(phone + "/api/login", {"pin": "999999"})[0], 401)
        status, headers, _ = self.call(phone + "/api/login", {"pin": "246813"})
        self.assertEqual(status, 200)
        cookie = {"Cookie": headers["Set-Cookie"].split(";")[0]}
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        status, _, page = self.call(phone + "/", headers=cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"const REMOTE=", page)
        self.assertEqual(self.call(phone + "/api/rows", headers=cookie)[0], 200)
        # С телефона нельзя: настройки (PIN, отправка Claude, вход Carfax) и адреса расширения.
        self.assertEqual(self.call(phone + "/api/remote_settings", {"pin": ""}, cookie)[0], 403)
        self.assertEqual(self.call(phone + "/api/inbox", {"repo": "x"}, cookie)[0], 403)
        self.assertEqual(self.call(phone + "/api/vrp", {"email": "x"}, cookie)[0], 403)
        self.assertEqual(self.call(phone + "/api/kbb_week", {"action": "batch"}, {**cookie, "X-LA": "1"})[0], 403)
        self.assertEqual(self.call(phone + "/api/remote_poll", {}, {**cookie, "X-LA": "1"})[0], 403)
        self.assertTrue(r.enabled())
        # Кнопка с телефона → очередь → расширение на Mac забирает (только X-LA, только Mac).
        self.assertEqual(self.call(phone + "/api/remote_cmd", {"type": "kbbweek-run"}, cookie)[0], 200)
        self.assertEqual(self.call(mac + "/api/remote_poll", {"status": {"version": "2.24"}})[0], 403)
        status, _, body = self.call(mac + "/api/remote_poll", {"status": {"version": "2.24", "auto": {"state": {}, "busy": False, "places": {}}}}, {"X-LA": "1"})
        self.assertEqual([c["type"] for c in json.loads(body)["commands"]], ["kbbweek-run"])
        got = json.loads(self.call(phone + "/api/remote_status", headers=cookie)[2])
        self.assertTrue(got["ext"]["fresh"] and got["enabled"])
        # PIN задаётся только в окне на Mac
        status, _, body = self.call(mac + "/api/remote_settings", {"pin": "12"})
        self.assertEqual((status, json.loads(body)["pin_error"]), (400, "PIN — от 6 до 12 цифр"))

    def test_window_and_extension(self) -> None:
        for want in ("const REMOTE=", "if(REMOTE)window.addEventListener('message'", "/api/remote_cmd", 'id="remotebox"', "@media (max-width:760px)",
                     "#rows tr{display:grid", ".remote .maconly,.remote #extstate{display:none!important}", "if(!a||REMOTE||"):
            self.assertIn(want, app.PAGE)
        ext = ROOT / "tools" / "kbb_extension"
        self.assertIn("'remote_cmd.js'", (ext / "background.js").read_text(encoding="utf-8"))
        self.assertIn("function laCarfaxOrder(vin, auto)", (ext / "background.js").read_text(encoding="utf-8"))
        code = (ext / "remote_cmd.js").read_text(encoding="utf-8")
        for fn in ("autoRun", "kwTick", "photosStart", "laCarfaxOrder", "joinRun", "joinGet", "joinPut"):
            self.assertIn(fn, code)
        self.assertNotRegex(code.split("RC_OPEN = ")[1].split(";")[0], r"\.\*")         # с телефона открываются только kbb.com и CarMax
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], app.EXTENSION_VERSION)
        android = ROOT / "tools" / "android_voice" / "app" / "src" / "main"
        self.assertIn('id="macbtn"', (android / "assets" / "index.html").read_text(encoding="utf-8"))
        self.assertIn("public void open(String url)", (android / "java" / "com" / "lotanalyzer" / "voice" / "MainActivity.java").read_text(encoding="utf-8"))
        # 07.12: «📷 Скан VIN» / «⌨ VIN или лот» — сначала проверка связи с Mac (6 с) и понятное «что включить»; страница Mac
        # не загрузилась — назад в приложение с причиной, а не системная «Веб-страница недоступна»
        js = (android / "assets" / "app.js").read_text(encoding="utf-8")
        for part in ("async function macReachable(base)", "mode: \"no-cors\"", "window.onMacError", "Доступ с телефона: вкл", "Открыть всё равно"):
            self.assertIn(part, js)
        self.assertIn('id="scanstate"', (android / "assets" / "index.html").read_text(encoding="utf-8"))
        self.assertNotIn('(c.vin || "").slice(-6)].join(" ").toLowerCase().includes(q)', js)              # поиск — по всему VIN
        self.assertIn("🔎 Найти «", js)                                                                    # нет в списке — найти на Mac
        java = (android / "java" / "com" / "lotanalyzer" / "voice" / "MainActivity.java").read_text(encoding="utf-8")
        self.assertIn("public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err)", java)
        self.assertIn('send("onMacError", desc)', java)

    def test_tacoma_popular(self) -> None:
        from lot_analyzer import popular
        costs = load_costs(COSTS)
        self.assertTrue(popular.is_popular({"make": "Toyota", "model": "Tacoma", "trim": "SR5 Double Cab", "year": "2016"}, costs))
        self.assertTrue(popular.is_popular({"make": "Honda", "model": "Odyssey", "trim": "EX-L", "year": "2014"}, costs))
        self.assertTrue(popular.is_popular({"make": "Toyota", "model": "Sienna", "trim": "LE 8-Passenger", "year": "2017"}, costs))
        self.assertTrue(popular.is_popular({"make": "Honda", "model": "Odyssey", "trim": "Touring", "year": "2019"}, {}))   # и без costs.json
        self.assertFalse(popular.is_popular({"make": "Toyota", "model": "Tundra", "year": "2016"}, costs))
        self.assertTrue(popular.is_popular({"make": "Honda", "model": "Fit", "trim": "EX", "year": "2015"}, costs))      # 14.12
        self.assertTrue(popular.is_popular({"make": "Honda", "model": "Fit", "trim": "Sport", "year": "2009"}, {}))


class CarfaxOnlineTest(unittest.TestCase):
    """Carfax напрямую: отчёт на Carfax Online (carfaxonline.com/vhr/<VIN>) с входом в Chrome; текст — в программу."""

    REPORT = ("CARFAX Vehicle History Report for this 2016 HONDA CIVIC EX: 19XFC2F7XGE000001\nCARFAX 1-Owner vehicle\n"
              "No accidents or damage reported to CARFAX\nPersonal vehicle\nOwned in: California\n"
              + "\n".join(f"{m}/2019 Vehicle serviced - Oil and filter changed, Honda dealer, Los Angeles, CA" for m in range(1, 30)))

    def test_link_names(self) -> None:
        """Ссылки в графе Carfax подписаны понятно: «Открыть Carfax ↗», «PDF Carfax ↗» (рядом есть «Открыть лот ↗»)."""
        self.assertIn(">Открыть Carfax ↗</a>", app.PAGE)
        self.assertIn(">PDF Carfax ↗</a>", app.PAGE)
        self.assertNotIn(">открыть ↗</a>", app.PAGE)

    def test_report_text(self) -> None:
        from lot_analyzer import carfax
        vin = "19XFC2F7XGE000001"
        rec = carfax.save(vin, "https://www.carfaxonline.com/vhr/" + vin, self.REPORT)
        self.assertIn("No accidents", rec["line"])
        self.assertFalse((carfax.PDF_DIR / f"{vin}.txt").exists())                     # копии текста больше нет
        row = {"vin": vin}
        carfax.attach([row])
        self.assertEqual(row["carfax_url"], "https://www.carfaxonline.com/vhr/" + vin)
        self.assertNotIn("carfax_txt", row)
        self.assertNotIn("текст ↗", app.PAGE)

    def test_extension_uses_carfax_online(self) -> None:
        ext = ROOT / "tools" / "kbb_extension"
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        block = next(c for c in manifest["content_scripts"] if "carfax_online.js" in c["js"])
        self.assertIn("https://www.carfaxonline.com/*", block["matches"])
        self.assertFalse(block.get("all_frames"))                                   # только сама вкладка, не рамки внутри
        self.assertEqual(manifest["version"], app.EXTENSION_VERSION)
        bg = (ext / "background.js").read_text(encoding="utf-8")
        self.assertIn("var CFO_REPORT = 'https://www.carfaxonline.com/vhr/';", bg)
        self.assertIn("msg.type === 'cfo-job'", bg)
        self.assertIn("carfaxonline|carfaxfordealers", bg)
        self.assertNotIn("vin-reports-pro.com/pro#la-carfax", bg)
        page = (ext / "carfax_online.js").read_text(encoding="utf-8")
        self.assertNotRegex(page, r"\.click\(\)")                                       # на сайте ничего не нажимает
        self.assertIn("Carfax Online", app.PAGE.split("const CF_TEXT=")[1].split(";")[0])
        self.assertIn('hidden id="vrpbtn"', app.PAGE)


class CarfaxInspectTest(unittest.TestCase):
    """Повреждения по Carfax — в списке на осмотр, на телефоне и в окне: что и куда смотреть."""

    REPORT = ("CARFAX Vehicle History Report for this 2018 HONDA ACCORD LX: 1HGCV1F10JA000003\n2 Previous owners\n"
              "Accident reported: Moderate damage\nPoint of Impact: Front\nAirbags were deployed\n"
              "Owned in the following states/provinces Ohio California Estimated miles per year\n"
              + "\n".join(f"{m}/2020 Vehicle serviced, Honda dealer, Columbus, OH" for m in range(1, 30)))

    def test_points_everywhere(self) -> None:
        from lot_analyzer import carfax, inspection, voice
        vin = "1HGCV1F10JA000003"
        rec = carfax.save(vin, "https://www.carfaxonline.com/vhr/" + vin, self.REPORT)
        points = carfax.inspect_points(rec["summary"])
        self.assertTrue(any("Удар спереди" in p and "капот" in p for p in points))
        self.assertTrue(any("Подушки сработали" in p for p in points))
        self.assertTrue(any("Ohio" in p and "ржавчина" in p for p in points))
        row = {"vin": vin, "year": "2018", "make": "Honda", "model": "Accord", "lot_number": "A/3", "auction": "CarMax", "location": "Murrieta, CA",
               "sale_date": "Nov 16, 9:00am PT", "inspect_manual": "да", "odometer_miles": "90000"}
        carfax.attach([row])
        self.assertEqual(row["carfax_check"].split("\n"), points)
        page = inspection.render_html([row])
        self.assertIn("<b>Смотреть:</b>", page)
        self.assertIn("Удар спереди", page)
        self.assertEqual(voice.car_of(row)["carfax_check"], points)
        self.assertIn("carfax_check", app.COLUMNS)
        self.assertIn("x.carfax_check?", app.PAGE)
        android = ROOT / "tools" / "android_voice" / "app" / "src" / "main" / "assets"
        self.assertIn("c.carfax_check", (android / "app.js").read_text(encoding="utf-8"))
        clean = carfax.parse("CARFAX Vehicle History Report\nCARFAX 1-Owner\nNo accidents or damage reported to CARFAX\nOwned in: California\n" + "x " * 800)
        self.assertEqual(carfax.inspect_points(clean), [])                               # чистая машина — ничего лишнего


class InspectButtonTest(unittest.TestCase):
    """«На осмотр»: зелёная сразу (без пересчёта всех машин); машины, уже попавшие в список сами (KBB, ставка), — тоже
    зелёные; «убрать» помнится — по KBB машина не возвращается."""

    def test_reasons(self) -> None:
        from lot_analyzer import inspection
        car = {"auction": "CarMax", "vin": "V1", "year": "2018", "make": "Toyota", "model": "Camry", "lot_number": "A/3",
               "location": "Murrieta, CA", "kbb_private_party_usd": "15000"}
        from unittest import mock
        with mock.patch.object(inspection, "VISIT_PLACES", _REAL_VISIT_PLACES):
            self.assertEqual(inspection.on_list(car), "просчитана (KBB)")
            self.assertEqual(inspection.on_list(dict(car, inspect_off="2026-11-14")), "")              # убрали сами
            self.assertEqual(inspection.on_list(dict(car, inspect_off="2026-11-14", my_proxy_usd="9000")), "ставка")
            self.assertEqual(inspection.on_list(dict(car, location="Las Vegas, NV")), "")              # туда не ездите
            self.assertEqual(inspection.on_list(dict(car, location="Las Vegas, NV", inspect_manual="2026-11-14")), "вручную из программы")
        self.assertIn("insp_why", app.window_row(dict(car), load_costs(COSTS)))

    def test_fast_mark(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        pages, costs, cache = app.find_pages([tmp], 10 ** 6), load_costs(COSTS), app.PageCache()
        with mock.patch.object(app, "MANUAL_PATH", tmp / "inspect_manual.json"), mock.patch.object(app, "REJECTED_PATH", tmp / "rejected.json"):
            app._ROWS_MEMO.clear()
            app._ROWS_COSTS.clear()
            vin = next(r["vin"] for r in app.search_rows(pages, cache, costs, "") if r.get("vin"))
            real = app._search_rows
            app._search_rows = lambda *a, **k: (_ for _ in ()).throw(AssertionError("пересчёт всех машин"))
            try:
                self.assertTrue(app.mark_inspect(vin, True, "car"))
                row = next(r for r in app.search_rows(pages, cache, costs, "") if r.get("vin") == vin)
                self.assertTrue(row.get("inspect_manual"))
                self.assertEqual(app.window_row(row, costs)["insp_why"], "вручную из программы")
                self.assertTrue(app.mark_inspect(vin, False))
                row = next(r for r in app.search_rows(pages, cache, costs, "") if r.get("vin") == vin)
            finally:
                app._search_rows = real
            self.assertFalse(row.get("inspect_manual"))
            self.assertTrue(row.get("inspect_off"))
            app._ROWS_MEMO.clear()
            app._ROWS_COSTS.clear()
            full = next(r for r in app.search_rows(pages, cache, costs, "") if r.get("vin") == vin)    # заново — то же
            self.assertEqual((full.get("inspect_manual", ""), bool(full.get("inspect_off"))), ("", True))
        app._ROWS_MEMO.clear()
        app._ROWS_COSTS.clear()
        # окно: кнопка зеленеет сразу, не дожидаясь ответа программы
        self.assertIn("render(lastData)}", app.PAGE.split("async function inspectAdd")[1].split("try{")[0])
        self.assertIn("${x.insp_why?`<button type=\"button\" class=\"tab on\"", app.PAGE)

class CarfaxAutoTest(unittest.TestCase):
    """Carfax сам: машине с KBB (любым, при любой цене) расширение по очереди открывает отчёт на Carfax Online."""

    def setUp(self) -> None:
        from unittest import mock
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(app, "CARFAX_AUTO_PATH", self.tmp / "carfax_auto.json")
        self.patch.start()
        self.patch_login = mock.patch.object(app, "CARFAX_LOGIN_PATH", self.tmp / "carfax_login.json")
        self.patch_login.start()
        app.CARFAX_STATUS.clear()
        app.CARFAX_AUTO_RECENT.clear()

    def tearDown(self) -> None:
        self.patch.stop()
        self.patch_login.stop()
        app.CARFAX_STATUS.clear()
        app.CARFAX_AUTO_RECENT.clear()

    @staticmethod
    def car(vin: str, **kw) -> dict:
        return {"vin": vin, "year": "2018", "make": "Toyota", "model": "Camry", "kbb_private_party_usd": "14000",
                "sale_date": "Nov 16", **kw}

    def test_queue(self) -> None:
        rows = [self.car("4T1B11HK1JU000001", sale_date="Nov 17"), self.car("4T1B11HK1JU000002"),
                self.car("4T1B11HK1JU000003", carfax="1 владелец"),                     # Carfax уже есть
                self.car("4T1B11HK1JU000004", kbb_private_party_usd=""),               # KBB нет
                self.car("4T1B11HK1JU000005", kbb_private_party_usd="9000", kbb_from_window_field="1"),
                self.car("4T1B11HK1JU000006", passed="1"), self.car("4T1B11HK1JU000007", rejected="2026-11-14"),
                self.car("4T1B11HK1JU000008", inspect_off="2026-11-14"),
                self.car("4T1B11HK1JU000009", kbb_private_party_usd="3500", calc_verdict="ПРОПУСТИТЬ: рама")]   # любая цена, любой вердикт
        costs = load_costs(COSTS)
        self.assertEqual(costs["carfax_auto"]["on"], True)
        t = 1_800_000_000.0
        first = app.carfax_next(rows, costs, now=t)
        self.assertEqual(first["vin"], "4T1B11HK1JU000002")                  # ближайшие торги — первыми
        self.assertEqual(first["left"], 2)
        app.CARFAX_STATUS[first["vin"]] = {"status": "opened", "at": t + 1}
        self.assertEqual(app.carfax_next(rows, costs, now=t + 30)["why"], "busy")          # по одной
        app.CARFAX_STATUS[first["vin"]] = {"status": "done", "at": t + 10}
        self.assertEqual(app.carfax_next(rows, costs, now=t + 15)["why"], "busy")          # пауза между отчётами (20 с)
        second = app.carfax_next(rows, costs, now=t + 45)
        third = app.carfax_next(rows, costs, now=t + 70)
        self.assertEqual({second["vin"], third["vin"]}, {"4T1B11HK1JU000001", "4T1B11HK1JU000009"})
        self.assertEqual(app.carfax_next(rows, costs, now=t + 100)["why"], "done")         # повтор — не раньше чем через 2 часа
        self.assertEqual(app.load_carfax_auto()["4T1B11HK1JU000002"]["n"], 1)
        # вход: пауза, пока не войдёте (сколько бы ни прошло — новых вкладок нет)
        app.set_carfax_login(True, "Carfax просит подтвердить вход по телефону (код)")
        later = t + app.CARFAX_AUTO_RETRY + 300
        self.assertEqual(app.carfax_next(rows, costs, now=t + 300)["why"], "login")
        self.assertEqual(app.carfax_next(rows, costs, now=later + 86400)["why"], "login")
        self.assertEqual(app.carfax_auto_summary(rows, costs)["why"], "login")
        app.set_carfax_login(False)
        self.assertNotEqual(app.carfax_next(rows, costs, now=later)["why"], "login")
        # три ошибки подряд — пауза на час
        app.CARFAX_STATUS.clear()
        app.CARFAX_AUTO_RECENT[:] = ["A" * 17, "B" * 17, "C" * 17]
        for v in app.CARFAX_AUTO_RECENT:
            app.CARFAX_STATUS[v] = {"status": "error", "at": later}
        self.assertEqual(app.carfax_next(rows, costs, now=later + 60)["why"], "errors")
        self.assertNotEqual(app.carfax_next(rows, costs, now=later + 3700)["why"], "errors")
        # выключено, лимит за сутки
        self.assertEqual(app.carfax_next(rows, {"carfax_auto": {"on": False}}, now=later + 9000)["why"], "off")
        self.assertEqual(app.carfax_next(rows, {"carfax_auto": {"per_day": 1}}, now=later + 3800)["why"], "limit")
        summary = app.carfax_auto_summary(rows, costs)
        self.assertEqual((summary["kbb"], summary["have"]), (4, 1))

    def test_extension(self) -> None:
        ext = ROOT / "tools" / "kbb_extension"
        auto = (ext / "carfax_auto.js").read_text(encoding="utf-8")
        self.assertIn("/api/carfax_next", auto)
        self.assertIn("'X-LA': '1'", auto)
        self.assertIn("laCarfaxOrder(d.vin, true)", auto)
        self.assertNotIn(".click(", auto)
        self.assertIn("'carfax_auto.js'", (ext / "background.js").read_text(encoding="utf-8"))
        online = (ext / "carfax_online.js").read_text(encoding="utf-8")
        self.assertNotIn(".click(", online)
        self.assertNotIn(".value =", online)                                  # ничего не вводит на сайте (вход — только вы)
        self.assertNotIn(".submit(", online)
        self.assertIn("function drawCarfaxAuto(d)", app.PAGE)
        self.assertIn('<div id="cfauto"', app.PAGE)

    def test_login_pause_until_signed_in(self) -> None:
        """Carfax попросил вход / код по телефону → пауза (переживает перезапуск); вошли / пришёл отчёт → дальше."""
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path: str, body: dict) -> dict:
            req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                         headers={"X-LA": "1", "Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req).read())
        rows = [self.car("4T1B11HK1JU000001")]
        costs = load_costs(COSTS)
        try:
            self.assertFalse(app.load_carfax_login()["need"])
            post("/api/carfax_status", {"vin": "4T1B11HK1JU000001", "status": "login", "note": "Carfax просит подтвердить вход по телефону (код)"})
            state = app.load_carfax_login()
            self.assertTrue(state["need"])
            self.assertIn("телефону", state["note"])
            self.assertTrue(json.loads((self.tmp / "carfax_login.json").read_text(encoding="utf-8"))["need"])   # на диске — после перезапуска тоже
            self.assertEqual(app.carfax_next(rows, costs, now=time.time() + 10 * 3600)["why"], "login")
            self.assertTrue(json.loads(urllib.request.urlopen(base + "/api/rows").read())["carfax_login"]["need"])   # окно видит
            post("/api/carfax_status", {"vin": "4T1B11HK1JU000001", "status": "opened"})
            self.assertTrue(app.load_carfax_login()["need"])                 # страница открылась — это ещё не вход
            post("/api/carfax_status", {"signed_in": True})                  # вы вошли на Carfax Online
            self.assertFalse(app.load_carfax_login()["need"])
            self.assertEqual(app.carfax_next(rows, costs)["why"], "busy")      # пауза снята; отчёт ещё открывается — по одному
            app.CARFAX_STATUS.clear()
            self.assertEqual(app.carfax_next(rows, costs)["vin"], "4T1B11HK1JU000001")
            post("/api/carfax_status", {"vin": "4T1B11HK1JU000001", "status": "login"})
            self.assertTrue(app.load_carfax_login()["need"])
            post("/api/carfax_status", {"vin": "4T1B11HK1JU000001", "status": "done"})   # отчёт открылся — вход есть
            self.assertFalse(app.load_carfax_login()["need"])
        finally:
            server.shutdown()

    def test_window_login_banner(self) -> None:
        page = app.PAGE
        self.assertIn("Carfax: нужен вход", page)
        self.assertIn("function carfaxLogin()", page)
        self.assertIn("type:'carfax-login'", page)
        self.assertIn("queued:", page.split("const CF_TEXT=")[1].split("};")[0])
        bridge = (ROOT / "tools" / "kbb_extension" / "app_bridge.js").read_text(encoding="utf-8")
        self.assertIn("type: 'carfax-login'", bridge)

    def test_extension_one_tab(self) -> None:
        """Вкладка Carfax — одна; вход на auth.carfax.com — тоже видим; готово / не вышло — закрываем; зависшие — убираем."""
        ext = ROOT / "tools" / "kbb_extension"
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        block = next(c for c in manifest["content_scripts"] if "carfax_online.js" in c["js"])
        self.assertIn("https://auth.carfax.com/*", block["matches"])
        for host in ("https://www.carfaxonline.com/*", "https://auth.carfax.com/*"):
            self.assertIn(host, manifest["host_permissions"])
        bg = (ext / "background.js").read_text(encoding="utf-8")
        order = bg.split("function laCarfaxOrder(vin, auto)")[1].split("\n}\n")[0]
        self.assertIn("await cfoCurrent()", order)                           # открыта — вторую не открываем
        self.assertIn("CFO_QUEUE", order)                                      # кнопка — в очередь
        self.assertIn("chrome.tabs.onRemoved.addListener", bg)
        self.assertIn("chrome.runtime.onStartup.addListener(cfoCleanup)", bg)
        self.assertIn("cfoClose(tabId)", bg.split("function cfoTabEvent")[1].split("\n}\n")[0])
        self.assertIn("4 * 60000", bg)
        auto = (ext / "carfax_auto.js").read_text(encoding="utf-8")
        tick = auto.split("function laCarfaxAutoTick()")[1].split("\n}\n")[0]
        self.assertLess(tick.index("cfoCurrent()"), tick.index("/api/carfax_next"))   # сначала — нет ли открытой вкладки
        online = (ext / "carfax_online.js").read_text(encoding="utf-8")
        self.assertIn("accountprotection", online)
        self.assertIn("auth0", online)
        self.assertIn("carfax-signed-in", online)

    def test_endpoint_needs_extension(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}/api/carfax_next"
        try:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(urllib.request.Request(base, data=b"{}", method="POST"))
            self.assertEqual(err.exception.code, 403)
            req = urllib.request.Request(base, data=b"{}", method="POST", headers={"X-LA": "1", "Content-Type": "application/json"})
            self.assertEqual(json.loads(urllib.request.urlopen(req).read())["vin"], "")      # страниц нет — заказывать нечего
        finally:
            server.shutdown()

class NearPlacesTest(unittest.TestCase):
    """«📍 До 100 миль от 92620»: ближние площадки одним нажатием (costs.json: near_places)."""

    def test_near(self) -> None:
        costs = load_costs(COSTS)
        places = [["CarMax Murrieta", 120], ["CarMax Vegas", 80], ["Manheim California", 300], ["CarMax El Mirage", 40],
                  ["CarMax Oxnard", 60], ["CarMax Fresno", 50], ["Manheim — у продавца (не на площадке)", 9], ["CarMax Chino", 70]]
        near = app.near_places(places, costs)
        self.assertEqual((near["zip"], near["radius"]), ("92620", 100))
        self.assertEqual([p for p, _, _ in near["places"]],
                         ["Manheim California", "CarMax Chino", "CarMax Murrieta", "CarMax Oxnard"])   # ближние — первыми; El Mirage — AZ
        self.assertEqual(app.near_places(places, {**costs, "near_places": {**costs["near_places"], "radius_miles": 60}})["places"][-1][0],
                         "CarMax Murrieta")
        self.assertIn("function toggleNear(names)", app.PAGE)
        self.assertIn("+nearBtn(d)+", app.PAGE)

class KbbBmwRetryTest(unittest.TestCase):
    """Попытки KBB для BMW до исправления (искались как «535i» вместо «5 Series») не считаются — KBB возьмётся заново."""

    def test_old_bmw_tries_forgotten(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        before, after = app.KBB_BMW_FIXED_AT - 3600, app.KBB_BMW_FIXED_AT + 3600
        (tmp / "kbb_week.json").write_text(json.dumps({"asked": {
            "WBA5B3C50ED000001": {"n": 2, "at": before}, "WBA5B3C50ED000002": {"n": 2, "at": after},
            "2HGFC2F50JH000003": {"n": 2, "at": before}, "55SWF4JB0GU000004": {"n": 2, "at": app.KBB_MB_FIXED_AT - 60}}}), encoding="utf-8")
        with mock.patch.object(app, "KBB_WEEK_PATH", tmp / "kbb_week.json"), mock.patch.object(app.time, "time", return_value=after + 60):
            got = app.load_kbb_week()
        self.assertEqual(sorted(got), ["2HGFC2F50JH000003", "WBA5B3C50ED000002"])

class ListOrderTest(unittest.TestCase):
    """«По выгоде»: одним списком по «Прибыль по средней» (и с настоящим KBB, и с прикидкой), под чертой — что
    программа брать не советует, в самом низу — без титула на руках. Раньше список шёл двумя кусками."""

    def test_order(self) -> None:
        def car(name, verdict, profit):
            return {"vin": name, "group": "popular", "calc_verdict": verdict, "calc_profit_market_usd": profit}
        rows = [car("real3000", "МОЖНО до $9,000", "3000"), car("est5000", "НУЖЕН KBB: предварительно до $12,000 (прикидка)", "5000"),
                car("skip9000", "ПРОПУСТИТЬ: повреждение рамы / кузова", "9000"), car("risk4000", "РИСК: рама; МОЖНО до $8,000", "4000"),
                car("branded9500", "ПРОПУСТИТЬ: брендированный титул (salvage/rebuilt/lemon…)", "9500"), car("bad100", "НЕВЫГОДНО: потолок ниже", "100"),
                car("real-500", "ОСМОТР: до $7,000, если дефект не подтвердится", "-500"), car("noprofit", "МОЖНО до $5,000", "")]
        got = [r["vin"] for r in sorted(rows, key=app.list_order)]
        self.assertEqual(got, ["est5000", "risk4000", "real3000", "real-500", "noprofit", "skip9000", "bad100", "branded9500"])
        self.assertEqual([app.list_tier(r) for r in rows], [0, 0, 1, 0, 2, 1, 0, 0])
        # брендированный титул — внизу и при «РИСК» (есть KBB); без титула на руках — в общем списке
        self.assertEqual(app.list_tier(car("x", "РИСК: брендированный титул (salvage/rebuilt/lemon…); МОЖНО до $7,000", "6000")), 2)
        self.assertEqual(app.list_tier(car("y", "МОЖНО до $9,000; нет титула на руках — продать нельзя, пока не пришлют", "3000")), 0)
        self.assertEqual(app.list_tier(car("z", "ПРОПУСТИТЬ: повреждение рамы / кузова, нет титула на руках", "3000")), 1)
        self.assertIn("sepRow(x,seenTier)+", app.PAGE)
        # TMU — в самом низу, к брендированному титулу; KBB, Carfax и осмотр — нет
        tmu = car("tmu", "МОЖНО до $9,000; ⚠ TMU — пробег не подтверждён", "7000")
        tmu["tmu"] = "1"
        self.assertEqual(app.list_tier(tmu), 2)
        self.assertEqual({r["vin"] for r in sorted(rows + [tmu], key=app.list_order)[-2:]}, {"tmu", "branded9500"})   # обе — в самом низу
        from lot_analyzer import inspection
        self.assertEqual(inspection.why(dict(tmu, kbb_private_party_usd="12000", auction="CarMax")), "")
        self.assertEqual(inspection.why(dict(tmu, my_proxy_usd="5000")), "ставка")
        self.assertFalse(app.carfax_auto_pool(dict(tmu, kbb_private_party_usd="12000")))
        # «РИСК: повреждение рамы / кузова» — тоже кандидат «KBB на неделю»; другие «РИСК» — нет
        cand = {"vin": "V9", "year": "2018", "make": "Nissan", "model": "Altima", "odometer_miles": "90000", "popular": "1"}
        self.assertTrue(app.kbb_week_pool(dict(cand, calc_verdict="РИСК: повреждение рамы / кузова; МОЖНО до $8,000", risk_soft="1")))
        self.assertFalse(app.kbb_week_pool(dict(cand, calc_verdict="РИСК: затопление; МОЖНО до $8,000", risk_soft="")))
        self.assertFalse(app.kbb_week_pool(dict(cand, calc_verdict="МОЖНО до $8,000", tmu="1")))
        self.assertFalse(app.kbb_week_pool(dict(cand, calc_verdict="МОЖНО до $8,000", tmu="1", all_in="1")))
        self.assertIn("const TIER_SEP=", app.PAGE)

class PageDiskCacheTest(unittest.TestCase):
    """Разобранные страницы — на диске: новая версия программы (новый процесс) не разбирает их заново."""

    def test_disk_cache(self) -> None:
        from unittest import mock
        tmp = Path(tempfile.mkdtemp())
        page = tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html"
        shutil.copy(FIXTURES / "carmax_watchlist.html", page)
        disk = tmp / "page_cache"
        first = app.PageCache(disk=disk).rows(page)
        self.assertTrue(first)
        self.assertEqual(len(list(disk.glob("*.json.gz"))), 1)
        fresh = app.PageCache(disk=disk)                                   # «новая версия программы»
        with mock.patch.object(app, "parse_page", side_effect=AssertionError("разбор заново")):
            self.assertEqual(fresh.rows(page), first)
        time.sleep(0.01)
        page.write_text(page.read_text(encoding="utf-8") + "\n", encoding="utf-8")   # файл поменялся — разбор заново
        self.assertEqual(len(app.PageCache(disk=disk).rows(page)), len(first))
        self.assertEqual(len(list(disk.glob("*.json.gz"))), 2)
        with mock.patch.object(app, "_PARSER_STAMP", ["другой-разбор"]):     # поменялся код разбора — разбор заново
            with mock.patch.object(app, "parse_page", side_effect=RuntimeError("битая страница")) as parse:
                rows = app.PageCache(disk=disk).rows(page)
            self.assertTrue(parse.called)
            self.assertIn("не разобрано", rows[0]["needs_review"])
        self.assertEqual(len(list(disk.glob("*.json.gz"))), 2)               # неразобранное на диск не пишется
        old = time.time() - 40 * 86400
        for item in disk.glob("*.json.gz"):
            os.utime(item, (old, old))
        with mock.patch.object(app, "PAGE_CACHE_DIR", disk):
            self.assertEqual(app.prune_page_cache(), 2)

    def test_load_status_and_takeover(self) -> None:
        """Окно видит ход разбора страниц; новая версия закрывает и зависшую старую (только нашу программу)."""
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        cache = app.PageCache(disk=tmp / "page_cache")
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, cache))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            before = json.loads(urllib.request.urlopen(base + "/api/load_status").read())
            urllib.request.urlopen(base + "/api/rows").read()
            after = json.loads(urllib.request.urlopen(base + "/api/load_status").read())
        finally:
            server.shutdown()
        self.assertEqual((before["pending"], after["pending"]), (before["total"], 0))
        self.assertGreaterEqual(before["total"], 1)
        self.assertIn("if(!loadOn)return;", app.PAGE)
        self.assertIn("loadWatch(true)", app.PAGE)
        self.assertEqual(app._our_pids(1), [])                                 # порт свободен — закрывать нечего
        src = (ROOT / "lot_analyzer" / "app.py").read_text(encoding="utf-8")
        self.assertIn('if "lot_analyzer" in command:', src)                    # чужие программы на порту не трогаем

    def test_prewarm_parallel(self) -> None:
        """Первый разбор — в фоне, в отдельных процессах: готовое ложится на диск, окно берёт оттуда."""
        from lot_analyzer import prewarm
        tmp = Path(tempfile.mkdtemp())
        pages = []
        for i in range(3):
            page = tmp / f"CarMax_Member_Dashboard_2026-09-29_143{i}.html"
            shutil.copy(FIXTURES / "carmax_watchlist.html", page)
            pages.append(page)
        cache = app.PageCache(disk=tmp / "page_cache")
        thread = prewarm.start(pages, cache, workers=2)
        self.assertIsNotNone(thread)
        thread.join(240)
        self.assertEqual(cache.pending(pages), 0)
        self.assertIsNone(prewarm.start(pages, cache))                          # всё уже на диске — нечего делать

    def test_parse_modules_exist(self) -> None:
        here = ROOT / "lot_analyzer"
        for name in app._PARSE_MODULES:
            self.assertTrue((here / f"{name}.py").exists(), name)
        self.assertEqual(len(app._parser_stamp()), 16)

class KeyAndCameraTest(unittest.TestCase):
    """Oceanside: «🔑 Нужен ключ» у машин с кнопкой Start/Stop (по VIN NHTSA или по осмотру такой же машины);
    камера заднего вида — отметка с осмотра или подсказка."""

    def test_key_and_camera(self) -> None:
        from unittest import mock
        from lot_analyzer import inspection, vin_features, voice
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(vin_features, "CACHE_PATH", tmp / "vin_features.json"), mock.patch.object(vin_features, "START_PATH", tmp / "start_types.json"):
            got = vin_features.decode(["JTNB11HK0J3000001", "1HGCR2F38DA000002", "bad"], fetch=lambda batch: [
                {"VIN": "JTNB11HK0J3000001", "KeylessIgnition": "Standard", "RearVisibilitySystem": "Standard"},
                {"VIN": "1HGCR2F38DA000002", "KeylessIgnition": "", "RearVisibilitySystem": ""}])
            self.assertEqual(got, 2)
            camry = {"vin": "JTNB11HK0J3000001", "year": "2018", "make": "Toyota", "model": "Camry", "trim": "XSE", "location": "Oceanside, CA"}
            accord = {"vin": "1HGCR2F38DA000002", "year": "2013", "make": "Honda", "model": "Accord", "trim": "LX", "location": "Oceanside, CA"}
            self.assertIn("Нужен ключ", vin_features.key_note(camry))
            self.assertIn("по VIN", vin_features.key_note(camry))
            self.assertEqual(vin_features.key_note(dict(camry, location="Murrieta, CA")), "")        # только Oceanside
            self.assertIn("🔑? Кнопка или ключ — не знаю", vin_features.key_note(accord))            # неизвестно — так и пишем
            self.assertEqual(vin_features.key_note(dict(accord, year="2007")), "")                    # старая — без пометки
            # 05.12, A/15 Oceanside: 2014 Mazda6 Grand Touring — NHTSA молчит, а кнопка есть (справочник моделей)
            mazda6 = {"vin": "JM1GJ1W61E1000001", "year": "2014", "make": "Mazda", "model": "Mazda6", "trim": "I Grand Touring",
                      "location": "Oceanside, CA"}
            self.assertIn("Нужен ключ", vin_features.key_note(mazda6))
            self.assertIn("Mazda6 с 2014", vin_features.key_note(mazda6))
            self.assertEqual(vin_features.start_type(dict(mazda6, year="2013"))[0], "")               # до 2014 — не знаем
            prius = {"vin": "X", "year": "2012", "make": "Toyota", "model": "Prius", "trim": "Four", "location": "Oceanside, CA"}
            self.assertIn("кнопка POWER", vin_features.key_note(prius))
            self.assertIn("гибрид", vin_features.key_note(dict(prius, model="Avalon Hybrid", trim="XLE Touring", year="2013")))
            self.assertIn("гибрид", vin_features.key_note(dict(prius, make="Lexus", model="CT 200h", trim="Base")))
            self.assertIn("ключ-карта", vin_features.key_note(dict(prius, make="Tesla", model="Model 3", trim="Long Range", year="2019")))
            # 05.12: A/172 Oceanside — 2011 Lexus IS 250, A/175 — 2015 Mazda3 i Grand Touring
            self.assertIn("Lexus IS", vin_features.key_note(dict(prius, make="Lexus", model="IS", trim="250 Base", year="2011")))
            self.assertIn("Mazda3", vin_features.key_note(dict(prius, make="Mazda", model="Mazda3", trim="I Grand Touring", year="2015")))
            self.assertIn("CX-5", vin_features.key_note(dict(prius, make="Mazda", model="CX-5", trim="2016.5 Touring", year="2016")))
            self.assertEqual(vin_features.start_type(dict(prius, make="Mazda", model="CX-5", trim="Sport", year="2015"))[0], "")
            self.assertEqual(vin_features.start_type(dict(prius, make="Lexus", model="ES", trim="330 Base", year="2004"))[0], "")
            self.assertIn("Leaf", vin_features.key_note(dict(prius, make="Nissan", model="Leaf", trim="SV", year="2013")))
            # похожие машины: та же модель и комплектация соседнего года (решает ближайший), та же модель ±1 год — единогласно
            crv = {"vin": "X1", "year": "2014", "make": "Honda", "model": "CR-V", "trim": "EX", "location": "Oceanside, CA"}
            vin_features.learn(crv, ["Ключ в замке"])
            vin_features.learn(dict(crv, vin="X2", year="2015"), ["Кнопка Start/Stop"])
            self.assertEqual(vin_features.start_type(dict(crv, vin="X3", year="2013")), ("key", "по осмотру такой же машины соседнего года"))
            self.assertEqual(vin_features.start_type(dict(crv, vin="X4", year="2016"))[0], "push")
            self.assertEqual(vin_features.start_type(dict(crv, vin="X5", year="2016", trim="EX-L"))[0], "push")   # 2015 EX — кнопка
            self.assertEqual(vin_features.start_type(dict(crv, vin="X6", year="2014", trim="LX"))[0], "")     # 2014 ключ, 2015 кнопка — спорно
            self.assertIn("🔑? кнопка или ключ", app.PAGE)
            self.assertIn("unk", inspection._key_html(accord))
            # на осмотре: у этой Accord — кнопка; такая же Accord (другой VIN) на Oceanside — тоже «нужен ключ»
            vin_features.learn(accord, ["Кнопка Start/Stop"])
            twin = dict(accord, vin="1HGCR2F38DA000003")
            self.assertIn("по осмотру такой же машины", vin_features.key_note(twin))
            # отметка «Ключ в замке» на самой машине главнее VIN
            self.assertEqual(vin_features.key_note(dict(camry, phone_start="ключ")), "")
            # камера: отметка с осмотра → по VIN → по году
            self.assertEqual(vin_features.camera(dict(accord, phone_camera="нет")), "нет")
            self.assertEqual(vin_features.camera(camry), "есть (по VIN)")
            self.assertEqual(vin_features.camera(dict(accord, vin="X", year="2020")), "есть (с 2018 обязательна)")
            self.assertEqual(vin_features.camera(accord), "")
            # телефон и список на печать
            car = voice.car_of(camry)
            self.assertIn("Нужен ключ", car["key"])
            self.assertEqual(car["camera"], "есть (по VIN)")
            page = inspection._key_html(camry)
            self.assertIn("keyneed", page)
        app_js = (ROOT / "tools" / "android_voice" / "app" / "src" / "main" / "assets" / "app.js").read_text(encoding="utf-8")
        for needle in ('["Камера есть", "Камера нет"]', '["Кнопка Start/Stop", "Ключ в замке"]', 'class="keyneed"'):
            self.assertIn(needle, app_js)
        self.assertIn("vin_features.PUSH_TAG", (ROOT / "lot_analyzer" / "voice.py").read_text(encoding="utf-8"))
        self.assertIn("🔑 нужен ключ", app.PAGE)

class FastBidTest(unittest.TestCase):
    """Ставка в окне: пересчитывается одна машина (а не все), окно получает её строку сразу, список остаётся в памяти."""

    def test_one_car_recalc(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        pages = app.find_pages([tmp], 10 ** 6)
        costs = load_costs(COSTS)
        cache = app.PageCache()
        app._ROWS_MEMO.clear()
        app._ROWS_COSTS.clear()
        rows = app.search_rows(pages, cache, costs, "")
        car = next(r for r in rows if r.get("vin") and (r.get("kbb_private_party_usd") or r.get("kbb_estimate_usd") or r.get("retail_estimate_usd")))
        vin = car["vin"]
        app.save_bid(vin, 5000.0)
        fresh = app.recalc_bid(vin, 5000.0)
        self.assertEqual(fresh["my_proxy_usd"], "5000")
        real = app._search_rows
        app._search_rows = lambda *a, **k: (_ for _ in ()).throw(AssertionError("пересчёт всех машин"))
        try:
            again = app.search_rows(pages, cache, costs, "")                  # из памяти, с новой ставкой
        finally:
            app._search_rows = real
        self.assertEqual(next(r for r in again if r.get("vin") == vin)["my_proxy_usd"], "5000")
        app._ROWS_MEMO.clear()
        app._ROWS_COSTS.clear()
        full = next(r for r in app.search_rows(pages, cache, costs, "") if r.get("vin") == vin)
        for field in ("my_proxy_usd", "profit_at_my_bid_usd", "calc_verdict", "my_bid_share", "calc_max_bid_usd"):
            self.assertEqual(str(fresh.get(field, "")), str(full.get(field, "")), field)
        app.save_bid(vin, None, 5000.0)
        self.assertEqual(app.recalc_bid(vin, None)["my_proxy_usd"], "")
        self.assertIsNone(app.recalc_bid("1HGCV1F10JA999999", 1000.0))                    # машины нет в расчёте — окно обновится целиком
        self.assertIn("const i=d.row&&lastData?", app.PAGE)


class SpeedArchiveTest(unittest.TestCase):
    """Скорость (26.11): прошедшие торги — архив без полного расчёта, поиск по VIN — только эта машина,
    страницы KBB — по индексу, файлы базы — разобраны один раз и пишутся целиком."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", cls.tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")   # торги в сентябре
        shutil.copy(FIXTURES / "adesa_search_list.html", cls.tmp / "ADESA_ADESA_2026-09-29_1421.html")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp)

    def test_passed_lots_archived_without_calc(self) -> None:
        pages = app.find_pages([self.tmp], 24)
        box: dict = {}
        rows = app._search_rows(pages, app.PageCache(), load_costs(COSTS), _out=box)
        archived = [r for r in rows if r.get("archived")]
        self.assertTrue(archived and all(r["passed"] for r in archived))
        self.assertEqual(box["archived"], len(archived))
        self.assertFalse(any(r.get("calc_max_bid_usd") or r.get("market_estimate_usd") for r in archived))   # ставка не считалась
        self.assertTrue(all(r.get("calc_verdict") for r in rows if not r.get("archived")))
        full = {r["vin"]: r for r in app.search_rows(pages, app.PageCache(), load_costs(COSTS), "", archive=True) if r.get("vin")}
        self.assertFalse(any(r.get("archived") for r in full.values()))
        self.assertTrue(all(full[r["vin"]].get("calc_verdict") for r in archived if r.get("vin")))   # галочка «🗄 архив» — полный расчёт
        # KBB у машин архива — тот же (он идёт в журнал KBB и в итоги торгов — в аналитику)
        for r in archived:
            if r.get("vin"):
                self.assertEqual(r.get("kbb_private_party_usd", ""), full[r["vin"]].get("kbb_private_party_usd", ""))

    def test_vin_search_counts_only_that_car(self) -> None:
        pages = app.find_pages([self.tmp], 24)
        everything = [r for r in app.search_rows(pages, app.PageCache(), load_costs(COSTS), "", archive=True) if r.get("vin")]
        vin = everything[0]["vin"]
        found = app.vin_rows(vin[-8:], [self.tmp], app.PageCache(), load_costs(COSTS))
        self.assertTrue(found)
        self.assertTrue(all(r["vin"].endswith(vin[-8:]) for r in found))
        self.assertTrue(all(r.get("calc_verdict") and not r.get("archived") for r in found))   # прошедшие — тоже, с расчётом
        self.assertFalse(hasattr(app, "warm_vin_search"))                       # фоновый пересчёт всей недели каждые 90 с — убран

    def test_kbb_index_same_as_full_scan(self) -> None:
        from lot_analyzer import kbb_page
        recs = [{"vin": "", "year": "2015", "make": "honda", "model": "civic", "miles": 80000, "n": 1},
                {"vin": "19XFB2F58FE000001", "year": "2015", "make": "honda", "model": "civic", "miles": 50000, "n": 2},
                {"vin": "", "year": "2015", "make": "honda", "model": "civic", "miles": 81000, "n": 3},
                {"vin": "", "year": "2016", "make": "toyota", "model": "corolla", "miles": 40000, "n": 4},
                {"vin": "", "year": "2015", "make": "honda", "model": "accord", "miles": 80500, "n": 5}]
        index = kbb_page.Index(recs)
        cars = [{"vin": "19XFB2F58FE000001", "year": "2015", "make": "Honda", "model": "Civic", "odometer_miles": "80,500"},
                {"vin": "19XFB2F58FE000002", "year": "2015", "make": "Honda", "model": "Civic", "odometer_miles": "81,500"},
                {"vin": "", "year": "2016", "make": "Toyota", "model": "Corolla", "odometer_miles": "41000"},
                {"vin": "X", "year": "2015", "make": "Honda", "model": "Accord", "odometer_miles": "90000"}]
        for car in cars:
            slow = next((r for r in recs if kbb_page.matches(r, car, 3000)), None)
            self.assertIs(index.find(car, 3000), slow)
        self.assertEqual(index.find(cars[0], 3000)["n"], 1)      # первая подходящая в исходном порядке (свежие — первыми)

    def test_base_files_cached_copied_and_written_whole(self) -> None:
        from lot_analyzer import analytics, csvcache, results
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "auction_results.csv"
        rec = {"key": "CarMax Chino|lot:1", "date": "2026-11-23", "auction": "CarMax Chino", "code": "", "lot": "1", "vin": "V1",
               "year": "2015", "make": "Honda", "model": "Civic", "miles": "80000", "cr": "", "mmr": "", "outcome": "Sold", "price": "5000",
               "source": "", "remarks": "", "kbb": ""}
        results.save_history({rec["key"]: rec}, path)
        first = results.load_history(path)
        first[rec["key"]]["price"] = "1"                                         # своя копия — общий разбор не портится
        self.assertEqual(results.load_history(path)[rec["key"]]["price"], "5000")
        self.assertIs(results.load_history(path, shared=True), results.load_history(path, shared=True))   # файл не менялся — не разбирается
        results.save_history({rec["key"]: {**rec, "price": "6000"}}, path)
        self.assertEqual(results.load_history(path)[rec["key"]]["price"], "6000")   # поменялся — читается заново
        self.assertEqual(sorted(p.name for p in tmp.iterdir()), ["auction_results.csv"])   # временный файл не остался
        log = tmp / "kbb_history.csv"
        log.write_bytes("vin,date,kbb\nV1,2026-11-25,5000\nV2,2026-11-25,Пр".encode("utf-8")[:-1])   # обрыв посреди буквы
        self.assertEqual(analytics.load_kbb_log(log)["V1"]["kbb"], "5000")      # не падает (раньше — UnicodeDecodeError)
        self.assertIsNone(csvcache.stamp(tmp / "нет.csv"))
        shutil.rmtree(tmp)


class NotesBackgroundTest(unittest.TestCase):
    """«✍ Заметки фоном» (26.11): очередь заметок для CarMax без открытой страницы и учёт записанного."""

    def setUp(self) -> None:
        from lot_analyzer import notes_bg
        self.nb = notes_bg
        self.old = notes_bg.PATH.read_bytes() if notes_bg.PATH.exists() else None
        notes_bg.PATH.unlink(missing_ok=True)

    def tearDown(self) -> None:
        if self.old is None:
            self.nb.PATH.unlink(missing_ok=True)
        else:
            self.nb.PATH.write_bytes(self.old)

    def car(self, **kw) -> dict:
        base = {"vin": "1HGCR2F30FA000001", "auction": "CarMax", "lot_url": "https://www.carmaxauctions.com/vehicledetail/70000001",
                "year": "2015", "make": "Honda", "model": "Accord", "kbb_private_party_usd": "14380", "kbb_date": "2026-11-25",
                "auction_notes": "Major engine defect", "sale_date": "Nov 30, 9:00am PT", "favorite": "1"}
        return {**base, **kw}

    def test_queue_done_and_changed_note(self) -> None:
        costs = load_costs(COSTS)
        rows = [self.car(), self.car(vin="1HGCR2F30FA000002", passed="торги прошли"), self.car(vin="1HGCR2F30FA000003", auction="Manheim"),
                self.car(vin="1HGCR2F30FA000004", kbb_private_party_usd="", auction_notes="Prior rental"),     # своего ничего — не пишем
                self.car(vin="1HGCR2F30FA000005", lot_url=""), self.car(vin="1HGCR2F30FA000006", rejected="да"),
                self.car(vin="1HGCR2F30FA000007", archived="1"), self.car(vin="1HGCR2F30FA000008", favorite="")]   # не в избранном
        q = self.nb.queue(rows, costs)
        self.assertEqual([c["vin"] for c in q["cars"]], ["1HGCR2F30FA000001"])
        everyone = {**costs, "notes_bg": {"all_cars": True}}                       # всем с KBB — по настройке
        self.assertEqual([c["vin"] for c in self.nb.queue(rows, everyone)["cars"]], ["1HGCR2F30FA000001", "1HGCR2F30FA000008"])
        self.assertEqual(q["cars"][0]["stock"], "70000001")
        self.assertIn("KBB 14,380$", q["cars"][0]["note"])
        self.nb.done([{"vin": "1HGCR2F30FA000001", "note": q["cars"][0]["note"], "ok": True}])
        self.assertEqual(self.nb.queue(rows, costs)["cars"], [])                     # записано — второй раз не открываем
        self.assertEqual(self.nb.queue([self.car(kbb_date="2026-11-26")], costs)["cars"], [])   # другая дата KBB — та же заметка
        bid = self.car(my_proxy_usd="7000", my_bid_from_window="1")                  # вписали ставку — снова в очереди, первой
        q = self.nb.queue([self.car(vin="1HGCR2F30FA000009"), bid], costs)
        self.assertEqual([c["vin"] for c in q["cars"]], ["1HGCR2F30FA000001", "1HGCR2F30FA000009"])
        self.assertIn("MP 7000", q["cars"][0]["note"])
        for _ in range(3):                                                            # не вышло 3 раза — эту версию больше не пробуем
            self.nb.done([{"vin": bid["vin"], "note": q["cars"][0]["note"], "ok": False, "why": "текст не встал"}], now=time.time() - 3 * 3600)
        q2 = self.nb.queue([bid], costs)
        self.assertEqual((q2["cars"], q2["failed"]), ([], 1))
        self.assertEqual(json.loads(self.nb.PATH.read_text(encoding="utf-8"))[bid["vin"]]["n"], 3)

    def test_endpoints_and_extension(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([Path(tempfile.mkdtemp())], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        post = lambda path, body, la=True: urllib.request.urlopen(urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                                                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if la else {})}))
        try:
            q = json.loads(urllib.request.urlopen(base + "/api/notes_queue").read())
            self.assertEqual((q["cars"], q["cfg"]["every_min"]), ([], 30))
            with self.assertRaises(urllib.error.HTTPError):                          # чужая страница не может отметить «записано»
                post("/api/notes_done", {"cars": [{"vin": "1HGCR2F30FA000001", "note": "KBB 1$", "ok": True}]}, la=False)
            self.assertEqual(json.loads(post("/api/notes_done", {"cars": [{"vin": "1HGCR2F30FA000001", "note": "KBB 1$", "ok": True}]}).read())["saved"], 1)
            post("/api/notes_bg_status", {"state": "blocked", "total": 3, "failed": 3, "title": "Sign in"})
            st = json.loads(urllib.request.urlopen(base + "/api/notes_bg").read())
            self.assertEqual((st["status"]["state"], st["status"]["failed"], st["cfg"]["from_hour"]), ("blocked", 3, 7))
        finally:
            server.shutdown()
            app.NOTES_BG.clear()
        self.assertIn("function loadNotesBg()", app.PAGE)
        self.assertIn("type:'notes-bg'", app.PAGE)
        ext = ROOT / "tools" / "kbb_extension"
        self.assertEqual(json.loads((ext / "manifest.json").read_text(encoding="utf-8"))["version"], app.EXTENSION_VERSION)
        self.assertIn("'notes_bg.js'", (ext / "background.js").read_text(encoding="utf-8"))
        bg = (ext / "notes_bg.js").read_text(encoding="utf-8")
        self.assertNotIn(".click(", bg)                                             # фон ничего на сайте не нажимает
        js = (ext / "carmax_notes.js").read_text(encoding="utf-8")
        self.assertIn("не пишу поверх", js)                                          # ваш текст не загрузился — не пишем
        self.assertNotRegex(js, r"(?i)place ?bid|bid early")                         # ставок заметки не касаются
        from lot_analyzer import remote
        self.assertIn("notes-bg", remote.COMMANDS)


class Window1128Test(unittest.TestCase):
    """Окно 28.11: одно поле «Машина или VIN», Enter, «🔋 Гибриды», без «MP = потолок» и 15000; MMR — ссылка; Carfax — оценка и копия."""

    def test_vin_or_car_field(self) -> None:
        self.assertEqual(app.looks_like_vin(" 1hgcv1f10ja000001 "), "1HGCV1F10JA000001")
        self.assertEqual(app.looks_like_vin("A000001"), "A000001")                # хвост VIN
        for text in ("RAV4", "4Runner", "ES350", "honda civic", "2015", "CX-5", "F-150", "camry 150000", "Model3"):
            self.assertEqual(app.looks_like_vin(text), "", text)
        page = app.PAGE
        self.assertIn("Машина или VIN", page)
        self.assertNotIn('id="vin"', page)
        self.assertIn("vin:vinOf($('q').value)", page)
        self.assertIn("e.key==='Enter'", page)                                     # Enter — поиск сразу
        self.assertIn("🔋 Гибриды", page)
        self.assertNotIn(">MP = потолок<", page)
        self.assertNotIn('value="15000"', page)
        self.assertNotIn('id="showcalc"', page)
        self.assertIn("refreshCtl.abort()", page)                                  # новое нажатие не ждёт прежний ответ
        self.assertIn("✕ Снять все отметки", page)
        self.assertIn("🤖 Facebook — сам", page)
        self.assertIn("function mmrOpen(a)", page)
        self.assertIn("https://mmr.manheim.com/", page)

    def test_hybrid_and_vin_from_q_on_server(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        get = lambda qs: json.loads(urllib.request.urlopen(base + "/api/rows?" + qs).read())
        try:
            d = get("q=1HGCR2F30FA107196")                                        # VIN — в поле «Машина»
            self.assertEqual((d["vin_search"], [r["vin"] for r in d["rows"]]), ("1HGCR2F30FA107196", ["1HGCR2F30FA107196"]))
            rows = get("passed=1&hybrid=1&hours=100000")["rows"]
            from lot_analyzer.bid import is_hybrid
            self.assertTrue(all(is_hybrid(r) for r in rows))
        finally:
            server.shutdown()
            shutil.rmtree(tmp)

    def test_cached_returns_old_value_and_recounts_in_background(self) -> None:
        calls = []
        app._SLOW_CACHE["t1128"] = (time.time() - 1000, "старое")
        try:
            def make():
                calls.append(1)
                time.sleep(0.2)
                return "новое"
            t0 = time.time()
            self.assertEqual(app.cached("t1128", 10, make), "старое")             # сразу, не ждёт пересчёта
            self.assertLess(time.time() - t0, 0.15)
            for _ in range(40):
                if app._SLOW_CACHE["t1128"][1] == "новое":
                    break
                time.sleep(0.05)
            self.assertEqual(app.cached("t1128", 10, make), "новое")
            self.assertEqual(len(calls), 1)
        finally:
            app._SLOW_CACHE.pop("t1128", None)

    def test_carfax_accidents_date_not_count_and_score(self) -> None:
        text = ("2016 Honda Civic LX\nCARFAX 1-Owner Vehicle\nPersonal Vehicle\n13 Service History Records\n"
                "Accident / Damage History\nEvent 1\n\n03/17/2017\n\nAccident reported: minor damage\nVehicle involved in a rear-end collision\n")
        s = carfax.parse(text)
        self.assertEqual(s["accidents"], 1)                                        # не «17» из даты 03/17/2017
        pts, why = carfax.score(s)
        self.assertEqual((pts, carfax.grade(pts)), (90, "A"))
        self.assertIn("ДТП", why[0])
        bad = carfax.score({"accidents": 2, "severity": ["среднее"], "owners": 4, "usage": ["аренда"], "title": ["salvage"]})[0]
        self.assertEqual(carfax.grade(bad), "D")
        # порядок: при прибыли в одном шаге ($250) выше — лучший Carfax
        a = {"group": "popular", "calc_profit_market_usd": "1010", "carfax_score": "95"}
        b = {"group": "popular", "calc_profit_market_usd": "1180", "carfax_score": "40"}
        c = {"group": "popular", "calc_profit_market_usd": "2000"}
        with mock.patch.object(app, "list_tier", return_value=0):
            self.assertEqual([x["calc_profit_market_usd"] for x in sorted([b, a, c], key=app.list_order)], ["2000", "1010", "1180"])

    def test_carfax_copy_page_and_pdf_queue(self) -> None:
        vin = "19XFC2F78GE000001"
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        mhtml = ("From: <Saved by Blink>\r\nSnapshot-Content-Location: https://www.carfaxonline.com/vhr/" + vin + "\r\nMIME-Version: 1.0\r\n"
                 "Content-Type: multipart/related;\r\n\ttype=\"text/html\";\r\n\tboundary=\"----B\"\r\n\r\n\r\n------B\r\n"
                 "Content-Type: text/html\r\nContent-Transfer-Encoding: quoted-printable\r\nContent-Location: https://www.carfaxonline.com/vhr/" + vin + "\r\n\r\n"
                 "<html><head><meta http-equiv=3D\"Content-Type\" content=3D\"text/html; charset=3Dwindows-1252\"><link rel=3D\"stylesheet\" href=3D\"/s.css\"></head>"
                 "<body onload=3D\"steal()\"><img src=3D\"https://www.carfaxonline.com/i/logo.png\"><h1>CARFAX Vehicle History Report</h1>"
                 "<p>2016 HONDA CIVIC =C2=B7 " + vin + "</p>" + "<p>No accidents or damage reported to CARFAX</p>" * 30 +
                 "<script>steal()</script></body></html>\r\n------B\r\nContent-Type: text/css\r\nContent-Location: https://www.carfaxonline.com/s.css\r\n\r\n"
                 "h1{color:#1f4e9c;background:url(/i/logo.png)}\r\n------B\r\nContent-Type: image/png\r\nContent-Transfer-Encoding: base64\r\n"
                 "Content-Location: https://www.carfaxonline.com/i/logo.png\r\n\r\n" + png + "\r\n------B--\r\n")
        had = carfax.has_copy(vin)
        try:
            self.assertFalse(carfax.save_copy(vin, b"not a page"))
            self.assertTrue(carfax.save_copy(vin, mhtml.encode("ascii")))
            page = carfax.copy_html(vin)
            self.assertIn("Копия отчёта Carfax", page)
            self.assertIn("2016 HONDA CIVIC · " + vin, page)                       # кодировка — UTF-8
            self.assertNotIn("<script", page.lower())
            self.assertNotIn("onload", page)
            self.assertIn('src="data:image/png;base64,', page)
            self.assertIn('href="data:text/css;base64,', page)
            self.assertNotIn("windows-1252", page)
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([Path(tempfile.mkdtemp())], COSTS, app.PageCache()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                r = urllib.request.urlopen(base + f"/carfax/{vin}/copy")
                self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])   # чужая страница — без скриптов
                self.assertIn("CARFAX Vehicle History Report", r.read().decode("utf-8"))
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(urllib.request.Request(base + "/api/carfax_copy", data=b"{}", headers={"Content-Type": "application/json"}))
                with mock.patch.object(carfax, "pdf_later") as later:
                    out = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/api/carfax_copy", data=json.dumps({"vin": vin, "mhtml": mhtml}).encode(),
                                                                                headers={"Content-Type": "application/json", "X-LA": "1"})).read())
                    self.assertTrue(out["ok"])
                    later.assert_called_once()
                st = urllib.request.urlopen(base + "/carfax_stats").read().decode("utf-8")
                self.assertIn("Carfax и цена продажи", st)
            finally:
                server.shutdown()
            with mock.patch.object(carfax, "find_chrome", return_value=""):
                self.assertEqual(carfax.make_pdf(vin), "")                          # нет Chrome — копия есть, PDF нет
        finally:
            if not had:
                (carfax.COPY_DIR / f"{vin}.mhtml.gz").unlink(missing_ok=True)
        ext = ROOT / "tools" / "kbb_extension"
        self.assertIn("pageCapture", json.loads((ext / "manifest.json").read_text(encoding="utf-8"))["permissions"])
        self.assertIn("chrome.pageCapture.saveAsMHTML", (ext / "background.js").read_text(encoding="utf-8"))

    def test_mmr_explain_matches_estimate_and_page(self) -> None:
        from lot_analyzer import flip
        obs = {"cars": {f"2T1BURHE0KC{100000 + i}": {"y": 2019, "make": "toyota", "model": "corolla", "trim": "le", "miles": 40000 + i * 5000,
                                                     "mmr": 14000 - i * 400, "cr": "3.5", "day": "2026-11-20"} for i in range(5)}, "files": {}}
        idx = flip.index(obs)
        est, n, how = flip.estimate(2019, "Toyota", "Corolla", "LE", "52000", idx)
        got = flip.explain(2019, "Toyota", "Corolla", "LE", "52000", idx)
        self.assertEqual((round(got["value"]), len(got["comps"]), got["how"]), (round(est), n, how))
        self.assertAlmostEqual(sum(c["w"] for c in got["comps"]), 100, delta=0.5)
        page = flip.mmr_page({"vin": "2T1BURHE0KC999999", "year": "2019", "make": "Toyota", "model": "Corolla", "trim": "LE", "odometer_miles": "52000"}, idx)
        self.assertIn("Открыть Manheim MMR", page)
        self.assertIn("2T1BURHE0KC100001", page)                                    # похожая — с VIN, проверить на MMR
        self.assertIn(f"≈ MMR ${est:,.0f}", page)


class KbbFilterTest(unittest.TestCase):
    """Поле «KBB» в окне — фильтр «KBB от / до» (30.11): раньше оно подставляло одно число KBB всем машинам без KBB и ничего не отсеивало."""

    def test_kbb_from_to_and_sort(self) -> None:
        self.assertEqual((app.money_arg("$10,500"), app.money_arg("10 500"), app.money_arg("")), (10500.0, 10500.0, None))
        self.assertEqual(app.kbb_value({"kbb_private_party_usd": "9000", "kbb_estimate_usd": "8000"}), 9000.0)
        self.assertEqual(app.kbb_value({"kbb_private_party_usd": "9000", "kbb_from_window_field": "1", "kbb_estimate_usd": "8000"}), 8000.0)
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        get = lambda qs: json.loads(urllib.request.urlopen(base + "/api/rows?passed=1&hours=100000&" + qs).read())["rows"]
        try:
            every = get("")
            vals = [app.kbb_value(r) for r in every]
            self.assertTrue(any(v and v > 12000 for v in vals) and any(v and v <= 12000 for v in vals))
            low = get("kbb2=12000")
            self.assertTrue(low and all(app.kbb_value(r) and app.kbb_value(r) <= 12000 for r in low))   # отсеивает
            self.assertTrue(all(app.kbb_value(r) >= 13000 for r in get("kbb1=13,000")))
            self.assertFalse(any(r.get("kbb_from_window_field") for r in get("kbb=10500")))           # старое поле больше ничего не подставляет
            for sort, sign in (("kbb", 1), ("kbb_desc", -1)):
                got = get("sort=" + sort)
                for g in {r.get("group") for r in got}:                                       # внутри вкладки — по KBB
                    part = [r for r in got if r.get("group") == g]
                    last = [app.title_last(r) for r in part]
                    self.assertEqual(last, sorted(last), (sort, g))                           # без титула / бренд — в самом конце
                    for end in (False, True):
                        vals = [sign * app.kbb_value(r) for r in part if app.title_last(r) == end and app.kbb_value(r)]
                        self.assertEqual(vals, sorted(vals), (sort, g, end))
        finally:
            server.shutdown()
            shutil.rmtree(tmp)
        page = app.PAGE
        self.assertIn('id="kbb1"', page)
        self.assertIn('id="kbb2"', page)
        self.assertNotIn('id="kbb" ', page)
        self.assertIn("kbb1:$('kbb1').value,kbb2:$('kbb2').value", page)
        self.assertIn("['kbb','KBB ↑ (от дешёвых)']", page)


class AutoMilesRuleTest(unittest.TestCase):
    """Правило (30.11): пробег больше 170 000 миль — KBB и Carfax сами не запрашиваются; кнопками у машины — можно."""

    def test_over_170k_skipped_by_all_automatic_requests(self) -> None:
        costs = load_costs(COSTS)
        self.assertEqual(app.auto_max_miles(costs), 170000)
        tmp = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES / "carmax_watchlist.html", tmp / "CarMax_Member_Dashboard_2026-09-29_1430.html")
        rows = app.search_rows(app.find_pages([tmp], 24), app.PageCache(), costs, "", archive=True)
        over = [r for r in rows if (app.parse_money(r.get("odometer_miles")) or 0) > 170000]
        under = [r for r in rows if 0 < (app.parse_money(r.get("odometer_miles")) or 0) <= 170000]
        self.assertTrue(over and under)                                          # в образце есть машины с пробегом больше 170 000
        self.assertTrue(all("170,000" in r["auto_skip"] for r in over))
        self.assertFalse(any(r["auto_skip"] for r in under))
        lower = app.search_rows(app.find_pages([tmp], 24), app.PageCache(), {**costs, "auto_requests": {"max_miles": 400000}}, "", archive=True)
        self.assertFalse(any(r["auto_skip"] for r in lower))                     # порог — из costs.json
        shutil.rmtree(tmp)
        car = {"vin": "1HGCV1F10JA000001", "year": "2018", "make": "Honda", "model": "Civic", "odometer_miles": "182000", "popular": "да",
               "no_photos": "да", "all_in": "1", "kbb_private_party_usd": "", "auto_skip": "пробег больше 170,000 миль"}
        self.assertFalse(app.kbb_week_pool(car))                                 # «KBB на неделю» / Civic-Corolla — все, кроме 170k+
        self.assertTrue(app.kbb_week_pool({**car, "auto_skip": ""}))
        self.assertEqual(app.auto_kbb_cars([car], costs), [])                    # популярные без фото — KBB сам
        with_kbb = {**car, "kbb_private_party_usd": "9000"}
        self.assertFalse(app.carfax_auto_pool(with_kbb))                          # «Carfax сам»
        self.assertTrue(app.carfax_auto_pool({**with_kbb, "auto_skip": ""}))
        self.assertEqual(app.carfax_auto_summary([with_kbb], costs)["kbb"], 0)
        with mock.patch.object(app, "FAVORITES_PATH", Path(tempfile.mkdtemp()) / "fav.json"):   # звёздочка на CarMax → KBB-автопилот
            got = app.add_favorites([{"vin": "1HGCV1F10JA000001", "title": "2018 Honda Civic LX", "miles": "182,000"},
                                     {"vin": "1HGCV1F10JA000002", "title": "2018 Honda Civic LX", "miles": "82,000"}], costs)
        self.assertEqual(got["need_kbb"], 1)
        page = app.PAGE
        self.assertIn("170k+: KBB и Carfax — вручную", page)
        self.assertIn("с пробегом больше 170 000 миль", page)                     # пачка 15+5+5+5 их не берёт
        self.assertIn('onsubmit="event.preventDefault();searchNow()"', page)      # Enter / «Показать» — поиск сразу, с отметкой
        self.assertIn("найдено ${n}", page)
