import unittest

from tests.test_web import Client, PW, WebBase


class BudgetsWeb(WebBase):
    def setUp(self):
        super().setUp()
        self.admin()
        self.company()
        j = self.c.j
        self.rent = j("/api/ledgers", {"name": "Rent", "group": "Indirect Expenses"})[1]["id"]
        self.cash = [l["id"] for l in j("/api/ledgers")[1] if l["name"] == "Cash"][0]

    def test_budget_create_edit_report_and_delete_by_web(self):
        j = self.c.j
        s, r = j("/api/budgets", {"name": "FY plan", "start": "2026-04-01", "end": "2027-03-31"})
        self.assertEqual(s, 200, r)
        bid = r["id"]
        self.assertEqual(j("/api/budgets", {"name": "fy plan", "start": "2026-04-01", "end": "2027-03-31"})[0], 400)
        self.assertEqual(j("/api/budgets")[1][0]["months"], 12)
        s, e = j("/api/budgets/lines", {"id": bid, "rows": [{"ledger_id": self.cash, "amounts": {"2026-04": 5}}]})
        self.assertEqual(s, 400)
        self.assertIn("income and expense", e["error"])
        self.assertEqual(j("/api/budgets/lines", {"id": bid, "rows": [{"ledger_id": self.rent, "cc_id": "", "amounts": {"2026-04": "1000", "2026-05": "1000"}}]})[0], 200)
        g = j(f"/api/budget?id={bid}")[1]
        self.assertEqual((g["rows"][0]["ledger"], g["rows"][0]["amounts"]["2026-04"], len(g["months"])), ("Rent", 1000.0, 12))
        self.assertEqual(j("/api/vouchers", {"vtype": "Payment", "date": "2026-04-10", "lines": [
            {"ledger_id": self.rent, "side": "Dr", "amount": "1500"}, {"ledger_id": self.cash, "side": "Cr", "amount": "1500"}]})[0], 200)
        rep = j(f"/api/report?name=Budget%20vs%20Actual&budget_id={bid}&start=2026-04-01&end=2026-04-30")[1]
        rent = [x for x in rep["rows"] if x[0].strip() == "Rent"][0]
        self.assertEqual(rent[1:4], ["1,000.00", "1,500.00", "(500.00)"])
        self.assertTrue(rep["red"][rep["rows"].index(rent)])
        self.assertEqual(j("/api/report?name=Budget%20vs%20Actual&start=2026-04-01&end=2026-04-30")[0], 400)
        s, r2 = j("/api/budgets", {"name": "Copy", "start": "2026-04-01", "end": "2027-03-31", "from_start": "2025-04-01", "uplift": "abc"})
        self.assertEqual(s, 400)
        self.assertEqual(len(j("/api/budgets")[1]), 1)                       # the failed copy left nothing behind
        self.assertEqual(j("/api/budgets/delete", {"id": bid})[0], 200)
        self.assertEqual(j("/api/budgets")[1], [])
        self.assertTrue(any("Budget" in a["action"] for a in j("/api/audit")[1]))

    def test_budget_roles(self):
        self.assertEqual(self.c.j("/api/users", {"username": "bview", "password": PW, "role": "viewer"})[0], 200)
        v = Client(self.base)
        self.assertEqual(v.j("/api/auth/login", {"username": "bview", "password": PW})[0], 200)
        self.assertEqual(v.j("/api/budgets")[0], 200)
        for path, body in (("/api/budgets", {"name": "X", "start": "2026-04-01", "end": "2027-03-31"}), ("/api/budgets/lines", {"id": 1, "rows": []}),
                           ("/api/budgets/delete", {"id": 1})):
            self.assertEqual(v.j(path, body)[0], 403, path)


if __name__ == "__main__":
    unittest.main()
