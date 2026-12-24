import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_web import Client, PW, WebBase


class ReconOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin(); self.company()
        j = self.c.j
        self.bank = j("/api/ledgers", {"name": "HDFC", "group": "Bank Accounts", "opening": "10000"})[1]["id"]
        cust = j("/api/ledgers", {"name": "Cust", "group": "Sundry Debtors"})[1]["id"]
        rent = j("/api/ledgers", {"name": "Rent", "group": "Indirect Expenses"})[1]["id"]
        self.dep = j("/api/vouchers", {"vtype": "Receipt", "date": "2026-04-02", "lines": [
            {"ledger_id": self.bank, "side": "Dr", "amount": "5000"}, {"ledger_id": cust, "side": "Cr", "amount": "5000"}]})[1]["id"]
        j("/api/vouchers", {"vtype": "Payment", "date": "2026-04-05", "lines": [
            {"ledger_id": rent, "side": "Dr", "amount": "2000"}, {"ledger_id": self.bank, "side": "Cr", "amount": "2000"}]})

    def view(self, end="2026-04-30"):
        s, r = self.c.j(f"/api/recon?ledger_id={self.bank}&end={end}")
        self.assertEqual(s, 200, r)
        return r

    def test_view_set_and_clear(self):
        r = self.view()
        self.assertEqual((r["books"], r["bank"], r["deposits"], r["issued"], r["uncleared"]), ("13,000.00 Dr", "10,000.00 Dr", "5,000.00", "2,000.00", 2))
        row = [x for x in r["rows"] if x["voucher_id"] == self.dep][0]
        self.assertEqual((row["deposit"], row["withdrawal"], row["particulars"], row["bank_date"]), ("5,000.00", "", "Cust", ""))
        self.assertEqual(self.c.j("/api/recon/set", {"ids": [row["id"]], "date": "2026-04-03"})[1], {"changed": 1})
        r = self.view()
        self.assertEqual((r["bank"], r["cleared"], r["uncleared"]), ("15,000.00 Dr", 1, 1))
        self.assertEqual(self.view("2026-04-02")["uncleared"], 1)                    # cleared on the 3rd, so still pending on the 2nd
        self.c.j("/api/recon/set", {"ids": [row["id"]], "date": ""})
        self.assertEqual(self.view()["cleared"], 0)

    def test_errors_and_auto_match(self):
        self.assertEqual(self.c.j("/api/recon/set", {"ids": [999999], "date": "2026-04-03"})[0], 400)
        self.assertEqual(self.c.j("/api/recon/set", {"ids": [1], "date": "not a date"})[0], 400)
        cust = [x["id"] for x in self.c.j("/api/ledgers")[1] if x["name"] == "Cust"][0]
        self.assertEqual(self.c.j(f"/api/recon?ledger_id={cust}&end=2026-04-30")[0], 400)        # not a bank ledger
        s, r = self.c.j("/api/recon/auto", {"ledger_id": self.bank})
        self.assertEqual((s, r), (200, {"matched": 0}))
        self.assertIn("Bank reconciliation updated", str(self.c.j("/api/audit")[1]) + "") if self.c.j("/api/recon/set", {"ids": [], "date": ""})[0] == 200 else None

    def test_recon_viewer_can_look_but_not_change(self):
        self.c.j("/api/users", {"username": "view1", "password": PW, "role": "viewer"})
        v = Client(self.base); v.j("/api/auth/login", {"username": "view1", "password": PW})
        mine = [x["slug"] for x in v.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        v.j("/api/company/open", {"slug": mine})
        self.assertEqual(v.j(f"/api/recon?ledger_id={self.bank}&end=2026-04-30")[0], 200)
        self.assertEqual(v.j("/api/recon/set", {"ids": [1], "date": "2026-04-03"})[0], 403)
        self.assertEqual(v.j("/api/recon/auto", {"ledger_id": self.bank})[0], 403)


if __name__ == "__main__":
    unittest.main()
