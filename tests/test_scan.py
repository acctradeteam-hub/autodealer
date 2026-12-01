"""«📷 Машина на площадке»: VIN со штрихкода / текстом / номер лота → машина в списке, KBB и Carfax сами."""

from __future__ import annotations

import io
import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lot_analyzer import app, remote, scan
from lot_analyzer.bid import load_costs

ROOT = Path(__file__).resolve().parent.parent
COSTS = ROOT / "config" / "costs.json"


def vin_with_check(body: str) -> str:
    """17 знаков с верным контрольным (девятым) знаком: body — 17 знаков, девятый любой."""
    for c in "0123456789X":
        v = body[:8] + c + body[9:]
        if scan.check_ok(v):
            return v
    raise AssertionError(body)


V1 = vin_with_check("1HGCR2F30FA000101")          # Murrieta B/54
V2 = vin_with_check("2T1BURHE0FC000202")          # Oceanside B/54
V3 = vin_with_check("5TDKK3DC0BS086142")          # 198 000 миль


def row(vin: str, place: str, lot: str, miles: str = "120500", **kw) -> dict:
    base = {"auction": "CarMax", "vin": vin, "location": f"{place}, CA", "lot_number": lot, "year": "2015", "make": "Honda",
            "model": "Accord", "trim": "LX", "odometer_miles": miles, "sale_date": "Mon Dec 7, 9:00am PT", "auction_notes": "no announcements",
            "calc_verdict": "МОЖНО до $6,000", "calc_max_bid_usd": "6000", "market_estimate_usd": "5200", "lot_url": "", "photo_main_url": ""}
    return {**base, **kw}


ROWS = [row(V1, "Murrieta", "B/54"), row(V2, "Oceanside", "B/54", make="Toyota", model="Corolla", trim="LE"),
        row(V3, "Oceanside", "A/162", miles="198215", make="Toyota", model="Sienna", trim="LE"),
        row(vin_with_check("1HGCR2F30FA777777"), "Chino", "C/7", passed="1")]


class VinTest(unittest.TestCase):
    def test_check_digit(self):
        for v in ("3CZRM3H5XGG714019", "JM1BL1UG7C1619562", "5TDZK22C97S096772"):    # настоящие VIN
            self.assertTrue(scan.check_ok(v), v)
        self.assertFalse(scan.check_ok("3CZRM3H5XGG714018"))
        self.assertFalse(scan.check_ok("3CZRM3H5XGG71401"))

    def test_barcode_and_ocr_text(self):
        self.assertEqual(scan.vins_in("I3CZRM3H5XGG714019"), ["3CZRM3H5XGG714019"])         # штрихкод импортной машины
        self.assertEqual(scan.vins_in("3czrm3h5xgg714O19")[0], "3CZRM3H5XGG714019")         # O вместо нуля
        self.assertEqual(scan.vins_in("VIN: 3CZRM3H5X GG714019")[0], "3CZRM3H5XGG714019")
        self.assertIn("3CZRM3H5XGG714019", scan.fixes("3CZRM3H5XGG7140I9".replace("I", "1")))
        self.assertIn("JM1BL1UG7C1619562", scan.fixes("JM1BL1UG7C161956Z"))               # Z вместо 2

    def test_lot_number(self):
        for text in ("B54", "b-54", "B/054", "lot B 54", "B 54"):
            self.assertEqual(scan.lot_ref(text), "B/54", text)
        for text in ("54", "Honda", "3CZRM3H5XGG714019", ""):
            self.assertEqual(scan.lot_ref(text), "", text)


class MatchTest(unittest.TestCase):
    def test_lot_on_two_places(self):
        m = scan.match(["B54"], ROWS)
        self.assertEqual((m["row"], len(m["choices"])), (None, 2))
        m = scan.match(["B54"], ROWS, "CarMax Oceanside")            # площадка запомнилась — сразу её лот
        self.assertEqual((m["how"], m["vin"]), ("lot", V2))
        self.assertEqual(scan.match(["Z9"], ROWS)["note"], "лота Z/9 нет среди сохранённых лотов")

    def test_vin_exact_fixed_and_tail(self):
        self.assertEqual(scan.match([V1], ROWS)["how"], "vin")
        bad = V1[:12] + ("S" if V1[12] == "5" else "B" if V1[12] == "8" else "X") + V1[13:]
        m = scan.match([bad], ROWS)
        self.assertEqual((m["how"], m["vin"]), ("vin-fixed", V1))
        self.assertIn("исправлено", m["note"])
        m = scan.match([V3[-8:]], ROWS)
        self.assertEqual((m["how"], m["vin"]), ("tail", V3))
        m = scan.match(["3CZRM3H5XGG714019"], ROWS)                 # не среди лотов — VIN для NHTSA
        self.assertEqual((m["row"], m["vin"]), (None, "3CZRM3H5XGG714019"))


