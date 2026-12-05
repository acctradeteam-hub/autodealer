"""«🧾 Мои покупки»: машины с торгов (сами) и вручную, Carfax первым в очереди, PDF для клиента."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lot_analyzer import app, carfax, purchases

ROOT = Path(__file__).resolve().parent.parent
COSTS = ROOT / "config" / "costs.json"
V1, V2, V3 = "5FNRL5H94EB109312", "1HGCR2F30FA000101", "JTDKN3DU5F0465827"


class PurchasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(purchases, "PATH", self.tmp / "purchases.json"), mock.patch.object(carfax, "PATH", self.tmp / "carfax.json"),
                        mock.patch.object(carfax, "PDF_DIR", self.tmp / "carfax"), mock.patch.object(carfax, "COPY_DIR", self.tmp / "carfax/page"),
                        mock.patch.object(app, "CARFAX_AUTO_PATH", self.tmp / "carfax_auto.json"),
                        mock.patch.object(app, "CARFAX_LOGIN_PATH", self.tmp / "carfax_login.json")]
        for p in self.patches:
            p.start()
        app.CARFAX_STATUS.clear()
        app.CARFAX_AUTO_RECENT.clear()
        self.history = {
            "a": {"vin": V1, "date": "2026-12-01", "auction": "CarMax Chino", "lot": "A/25", "year": "2014", "make": "Honda", "model": "Odyssey EX-L",
                  "miles": "143585", "price": "5800", "buyer": "AUTOANTS LLC", "remarks": ""},
            "b": {"vin": V2, "date": "2026-11-16", "auction": "CarMax Murrieta", "lot": "B/7", "year": "2015", "make": "Honda", "model": "Accord LX",
                  "miles": "120500", "price": "6100", "buyer": "", "remarks": "купили вы"},
            "c": {"vin": V3, "date": "2026-12-01", "auction": "CarMax Pleasanton", "lot": "A/63", "year": "2015", "make": "Toyota", "model": "Prius Four",
                  "miles": "129614", "price": "7200", "buyer": "GIO GARAGE", "remarks": ""}}

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_bought_cars_come_from_results_and_removed_stay_out(self):
        self.assertEqual(purchases.sync(self.history), 2)
        cars = purchases.load()["cars"]
        self.assertEqual(set(cars), {V1, V2})
        self.assertEqual((cars[V1]["car"], cars[V1]["price"], cars[V1]["lot"], cars[V1]["source"]), ("2014 Honda Odyssey EX-L", 5800.0, "A/25", "торги"))
        self.assertTrue(purchases.remove(V2))
        self.assertEqual(purchases.sync(self.history), 0)                  # убрали руками — из итогов обратно не добавляется
        self.assertNotIn(V2, purchases.load()["cars"])
        self.assertTrue(purchases.add(V3, {"car": "2015 Toyota Prius Four", "price": "7,200", "note": "для Ивана"}))
        self.assertEqual(purchases.load()["cars"][V3]["note"], "для Ивана")
        self.assertFalse(purchases.add("SHORTVIN", {}))

    def test_carfax_states_and_pdf_names(self):
        purchases.sync(self.history)
        self.assertEqual(purchases.state(V1), "none")
        self.assertEqual(purchases.need_fetch(), [V1, V2])                 # новые сверху
        carfax.PATH.write_text(json.dumps({V2: {"summary": {"car": "2015 Honda Accord LX"}}}), encoding="utf-8")
        self.assertEqual(purchases.state(V2), "old")                       # старый отчёт без страницы — заказать заново для PDF
        carfax.COPY_DIR.mkdir(parents=True)
        (carfax.COPY_DIR / f"{V1}.mhtml.gz").write_bytes(b"x")
        self.assertEqual((purchases.state(V1), purchases.need_pdf()), ("copy", [V1]))
        (carfax.PDF_DIR / f"{V1}.pdf").write_bytes(b"%PDF-1.4 test")
        self.assertEqual(purchases.state(V1), "pdf")
        self.assertEqual(purchases.need_fetch(), [V2])
        data, n = purchases.zip_bytes()
        self.assertEqual(n, 1)
        self.assertEqual(zipfile.ZipFile(io.BytesIO(data)).namelist(), ["Carfax 2014 Honda Odyssey EX-L 5FNRL5H94EB109312.pdf"])

    def test_purchases_first_in_carfax_queue_even_after_auction(self):
        purchases.sync(self.history)
        plain = {"vin": "1HGCR2F30FA000999", "auction": "CarMax", "kbb_private_party_usd": "9000", "kbb_entered": "вручную",
                 "sale_date": "Dec 8, 9:00am PT", "year": "2015", "make": "Honda", "model": "Accord"}
        with mock.patch.object(app, "CARFAX_AUTO_GAP", 0), mock.patch("lot_analyzer.results.load_history", return_value=self.history):
            got = app.carfax_next([plain], {})
            self.assertEqual((got["vin"], got.get("purchase")), (V1, True))
            self.assertIn("моя покупка", got["car"])
            app.CARFAX_STATUS.clear()
            got = app.carfax_next([plain], {})
            self.assertEqual(got["vin"], V2)
            app.set_carfax_login(True, "войдите")                          # Carfax просит вход — ничего не открываем
            self.assertEqual(app.carfax_next([plain], {})["vin"], "")

    def test_http_page_add_pdf_and_zip(self):
        purchases.sync(self.history)
        carfax.PDF_DIR.mkdir(parents=True)
        (carfax.PDF_DIR / f"{V1}.pdf").write_bytes(b"%PDF-1.4 test")
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.tmp], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with mock.patch("lot_analyzer.results.load_history", return_value=self.history), mock.patch.object(app.scan, "vpic", return_value={}):
                page = urllib.request.urlopen(base + "/purchases").read().decode("utf-8")
                self.assertIn("🧾 Мои покупки", page)
                self.assertIn("2014 Honda Odyssey EX-L", page)
                self.assertIn("⬇ PDF", page)
                req = urllib.request.Request(base + "/api/purchases", method="POST", data=json.dumps({"add": V3.lower(), "price": "7200"}).encode(),
                                             headers={"Content-Type": "application/json"})
                self.assertTrue(json.loads(urllib.request.urlopen(req).read())["ok"])
                self.assertIn(V3, purchases.load()["cars"])
            resp = urllib.request.urlopen(base + f"/carfax/{V1}.pdf")
            self.assertIn("Carfax%202014%20Honda%20Odyssey", resp.headers["Content-Disposition"])
            data = urllib.request.urlopen(base + "/purchases/carfax.zip").read()
            self.assertEqual(len(zipfile.ZipFile(io.BytesIO(data)).namelist()), 1)
        finally:
            server.shutdown()


class NoPhotoButtonTest(unittest.TestCase):
    def test_single_no_photo_switch(self):
        """05.12: «Без фото» было дважды — галочка в форме и кнопка над списком; осталась кнопка."""
        self.assertNotIn('id="nophoto"', app.PAGE)
        self.assertIn("var onlyNoPhoto=false;function setNoPhoto(on){onlyNoPhoto=!!on;refresh()}", app.PAGE)
        self.assertIn("nophoto:onlyNoPhoto?'1':''", app.PAGE)
        self.assertIn("🧾 Мои покупки", app.PAGE)


if __name__ == "__main__":
    unittest.main()
