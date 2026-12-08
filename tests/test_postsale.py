"""08.12: Manheim Post-Sale Results (страница, сохранённая закладкой; по одной марке) → цена продажи машины из выгрузки
по году, марке и пробегу; «📋 Что проверить в Post-Sale Results» (синтетика)."""

from __future__ import annotations

import datetime as dt
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from lot_analyzer import resale, results

HEAD = ("Inventory,Vin,Year,Make,Model,Trim,Interior Color,Exterior Color,Odometer Value,Odometer Units,Drivetrain,Transmission Type,Engine Type,"
        "MMR,Condition Report Grade,Seller Name,Auction House,Pickup Location,Starts At,Ends At,Lane,Run,Bid Count,Bid Amount,Buy Now Price,"
        "Event Sale Name,Seller Comments,Status,Notes")


def export_row(vin, year, make, model, miles, seller, lane, run, mmr, inventory="Simulcast"):
    return (f"{inventory},{vin},{year},{make},{model},Base,Black,White,{miles},mi,FWD,Automatic,4 Cyl,{mmr},4.5,{seller},Manheim Riverside,"
            f"CA - Manheim Riverside,2026-12-08T17:30:00Z,,{lane},{run},0,0,0,Sale,,Live,")


def postsale_html(code, date, rows):
    head = "".join(f'<th><span class="ant-table-column-title">{c}</span></th>' for c in
                   ("Year", "Make", "Model", "Subseries", "Color", "Drs", "Cyl", "Fuel", "Trans", "4x4", "Radio", "Int", "Odometer", "Price"))
    body = "".join('<tr class="ant-table-row ant-table-row-level-0">' + "".join(f"<td class=\"ant-table-cell\">{c}</td>" for c in r) + "</tr>" for r in rows)
    return (f"<html><head><title>Manheim - Post-Sale Results - Vehicle Listing</title></head><body>"
            f"<a href='https://postsales.manheim.com/postsales/MarketReportVehicles?auctionID={code}&amp;saleDate={date}&amp;country=USA'>x</a>"
            f"<div>Post-Sale Results</div><div aria-current=\"page\">Manheim Riverside</div><table><thead><tr>{head}</tr></thead>"
            f"<tbody class=\"ant-table-tbody\"><tr aria-hidden=\"true\" class=\"ant-table-measure-row\"><th>Year</th></tr>{body}</tbody></table></body></html>")


class PostSaleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = mock.patch.object(resale, "PATH", self.tmp / "resale.json")
        self.patch.start()
        self.dl = self.tmp / "dl"
        self.dl.mkdir()
        rows = [export_row("1FMCU0J98HUA00001", 2017, "Ford", "Escape", 68111, "King House Auto Inc", 6, 88, 8400),
                export_row("3N1AB8DV5LY000002", 2020, "Nissan", "Sentra", 88589, "King House Auto Inc", 6, 96, 10250),
                export_row("1HGCR2F35GA000003", 2016, "Honda", "Accord", 120000, "Some Bank", 2, 5, 9000),          # не интересна
                export_row("JTDKN3DU0C5000004", 2015, "Toyota", "Prius", 99000, "My Car Inc", "", "", 9000, "Timed Sale")]   # OVE
        exp = self.dl / "Manheim Riverside 12:08:2026.csv"
        exp.write_text("\n".join([HEAD] + rows) + "\n", encoding="utf-8")
        self.page = self.dl / "Manheim_Manheim_Post_Sale_Results_Vehicle_Listin_2026-12-09_0930.html"
        self.page.write_text(postsale_html("RAA", "2026-12-08", [("2017", "FORD", "ESCAPE FWD", "TITANIUM", "WHITE", "4", "", "G", "A", "FWD", "", "", "68,111", "$9,100")]),
                             encoding="utf-8")
        self.now = time.mktime(dt.datetime(2026, 12, 9, 10, 0).timetuple())
        import os
        for p in (exp, self.page):
            os.utime(p, (self.now - 3600, self.now - 3600))

    def tearDown(self) -> None:
        self.patch.stop()

    def test_read_page(self) -> None:
        self.assertTrue(results.is_results_file(self.page))
        recs = results.read_file(self.page)
        self.assertEqual([(r["code"], r["date"], r["auction"], r["year"], r["make"], r["miles"], r["price"], r["outcome"]) for r in recs],
                         [("RAA", "2026-12-08", "Manheim Riverside", "2017", "FORD", "68111", "9100", "Sold")])

    def test_todo_and_link(self) -> None:
        history = {}
        todo = resale.postsale_todo([self.dl], history, now=self.now)
        self.assertEqual(len(todo), 1)
        g = todo[0]
        self.assertEqual((g["house"], g["date"], g["code"]), ("Manheim Riverside", "2026-12-08", "RAA"))
        self.assertIn("auctionID=RAA&saleDate=2026-12-08", g["url"])
        self.assertEqual(sorted(m["make"] for m in g["makes"]), ["Ford", "Nissan"])           # без банка и без OVE
        for r in results.read_file(self.page):
            history[r["key"]] = r
        todo = resale.postsale_todo([self.dl], history, now=self.now)
        done = {m["make"]: m["done"] for m in todo[0]["makes"]}
        self.assertEqual(done, {"Ford": True, "Nissan": False})                              # Ford сохранили — ✓
        self.assertEqual(todo[0]["makes"][0]["make"], "Nissan")                               # несделанное — первым
        html = resale.todo_html(todo)
        self.assertIn("📋 Что проверить в Post-Sale Results", html)
        self.assertIn("☐ <b>Nissan</b>", html)
        self.assertEqual(resale.postsale_todo([self.dl], history, now=self.now - 86400), [])  # в день торгов итогов ещё нет

    def test_sold_price_reaches_resale(self) -> None:
        history = {"cm": {"key": "cm", "date": "2026-11-30", "auction": "CarMax Murrieta", "lot": "B/43", "vin": "1FMCU0J98HUA00001", "year": "2017",
                          "make": "Ford", "model": "Escape Titanium", "miles": "68054", "outcome": "Sold", "price": "6200", "buyer": "QUADRUM AUTO GROUP"}}
        for r in results.read_file(self.page):
            history[r["key"]] = r
        resale.refresh([self.dl], history, now=self.now)
        car = resale.load()["cars"]["1FMCU0J98HUA00001"]
        self.assertEqual([(s["date"], s["price"]) for s in car["sold"]], [("2026-12-08", 9100.0)])
        row = next(r for r in resale.rows(resale.load()) if r["vin"] == "1FMCU0J98HUA00001")
        self.assertEqual((row["ask_kind"], row["markup"]), ("продана", 2900))


if __name__ == "__main__":
    unittest.main()
