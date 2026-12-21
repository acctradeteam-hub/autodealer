"""21.12: разбор дня торгов — сам, по файлу записи торгов auction_all_….csv (синтетика): площадки против прошлого такого же
дня недели, ваши ставки с цепочкой ставок, друзья-дилеры (MY CAR INC и MY CAR CORP — один), что ушло не дороже потолка,
вернувшиеся машины, Carfax 1 владелец / 0 ДТП, страница и Excel; страница /day_review и /day_review.xlsx в программе."""

from __future__ import annotations

import io
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from lot_analyzer import app, day_review

HEAD = ("Дата торгов,Аукцион,Штат,\"По прямой от 92620, mi\",\"По дороге ≈, mi\",Лейн,Лот #,Год,Марка / модель,VIN,Цвет,\"Пробег, mi\",Строка,Результат,"
        "Цена продажи,Бейдж покупателя,Покупатель,Примечание,2-й участник (андербиддер),Ставка андербиддера,Макс. ставка дилера,Кол-во ставок,"
        "Кол-во дилеров,Asking (старт),Floor (последний),Время продажи,Лесенка ставок,Шаг №,Время ставки,Тип ставки,Бейдж,Дилер,Сумма ставки,Текст")


def lot(day, place, lane, run, year, car, vin, miles, price, buyer, under, ladder):
    """Строка «ИТОГ» и строки ставок: ladder — [(дилер, сумма)]."""
    rows = [f"{day},CarMax {place},CA,50,60,{lane},{run},{year},{car},{vin},White,{miles},ИТОГ,{'Продано' if price else 'Не продано'},{price or ''},1,{buyer},,"
            f"{under},{ladder[-2][1] if len(ladder) > 1 else ''},{price or ''},{len(ladder)},{len({d for d, _ in ladder})},1000,,08:30:00,,,,,,,,"]
    for i, (dealer, amount) in enumerate(ladder, 1):
        rows.append(f"{day},CarMax {place},CA,50,60,{lane},{run},{year},{car},{vin},White,{miles},ставка,Продано,{price or ''},1,{buyer},,,,,,,,,,,"
                    f"{i},08:2{i % 10}:00,Дилер,1,{dealer},{amount},")
    return rows


def write(path: Path, rows: list[str]) -> None:
    path.write_text(HEAD + "\n" + "\n".join(rows) + "\n", encoding="utf-8-sig")


class DayReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.dl = self.tmp / "dl"
        self.dl.mkdir()
        # прошлый понедельник 14.12: MY CAR CORP купил Civic
        write(self.dl / "auction_all_2026-12-14_1600.csv",
              lot("2026-12-14", "Murrieta", "A", "1", 2015, "Honda Civic LX", "2HGFB2F50FH000001", 90000, 6000, "MY CAR CORP", "AUTOANTS LLC",
                  [("AUTOANTS LLC", 5800), ("MY CAR CORP", 6000)]))
        # тот же день, ранний неполный файл — не берётся
        write(self.dl / "auction_all_2026-12-21_0930.csv",
              lot("2026-12-21", "Murrieta", "A", "1", 2016, "Honda Civic EX", "2HGFC2F50GH000002", 80000, 7000, "WILLYS AUTO LLC", "AUTOANTS LLC",
                  [("AUTOANTS LLC", 6500), ("WILLYS AUTO LLC", 7000)]))
        write(self.dl / "auction_all_2026-12-21_1600.csv",
              lot("2026-12-21", "Murrieta", "A", "1", 2016, "Honda Civic EX", "2HGFC2F50GH000002", 80000, 7000, "WILLYS AUTO LLC", "AUTOANTS LLC",
                  [("AUTOANTS LLC", 6500), ("WILLYS AUTO LLC", 6800), ("AUTOANTS LLC", 6900), ("WILLYS AUTO LLC", 7000)])
              + lot("2026-12-21", "Oceanside", "B", "7", 2014, "Toyota Corolla LE", "2T1BURHE0EC000003", 120000, 5000, "AUTOANTS LLC", "MY CAR INC",
                    [("MY CAR INC", 4800), ("AUTOANTS LLC", 5000)])
              + lot("2026-12-21", "Oceanside", "B", "9", 2013, "Toyota Camry SE", "4T1BF1FK0DU000004", 130000, 6200, "QUADRUM AUTO GROUP", "ZEE MOTORS INC",
                    [("ZEE MOTORS INC", 6000), ("QUADRUM AUTO GROUP", 6200)])
              + lot("2026-12-21", "Oceanside", "B", "10", 2015, "Honda Accord EX", "1HGCR2F70FA000005", 110000, 8000, "ROCKFORD AUTO SALES", "",
                    [("ROCKFORD AUTO SALES", 8000)]))
        self.forecasts = {
            "2HGFC2F50GH000002|2026-12-21": {"kbb_private_party_usd": "10000", "kbb_kind": "KBB", "market_estimate_usd": "7200", "calc_max_bid_usd": "7500",
                                             "verdict": "МОЖНО до $7,500", "auction_notes": "no announcements", "my_proxy_usd": "6900"},
            "2T1BURHE0EC000003|2026-12-21": {"kbb_private_party_usd": "7000", "kbb_kind": "KBB", "market_estimate_usd": "5200", "calc_max_bid_usd": "5600",
                                             "verdict": "МОЖНО до $5,600", "auction_notes": "Prior lease"},
            "4T1BF1FK0DU000004|2026-12-21": {"kbb_private_party_usd": "9000", "kbb_kind": "KBB", "market_estimate_usd": "6500", "calc_max_bid_usd": "6900",
                                             "verdict": "МОЖНО до $6,900", "auction_notes": "Major engine defect"},
            "1HGCR2F70FA000005|2026-12-21": {"kbb_private_party_usd": "10500", "kbb_kind": "KBB", "market_estimate_usd": "7600", "calc_max_bid_usd": "8200",
                                             "verdict": "МОЖНО до $8,200", "auction_notes": "no announcements"},
        }
        self.history = {"k1": {"vin": "1HGCR2F70FA000005", "date": "2026-11-30", "outcome": "Sold", "price": "7400", "buyer": "AUTO EMPIRE"}}
        self.carfax = {"1HGCR2F70FA000005": {"summary": {"owners": 1, "accidents": 0}},
                       "2HGFC2F50GH000002": {"summary": {"owners": 3, "accidents": 1}}}
        self.dealers = ["WILLYS AUTO", "MY CAR INC", "QUADRUM AUTO GROUP", "AUTO EMPIRE", "ZEE MOTORS"] + list(day_review.EXTRA_DEALERS)   # ZEE — дважды

    def test_files_and_ladder(self) -> None:
        found = day_review.files([self.dl])
        self.assertEqual(list(found), ["2026-12-14", "2026-12-21"])
        self.assertEqual(found["2026-12-21"].name, "auction_all_2026-12-21_1600.csv")        # самый полный файл дня
        lots, steps = day_review.read(found["2026-12-21"])
        self.assertEqual(len(lots), 4)
        who, chain = day_review.ladder(steps["2HGFC2F50GH000002"], "WILLYS AUTO LLC")
        self.assertEqual(who, "✔ WILLYS AUTO $7,000 · AUTOANTS $6,900")
        self.assertEqual(chain, "AUTOANTS 6,500 → WILLYS AUTO 6,800 → AUTOANTS 6,900 → WILLYS AUTO 7,000")
        self.assertEqual(day_review.latest([self.dl])["day"], "2026-12-21")

    def test_build(self) -> None:
        rep = day_review.build("2026-12-21", day_review.files([self.dl]), self.forecasts, self.history, self.dealers, self.carfax)
        self.assertEqual(rep["prev_days"], ["2026-12-14"])                                     # прошлый понедельник
        self.assertEqual(rep["head"]["sold"], 4)
        s = rep["ours_summary"]
        self.assertEqual((s["lots"], s["won"], s["below"]), (2, 1, 1))
        civic = next(o for o in rep["ours"] if o["vin"] == "2HGFC2F50GH000002")
        self.assertEqual((civic["my_max"], civic["gap"], civic["mp"]), (6900, 100, 6900))
        self.assertIn("не дороже нашего потолка", civic["verdict_text"])
        self.assertIn("AUTOANTS 6,900", civic["chain"])
        friends = {f["dealer"]: f for f in rep["friends"]}
        self.assertEqual(friends["WILLYS AUTO"]["n"], 1)
        self.assertEqual(friends["MY CAR INC"]["second"], 1)                                   # сегодня — вторые за MY CAR INC
        self.assertEqual(friends["MY CAR INC"]["prev"], {"2026-12-14": 1})                      # MY CAR CORP — тот же дилер
        self.assertEqual(friends["ZEE MOTORS"]["second"], 1)
        self.assertEqual(friends["QUADRUM AUTO GROUP"]["heavy"], 1)
        # 21.12: у каждого друга — машины с линией, лотом и VIN; где ставил и проиграл; покупки за прошлые дни
        willys = friends["WILLYS AUTO"]["cars"][0]
        self.assertEqual((willys["place"], willys["lane"], willys["run"], willys["vin"], willys["price"]), ("Murrieta", "A", "1", "2HGFC2F50GH000002", 7000))
        self.assertEqual([(c["vin"], c["their"], c["buyer"]) for c in friends["ZEE MOTORS"]["lost"]], [("4T1BF1FK0DU000004", 6000, "QUADRUM AUTO GROUP")])
        old = friends["MY CAR INC"]["history"]
        self.assertEqual([(c["date"], c["buyer"], c["lane"], c["run"], c["vin"], c["price"]) for c in old],
                         [("2026-12-14", "MY CAR CORP", "A", "1", "2HGFB2F50FH000001", 6000)])
        self.assertEqual(len([f for f in rep["friends"] if f["dealer"] == "MY CAR INC"]), 1)
        self.assertEqual([r["vin"] for r in rep["below"]][:2], ["2T1BURHE0EC000003", "2HGFC2F50GH000002"])   # чистые — сверху
        self.assertEqual(rep["returned"][0]["first_buyer"], "AUTO EMPIRE")
        self.assertAlmostEqual(rep["returned"][0]["change"], 8000 / 7400 - 1)
        groups = {g["group"]: g for g in rep["carfax"]["groups"]}
        self.assertEqual(groups["1 владелец, 0 ДТП"]["n"], 1)
        self.assertAlmostEqual(groups["1 владелец, 0 ДТП"]["kbb_share"], 8000 / 10500)
        self.assertEqual([c["vin"] for c in rep["carfax"]["chances"]], ["1HGCR2F70FA000005"])
        self.assertEqual(rep["major"]["n"], 1)
        self.assertEqual(rep["trend"][-1]["day"], "2026-12-21")
        page = day_review.page(rep)
        for part in ("Торги 21.12 (пн)", "Ваши ставки", "кто торговался", "WILLYS AUTO", "Carfax: 1 владелец и 0 ДТП", "⬇ Excel", "Недельные тренды",
                     "WILLYS AUTO: купил 1", "2HGFC2F50GH000002", "Ставил, но не купил", "Покупки за прошлые дни"):
            self.assertIn(part, page)
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(day_review.xlsx(rep)))
        self.assertIn("Ваши ставки", book.sheetnames)
        for name in ("Друзья — что купили", "Друзья — где ставили", "Друзья — прошлые дни"):
            self.assertIn(name, book.sheetnames)
        ws = book["Ваши ставки"]
        head = [c.value for c in ws[1]]
        self.assertEqual(head[-2:], ["Кто торговался (макс. ставка)", "Цепочка ставок"])
        self.assertTrue(all(len(n) <= 31 for n in book.sheetnames))

    def test_empty_and_endpoint(self) -> None:
        self.assertIn("Файлов записи торгов", day_review.page({}))
        self.assertTrue(day_review.xlsx({}))
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler([self.dl], Path(app.DEFAULT_COSTS_PATH), app.PageCache()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/day_review") as r:
                page = r.read().decode("utf-8")
            self.assertIn("Торги 21.12", page)
            self.assertIn("WILLYS AUTO", page)
            with urllib.request.urlopen(base + "/day_review.xlsx?day=2026-12-14") as r:
                self.assertIn("spreadsheetml", r.headers["Content-Type"])
                self.assertGreater(len(r.read()), 1000)
            with urllib.request.urlopen(base + "/") as r:
                window = r.read().decode("utf-8")
            self.assertIn("📋 Разбор дня", window)
            self.assertIn("dayReviewBanner(d)+winLevelBanner(d)", window)
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
