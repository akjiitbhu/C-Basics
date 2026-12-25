import unittest

from tests.test_web import Client, PW, WebBase


class CostCentresWeb(WebBase):
    def setUp(self):
        super().setUp()
        self.admin()
        self.company()
        j = self.c.j
        self.rent = j("/api/ledgers", {"name": "Rent", "group": "Indirect Expenses"})[1]["id"]
        self.cash = [l["id"] for l in j("/api/ledgers")[1] if l["name"] == "Cash"][0]
        self.cust = j("/api/ledgers", {"name": "Acme", "group": "Sundry Debtors"})[1]["id"]
        self.item = j("/api/items", {"name": "Widget", "gst_rate": 18, "opening_qty": 50, "opening_value": "5000"})[1]["id"]

    def test_cc_masters_tagging_invoice_and_reports_by_web(self):
        j = self.c.j
        s, r = j("/api/costcentres", {"name": "Projects"})
        self.assertEqual(s, 200, r)
        top = r["id"]
        pune = j("/api/costcentres", {"name": "Pune site", "parent_id": top})[1]["id"]
        self.assertEqual(j("/api/costcentres", {"name": "pune site"})[0], 400)
        self.assertEqual([(c["name"], c["depth"]) for c in j("/api/costcentres")[1]], [("Projects", 0), ("Pune site", 1)])
        nature = {l["name"]: l["nature"] for l in j("/api/ledgers")[1]}
        self.assertEqual((nature["Rent"], nature["Cash"]), ("Expense", "Asset"))
        lines = [{"ledger_id": self.rent, "side": "Dr", "amount": "1000"}, {"ledger_id": self.cash, "side": "Cr", "amount": "1000"}]
        bad = j("/api/vouchers", {"vtype": "Payment", "date": "2026-04-10", "lines": lines, "allocs": [{"ledger_id": self.rent, "cc_id": pune, "amount": "2000"}]})
        self.assertEqual(bad[0], 400)
        s, r = j("/api/vouchers", {"vtype": "Payment", "date": "2026-04-10", "lines": lines, "allocs": [{"ledger_id": self.rent, "cc_id": pune, "amount": "1000"}]})
        self.assertEqual(s, 200, r)
        v = j(f"/api/voucher?id={r['id']}")[1]
        self.assertEqual([(a["cc"], a["amount"]) for a in v["allocs"]], [("Pune site", 1000.0)])
        self.assertEqual(j("/api/vouchers/update", {"id": r["id"], "date": "2026-04-10", "lines": lines})[0], 200)       # tags kept
        self.assertEqual(len(j(f"/api/voucher?id={r['id']}")[1]["allocs"]), 1)
        s, inv = j("/api/invoices", {"kind": "Sales", "date": "2026-04-12", "party_id": self.cust, "cost_centre": pune,
                                     "lines": [{"item_id": self.item, "qty": 1, "rate": "500", "gst_rate": 18}]})
        self.assertEqual(s, 200, inv)
        self.assertEqual(j(f"/api/voucher?id={inv['id']}")[1]["allocs"][0]["cc"], "Pune site")
        q = "start=2026-04-01&end=2026-04-30"
        rep = j(f"/api/report?name=Cost%20Centre%20Summary&{q}")[1]
        self.assertEqual([x[0].strip() for x in rep["rows"][:2]], ["Projects", "Pune site"])
        self.assertEqual(rep["rows"][0][1:3], ["1,000.00", "500.00"])
        self.assertEqual(j(f"/api/report?name=Cost%20Centre%20Breakup&cc_id={pune}&{q}")[0], 200)
        self.assertEqual(j(f"/api/report?name=Cost%20Centre%20Breakup&{q}")[0], 400)
        self.assertEqual(j("/api/costcentres/delete", {"id": pune})[0], 400)
        self.assertEqual(j("/api/costcentres/update", {"id": pune, "name": "Pune plant"})[0], 200)
        self.assertTrue(any("Cost centre" in a["action"] for a in j("/api/audit")[1]))

    def test_cc_roles_viewer_can_read_but_not_change(self):
        self.assertEqual(self.c.j("/api/users", {"username": "cview", "password": PW, "role": "viewer"})[0], 200)
        v = Client(self.base)
        self.assertEqual(v.j("/api/auth/login", {"username": "cview", "password": PW})[0], 200)
        self.assertEqual(v.j("/api/costcentres")[0], 200)
        for path, body in (("/api/costcentres", {"name": "X"}), ("/api/costcentres/update", {"id": 1, "name": "Y"}), ("/api/costcentres/delete", {"id": 1})):
            self.assertEqual(v.j(path, body)[0], 403, path)


if __name__ == "__main__":
    unittest.main()
