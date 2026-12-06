"""«📊 Рынок по ставкам»: по машинам с вашей ставкой — Facebook и CarGurus сами (через Muse), разбор ликвидности (синтетика)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lot_analyzer import agent_auto, app, bid_market, cargurus, fb_market

ROOT = Path(__file__).resolve().parent.parent
COSTS_PATH = ROOT / "config" / "costs.json"
T0 = 1_800_000_000.0
V1, V2, V3 = "5TDKK3DC1BS000001", "JTDKN3DU4C5000002", "1HGCR2F30FA000003"


def car(vin: str, model: str, year: str, miles: str, bid: str = "", **kw) -> dict:
    return {"vin": vin, "year": year, "make": "Toyota" if not model.startswith("Accord") else "Honda", "model": model, "trim": "LE",
            "odometer_miles": miles, "my_proxy_usd": bid, "sale_estimate_usd": "9000", "profit_at_my_bid_usd": "1500",
            "location": "Oceanside, CA", "lot_number": "A/1", "sale_date": "Dec 7, 9:00am PT", "auction": "CarMax", **kw}


def listing(model: str, year: int, miles: int, price: int, at: float, **kw) -> dict:
    return {"group": "C1", "year": year, "make": "Toyota", "model": model, "trim": "", "miles": miles, "price": price, "at": at,
            "seller": "private", "url": "", **kw}


class BidMarketTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(bid_market, "PATH", self.tmp / "bid_market.json"),
                        mock.patch.object(agent_auto, "PATH", self.tmp / "agent_auto.json"),
                        mock.patch.object(fb_market, "PATH", self.tmp / "fb_market.json"),
                        mock.patch.object(cargurus, "PATH", self.tmp / "cargurus.json")]
        for p in self.patches:
            p.start()
        self.costs = json.loads(COSTS_PATH.read_text(encoding="utf-8"))
        self.rows = [car(V1, "Sienna", "2011", "120000", "6500"), car(V2, "Prius", "2012", "140000", "5200"),
                     car(V3, "Accord", "2015", "110000"),                                  # без ставки — не спрашиваем
                     car("5TDKK3DC1BS000009", "Sienna", "2011", "90000", "7000", passed="торги прошли")]

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()

    def build(self, src: str):
        mod = cargurus if src == "cg" else fb_market
        return lambda vins: mod.task(self.rows, self.costs, now=T0, vins=vins)

    def test_waits_for_bids_to_settle_then_asks_once(self) -> None:
        self.assertEqual([r["vin"] for r in bid_market.bid_rows(self.rows)], [V1, V2])
        self.assertIsNone(bid_market.next_task(self.rows, "fb", self.costs, self.build("fb"), now=T0))          # ставки только что
        self.assertIsNone(bid_market.next_task(self.rows, "fb", self.costs, self.build("fb"), now=T0 + 10 * 60))  # ещё ставите
        task, vins = bid_market.next_task(self.rows, "fb", self.costs, self.build("fb"), now=T0 + 16 * 60)
        self.assertEqual(vins, [V1, V2])
        self.assertIn("C1: Toyota Sienna 2010-2012", task["text"])
        self.assertIn("C2: Toyota Prius 2011-2013", task["text"])
        bid_market.mark(vins, "fb", now=T0 + 16 * 60)
        self.assertIsNone(bid_market.next_task(self.rows, "fb", self.costs, self.build("fb"), now=T0 + 20 * 60))   # уже спросили
        self.assertEqual(bid_market.pending(self.rows, "cg", self.costs, now=T0 + 20 * 60), [V1, V2])            # CarGurus — отдельно
        bid_market.unmark([V2], "fb")                                                    # задание не дошло — Prius снова
        self.assertEqual(bid_market.pending(self.rows, "fb", self.costs, now=T0 + 21 * 60), [V2])
        self.assertEqual(bid_market.pending(self.rows, "fb", self.costs, now=T0 + 6 * 86400), [V1, V2])          # через 5 дней — снова
        # новая ставка — снова ждём 15 минут
        self.rows.append(car("4T1BF1FK0CU000004", "Camry", "2012", "100000", "5000"))
        self.assertIsNone(bid_market.next_task(self.rows, "fb", self.costs, self.build("fb"), now=T0 + 22 * 60))
        bid_market.set_auto(False)                                                       # выключили — сами не спрашиваем
        self.assertIsNone(bid_market.next_task(self.rows, "fb", self.costs, self.build("fb"), now=T0 + 60 * 60))

    def test_fresh_comps_need_no_task(self) -> None:
        data = fb_market.load()
        data["listings"] = [listing("Sienna", 2011, 118000 + i * 1000, 8500 + i * 100, T0 - 86400) for i in range(4)]
        (self.tmp / "fb_market.json").write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(bid_market.pending(self.rows, "fb", self.costs, now=T0), [V2])    # у Sienna свежие объявления уже есть

    def test_muse_order_button_then_bids_then_daily(self) -> None:
        agent_auto.set_auto("fb", True)
        builds = {"fb": lambda: {"text": "общее", "ids": {}, "groups": [{}]}, "cg": lambda: {"text": "", "ids": {}, "groups": []}}
        bids = {"fb": lambda: ({"text": "по ставкам", "ids": {}, "groups": [{}]}, [V1, V2]), "cg": lambda: None}
        evening = time.strptime("2026-12-05 20:10", "%Y-%m-%d %H:%M")
        agent_auto.queue("fb", {"text": "кнопка", "ids": {}, "groups": [{}]}, now=T0)
        s, job = agent_auto.next_muse(builds, now=T0 + 60, local_now=evening, bids=bids)
        self.assertEqual((s, job["kind"]), ("fb", "button"))
        agent_auto.report("fb", job["id"], "done", "ok", now=T0 + 600)
        s, job = agent_auto.next_muse(builds, now=T0 + 660, local_now=evening, bids=bids)
        self.assertEqual((job["kind"], job["vins"], agent_auto.public(job)["cars"]), ("bids", [V1, V2], 2))
        agent_auto.report("fb", job["id"], "done", "ok", now=T0 + 1200)
        s, job = agent_auto.next_muse(builds, now=T0 + 1260, local_now=evening, bids={"fb": lambda: None})
        self.assertEqual(job["kind"], "auto")

    def test_analysis_supply_price_days(self) -> None:
        fb = fb_market.load()
        fb["listings"] = [listing("Sienna", 2011, 115000 + i * 2000, p, T0 - 86400, days=d)
                          for i, (p, d) in enumerate([(8200, 10), (8800, 14), (9500, 20), (9900, 12), (10500, 30), (11000, 18)])]
        (self.tmp / "fb_market.json").write_text(json.dumps(fb), encoding="utf-8")
        cg = cargurus.load()
        cg["listings"] = [listing("Sienna", 2011, 120000 + i * 1000, p, T0 - 86400, seller="dealer", imv=10000, deal=d, days=25)
                          for i, (p, d) in enumerate([(9900, "fair"), (10400, "fair"), (11500, "high"), (9200, "good")])]
        (self.tmp / "cargurus.json").write_text(json.dumps(cg), encoding="utf-8")
        a = bid_market.analyze(self.rows[0], self.costs, now=T0, deals={"note": "ваши сделки по модели: 2, в продаже ~9 дн.", "days": 9})
        self.assertEqual((a["fb"]["n"], a["cg"]["n"]), (6, 4))
        self.assertEqual(a["fb"]["cheaper"], 2)                                          # продажа $9,000: дешевле — 2 из 6
        self.assertEqual(a["cg"]["imv"], 10000)
        self.assertEqual(a["cg_deal"], "Great")                                          # $9,000 / IMV $10,000 = 0.90
        self.assertTrue(a["days_est"] >= 5)
        self.assertEqual(a["level"], "быстро продать")                                   # мало предложения, висят недолго, ваши сделки быстрые
        self.assertTrue(any("ваши сделки" in n for n in a["notes"]))
        self.assertIn("profit_market", a)
        empty = bid_market.analyze(self.rows[1], self.costs, now=T0)
        self.assertEqual(empty["level"], "нет данных")

    def test_page_and_endpoints(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS_PATH, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def post(path: str, body: dict, la: bool = False) -> dict:
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", **({"X-LA": "1"} if la else {})})
            return json.loads(urllib.request.urlopen(req).read())
        try:
            with mock.patch.object(app, "search_rows", return_value=self.rows):
                page = urllib.request.urlopen(base + "/bids_market").read().decode("utf-8")
                self.assertIn("📊 Рынок по ставкам", page)
                self.assertIn(V1, page)
                self.assertNotIn(V3, page)                                               # без ставки
                self.assertIn("🔄 Проверить сейчас", page)
                out = post("/api/bid_market", {"now": True})
                self.assertIn("Facebook: задание по 2 машинам", out["note"])
                job = post("/api/agent_next", {"src": "fb"}, la=True)                    # расширение берёт задание
                self.assertEqual(job["src"], "fb")
                self.assertIn("C1: Toyota Sienna", job["text"])
                self.assertEqual(agent_auto.summary()["fb"]["job"]["kind"], "bids")
                post("/api/agent_report", {"src": "fb", "id": job["id"], "state": "error", "note": "нужен вход"}, la=True)
                self.assertEqual(bid_market.pending(self.rows, "fb", self.costs), [V1, V2])   # не дошло — спросим снова
                self.assertFalse(post("/api/bid_market", {"auto": False})["note"].endswith("включено"))
                self.assertFalse(bid_market.load()["auto"])
        finally:
            server.shutdown()
        self.assertIn("window.open('/bids_market','_blank')", app.PAGE)
        self.assertIn("по вашим ставкам: машин", app.PAGE)


if __name__ == "__main__":
    unittest.main()