class DecodeTest(unittest.TestCase):
    def test_photo_of_code39(self):
        try:
            import zxingcpp
            from PIL import Image
        except ImportError:
            self.skipTest("нет zxing-cpp / Pillow")
        text = "I3CZRM3H5XGG714019"
        try:
            code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.Code39).to_image(scale=3)
            if not isinstance(code, Image.Image):                         # zxingcpp.Image: буфер (высота, ширина), 8 бит
                h, w = memoryview(code).shape
                code = Image.frombytes("L", (w, h), memoryview(code).tobytes())
            img = code
        except AttributeError:
            img = Image.fromarray(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code39, text, 900, 160))
        photo = Image.new("L", (1600, 1200), 235)                      # «фото»: штрихкод на стойке, повёрнут
        photo.paste(img.convert("L").rotate(8, expand=True, fillcolor=235), (250, 400))
        buf = io.BytesIO()
        photo.save(buf, "JPEG", quality=85)
        texts, err = scan.decode_image(buf.getvalue())
        self.assertEqual(err, "")
        self.assertIn(text, texts)
        self.assertEqual(scan.vins_in(texts[0]), ["3CZRM3H5XGG714019"])
        self.assertEqual(scan.decode_image(b"not a picture")[0], [])
        # снято издалека / телефон сжал: 2 точки на штрих — читается после увеличения
        small = photo.resize((int(photo.width * 0.62), int(photo.height * 0.62)), Image.BILINEAR)
        buf = io.BytesIO()
        small.save(buf, "JPEG", quality=90)
        self.assertIn(text, scan.decode_image(buf.getvalue())[0])


class ScanCarTest(unittest.TestCase):
    def setUp(self):
        app.FAVORITES_PATH.unlink(missing_ok=True)
        scan.SCANS_PATH.unlink(missing_ok=True)
        remote.take_commands()
        self.costs = load_costs(COSTS)

    def tearDown(self):
        app.FAVORITES_PATH.unlink(missing_ok=True)
        scan.SCANS_PATH.unlink(missing_ok=True)
        remote.take_commands()

    def run_scan(self, data):
        with mock.patch.object(app, "search_rows", return_value=[dict(r) for r in ROWS]), mock.patch.object(app, "find_pages", return_value=[]):
            return app.scan_car(data, [], app.PageCache(), self.costs)

    def test_lot_found_goes_to_list_and_asks_kbb(self):
        a = self.run_scan({"text": "b54", "place": "Murrieta"})
        self.assertTrue(a["ok"] and a["found"] and a["listed"])
        self.assertEqual((a["car"]["place"], a["car"]["lot"], a["car"]["ceiling"]), ("CarMax Murrieta", "B/54", "6000"))
        self.assertEqual(a["kbb"], "запрошен")
        self.assertTrue(a["carfax"].startswith("в очереди первой"))
        cmds = remote.take_commands()
        self.assertEqual([c["type"] for c in cmds], ["open-bg"])                       # платный Carfax не заказываем
        self.assertIn("kbb.com/honda/accord/2015", cmds[0]["url"])
        self.assertIn(V1, json.loads(urllib.parse.unquote(cmds[0]["cars"]))[0]["v"])
        card = app.load_favorites()[V1]
        self.assertTrue(card["scan_at"] and card["lane_run"] == "B/54")
        self.assertEqual(scan.load_scans()[V1]["lot"], "B/54")

    def test_high_miles_still_asks_kbb(self):
        a = self.run_scan({"text": V3})
        self.assertEqual(a["kbb"], "запрошен")                                         # 198 000 миль: выбрали сами
        self.assertEqual(remote.take_commands()[0]["type"], "open-bg")

    def test_ambiguous_lot_gives_choices(self):
        a = self.run_scan({"text": "B-54"})
        self.assertEqual(sorted(c["place"] for c in a["choices"]), ["CarMax Murrieta", "CarMax Oceanside"])
        self.assertFalse(remote.take_commands())
        a = self.run_scan({"vin": V2})                                                 # выбрали на телефоне
        self.assertEqual(a["car"]["vin"], V2)

    def test_not_a_lot_decoded_by_nhtsa_and_needs_miles(self):
        vin = "3CZRM3H5XGG714019"
        dec = {"year": "2016", "make": "Honda", "model": "CR-V", "trim": "EX"}
        with mock.patch.object(scan, "vpic", return_value=dec):
            a = self.run_scan({"text": vin})
            self.assertFalse(a["found"])
            self.assertTrue(a["need_miles"] and a["listed"])
            self.assertEqual(a["car"]["title"], "2016 Honda CR-V EX")
            self.assertFalse(remote.take_commands())
            a = self.run_scan({"vin": vin, "miles": "164,234"})
        self.assertEqual(a["kbb"], "запрошен")
        self.assertIn("kbb.com/honda/cr-v/2016", remote.take_commands()[0]["url"])
        fav = {r["vin"]: r for r in app.favorite_rows(set())}[vin]                     # строка окна из скана
        self.assertEqual((fav["source_file"], fav["odometer_miles"]), ("📷 скан на площадке", "164234"))

    def test_nothing_recognised(self):
        a = self.run_scan({"text": "Honda"})
        self.assertFalse(a["ok"])
        self.assertIn("не похоже", a["error"])


