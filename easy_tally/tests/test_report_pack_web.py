import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_web import Client, PW, WebBase

Q = "start=2026-04-01&end=2026-06-30"


class ReportPackOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin(); self.company()
        c = self.c
        self.L = lambda name, group, **kw: c.j("/api/ledgers", {"name": name, "group": group, **kw})[1]["id"]
        self.hdfc = self.L("HDFC", "Bank Accounts", opening="100000")
        self.L("Capital", "Capital Account", opening="100000", side="Cr")
        self.acme = self.L("Acme", "Sundry Debtors", state="29")
        self.rent = self.L("Rent", "Indirect Expenses")
        self.item = c.j("/api/items", {"name": "Widget", "hsn": "8501", "gst_rate": 18})[1]["id"]
        self.sale = c.j("/api/invoices", {"kind": "Sales", "date": "2026-04-05", "party_id": self.acme, "ref": "S1",
                                          "lines": [{"item_id": self.item, "qty": "4", "rate": "200"}]})[1]["id"]
        self.pay = c.j("/api/vouchers", {"vtype": "Payment", "date": "2026-04-06", "lines": [
            {"ledger_id": self.rent, "side": "Dr", "amount": "500"}, {"ledger_id": self.hdfc, "side": "Cr", "amount": "500"}]})[1]["id"]

    def report(self, name, **extra):
        from urllib.parse import urlencode
        s, r = self.c.j("/api/report?" + urlencode({"name": name, "start": "2026-04-01", "end": "2026-06-30", **extra}))
        self.assertEqual(s, 200, r)
        return r

    def test_catalog_is_offered_with_what_each_report_needs(self):
        meta = self.c.j("/api/meta")[1]
        cat = {x["name"]: x for x in meta["report_catalog"]}
        self.assertEqual(cat["Stock Ledger"]["params"], ["item"])
        self.assertEqual(cat["Trial Balance"]["asof"], True)
        self.assertEqual({x["category"] for x in cat.values()} >= {"Books", "Statements", "Registers", "GST", "Stock", "Outstanding"}, True)
        self.assertEqual(meta["reports"], list(cat))

    def test_links_travel_with_the_report_and_survive_json(self):
        r = self.report("Day Book")
        i = [x[3] for x in r["rows"]].index("Rent")
        self.assertEqual(r["links"][i]["3"], ["ledger", self.rent])                 # JSON keys are strings
        self.assertEqual(r["links"][i]["1"], ["voucher", self.pay])

    def test_parameters_reach_the_reports(self):
        self.assertEqual(self.report("Voucher Register", vtype="Payment")["rows"][0][4], "500.00")
        self.assertEqual(self.report("Stock Ledger", item_id=self.item)["rows"][1][1], "Sales")
        g = self.report("Group Summary", group="Current Assets")
        self.assertIn("Bank Accounts", [r[0].strip() for r in g["rows"]])
        self.assertEqual(self.report("Sales Register")["rows"][-1][9], "944.00")
        for name, extra in (("Stock Ledger", {}), ("Voucher Register", {}), ("Ledger Statement", {}), ("Group Summary", {"group": "Nope"})):
            from urllib.parse import urlencode
            s, e = self.c.j("/api/report?" + urlencode({"name": name, "start": "2026-04-01", "end": "2026-06-30", **extra}))
            self.assertEqual(s, 400, name)

    def test_csv_export_works_for_the_new_reports(self):
        s, body = self.c.call(f"/api/report.csv?name=Receipts%20%26%20Payments&{Q}")
        self.assertEqual(s, 200)
        self.assertIn(b"Receipts & Payments", body)

    def test_voucher_view_gets_item_names(self):
        v = self.c.j(f"/api/voucher?id={self.sale}")[1]
        self.assertEqual(v["invoice"]["lines"][0]["name"], "Widget")
        self.assertEqual(self.c.j(f"/api/voucher?id={self.pay}")[1]["invoice"], None)

    def test_report_pack_viewer_can_run_and_drill_but_nothing_else(self):
        self.c.j("/api/users", {"username": "view1", "password": PW, "role": "viewer"})
        v = Client(self.base); v.j("/api/auth/login", {"username": "view1", "password": PW})
        mine = [x["slug"] for x in v.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        v.j("/api/company/open", {"slug": mine})
        self.assertEqual(v.j(f"/api/report?name=Cash%20Flow&{Q}")[0], 200)
        self.assertEqual(v.j(f"/api/voucher?id={self.sale}")[0], 200)
        self.assertEqual(Client(self.base).j(f"/api/report?name=Cash%20Flow&{Q}")[0], 401)


if __name__ == "__main__":
    unittest.main()
