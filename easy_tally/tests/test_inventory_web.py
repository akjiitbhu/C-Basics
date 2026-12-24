import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_web import Client, PW, WebBase


class InventoryOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin(); self.company()
        j = self.c.j
        self.item = j("/api/items", {"name": "Widget", "gst_rate": 18, "opening_qty": "10", "opening_value": "1000", "reorder_level": "15"})[1]["id"]
        self.cust = j("/api/ledgers", {"name": "Cust", "group": "Sundry Debtors"})[1]["id"]
        self.main = j("/api/godowns")[1][0]["id"]
        self.pune = j("/api/godowns", {"name": "Pune"})[1]["id"]

    def test_godowns_transfer_adjust_and_delete(self):
        j = self.c.j
        self.assertEqual([g["name"] for g in j("/api/godowns")[1]], ["Main Location", "Pune"])
        self.assertEqual(j("/api/godowns", {"name": "Pune"})[0], 400)
        s, t = j("/api/stock/transfer", {"date": "2026-04-05", "item_id": self.item, "qty": "4", "from_id": self.main, "to_id": self.pune, "narration": "move"})
        self.assertEqual(s, 200, t)
        self.assertEqual(j("/api/stock/transfer", {"date": "2026-04-05", "item_id": self.item, "qty": "4", "from_id": self.main, "to_id": self.main})[0], 400)
        a = j("/api/stock/adjust", {"date": "2026-04-06", "item_id": self.item, "qty": "-1", "godown_id": self.pune, "narration": "broken"})[1]["id"]
        moves = j("/api/stock/moves")[1]
        self.assertEqual([(m["kind"], m["qty"], m["godown"], m["to_godown"]) for m in moves], [("Adjustment", "-1", "Pune", ""), ("Transfer", "4", "Main Location", "Pune")])
        self.assertEqual(j("/api/godowns/delete", {"id": self.pune})[0], 400)                    # in use
        self.assertEqual(j("/api/stock/moves/delete", {"id": a})[0], 200)
        self.assertEqual(j("/api/stock/moves/delete", {"id": 9999})[0], 400)
        s, r = j("/api/report?name=Godown-wise%20Stock&start=2026-04-01&end=2026-06-30")
        self.assertEqual([x for x in r["rows"] if x[0] == "Widget"][0][2:], ["6", "4", "10"])
        self.assertIn("Stock transferred", str(j("/api/audit")[1]))

    def test_invoice_lines_carry_godown_batch_expiry_and_stock_check_setting(self):
        j = self.c.j
        s, r = j("/api/invoices", {"kind": "Purchase", "date": "2026-04-02", "party_id": self.cust, "lines": [
            {"item_id": self.item, "qty": "5", "rate": "100", "godown_id": self.pune, "batch_no": "B1", "expiry": "2026-12-31"}]})
        self.assertEqual(s, 200, r)
        ln = j(f"/api/voucher?id={r['id']}")[1]["invoice"]["lines"][0]
        self.assertEqual((ln["godown_id"], ln["batch_no"], ln["expiry"]), (self.pune, "B1", "2026-12-31"))
        self.assertEqual(j("/api/settings", {"stock_check": "block"})[0], 200)
        s, e = j("/api/invoices", {"kind": "Sales", "date": "2026-04-10", "party_id": self.cust, "lines": [
            {"item_id": self.item, "qty": "6", "rate": "200", "godown_id": self.pune}]})
        self.assertEqual(s, 400); self.assertIn("Not enough stock", str(e))
        self.assertEqual(j("/api/invoices", {"kind": "Sales", "date": "2026-04-10", "party_id": self.cust, "lines": [
            {"item_id": self.item, "qty": "5", "rate": "200", "godown_id": self.pune, "batch_no": "B1"}]})[0], 200)
        self.assertEqual(j("/api/settings", {"stock_check": "maybe"})[0], 400)
        self.assertEqual(j("/api/stock/opening_batch", {"item_id": self.item, "batch_no": "OLD", "qty": "3", "expiry": "2026-05-01"})[0], 200)
        s, r = j("/api/report?name=Expiry%20Report&start=2026-04-01&end=2026-06-30")
        self.assertEqual([x[1] for x in r["rows"]], ["OLD"])

    def test_item_reorder_level_edit_and_report(self):
        j = self.c.j
        self.assertEqual([x for x in j("/api/items")[1] if x["id"] == self.item][0]["reorder_level"], "15")
        s, r = j("/api/report?name=Reorder%20Report&start=2026-04-01&end=2026-06-30")
        self.assertEqual(r["rows"], [["Widget", "Nos", "10", "15", "5"]])
        j("/api/items/update", {"id": self.item, "reorder_level": "5"})
        self.assertEqual(j("/api/report?name=Reorder%20Report&start=2026-04-01&end=2026-06-30")[1]["rows"], [])
        self.assertEqual(j("/api/items/update", {"id": self.item, "reorder_level": "-3"})[0], 400)

    def test_viewer_can_read_but_not_change_inventory(self):
        self.c.j("/api/users", {"username": "viewinv", "password": PW, "role": "viewer"})
        v = Client(self.base); v.j("/api/auth/login", {"username": "viewinv", "password": PW})
        mine = [x["slug"] for x in v.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        v.j("/api/company/open", {"slug": mine})
        self.assertEqual((v.j("/api/godowns")[0], v.j("/api/stock/moves")[0]), (200, 200))
        for path, body in (("/api/godowns", {"name": "X"}), ("/api/stock/transfer", {}), ("/api/stock/adjust", {}),
                           ("/api/stock/moves/delete", {"id": 1}), ("/api/stock/opening_batch", {}), ("/api/godowns/delete", {"id": 1})):
            self.assertEqual(v.j(path, body)[0], 403, path)


if __name__ == "__main__":
    unittest.main()