class ScannedRowTest(unittest.TestCase):
    def tearDown(self):
        app.FAVORITES_PATH.unlink(missing_ok=True)

    def test_scanned_car_stays_in_list(self):
        now = time.time()
        card = {"vin": V1, "title": "2015 Honda Accord LX", "at": now, "scan_at": now, "added": time.strftime("%Y-%m-%d")}
        r = {"auction": "CarMax", "vin": V1, "carmax_favorite": "0"}
        app.set_favorite(r, now + 600, card)                  # страница без звёздочки, сохранена после скана
        self.assertEqual(r["favorite"], "1")
        self.assertTrue(r["scanned"])
        card["removed_at"] = now + 900                         # звёздочку сняли позже скана — ушла
        r = {"auction": "CarMax", "vin": V1, "carmax_favorite": "0"}
        app.set_favorite(r, now + 600, card)
        self.assertEqual(r["favorite"], "")

    def test_scanned_car_first_for_carfax_without_kbb(self):
        plain = row(V2, "Oceanside", "B/54", kbb_private_party_usd="7000", kbb_entered="вручную")
        scanned = row(V3, "Oceanside", "A/162", auto_skip="1", scanned="30.11 10:42")
        self.assertTrue(app.carfax_auto_pool(scanned))         # без KBB и за 170 000 миль — всё равно
        self.assertFalse(app.carfax_auto_pool({**scanned, "scanned": ""}))
        with mock.patch.object(app, "carfax_auto_pause", return_value=("", "")), mock.patch.object(app, "CARFAX_AUTO_GAP", 0):
            app.CARFAX_AUTO_PATH.unlink(missing_ok=True)
            got = app.carfax_next([plain, scanned], {})
        app.CARFAX_AUTO_PATH.unlink(missing_ok=True)
        self.assertEqual(got["vin"], V3)


class AppLinkTest(unittest.TestCase):
    def test_window_opens_scan_from_app_link(self):
        """Приложение «Аукцион: заметки» открывает окно с #scan=<штрихкод>; вход по PIN адрес с #scan не теряет."""
        self.assertIn("scanFromHash", app.PAGE)
        self.assertIn("window.Native.scan()", app.PAGE)               # живой сканер Google в приложении вместо фото
        self.assertIn("location.href='/'+location.hash", app.LOGIN_PAGE)


class ScanHttpTest(unittest.TestCase):
    def test_post_scan_and_phone_allowed(self):
        self.assertIn("/api/scan", remote.REMOTE_POST)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([Path(".")], COSTS, app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(app, "search_rows", return_value=[dict(r) for r in ROWS]):
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/scan", method="POST",
                                             data=json.dumps({"text": V1[-6:]}).encode(), headers={"Content-Type": "application/json"})
                answer = json.loads(urllib.request.urlopen(req).read())
        finally:
            server.shutdown()
            app.FAVORITES_PATH.unlink(missing_ok=True)
            remote.take_commands()
        self.assertEqual((answer["how"], answer["vin"]), ("tail", V1))


import urllib.parse  # noqa: E402  (для unquote выше)

if __name__ == "__main__":
    unittest.main()
