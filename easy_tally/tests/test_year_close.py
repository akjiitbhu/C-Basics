import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import reports
from easytally.accounting import Books
from tests.test_report_pack import book
from tests.test_web import PW, WebBase

END = "2026-06-30"


def old_year(tc):
    b = book(tc)
    b.add_ledger("Rent Payable", "Provisions")
    b.add_stock_item("Opening Item", hsn="9999", gst_rate=5, opening_qty=10, opening_value="500")
    b.conn.execute("UPDATE ledgers SET opening = opening - 50000 WHERE name='Capital'")      # opening stock needs matching capital
    b.add_stock_item("Freight", unit="Job", gst_rate=18, is_service=True)
    b.conn.execute("INSERT INTO bank_rules(keyword, ledger_id) VALUES ('RENT', ?)", (b.ledger_id("Rent"),)); b.conn.commit()
    return b


def open_new(tc, name):
    n = Books.open(name)
    tc.addCleanup(n.close)
    return n


class YearClose(unittest.TestCase):
    def setUp(self):
        self.b = old_year(self)

    def test_the_old_year_balances_to_start_with(self):
        # The sample books have a stock-bearing opening balance sheet that is internally consistent by construction.
        bs = reports.balance_sheet(self.b, END)
        self.assertNotIn("Difference (check opening balances)", [r[0] for r in bs.rows])

    def test_new_year_opens_with_the_closing_figures_and_balances(self):
        plan = self.b.year_close_plan(END)
        r = self.b.close_year(END, "Pack Next Year", lock=False)
        n = open_new(self, r["slug"])
        old_bal = self.b.balances(upto="2026-06-30")
        for l in self.b.ledgers():
            if l["nature"] in ("Asset", "Liability") and l["name"] != "Profit & Loss A/c (b/f)":
                self.assertEqual(n.balances()[n.ledger_id(l["name"])], old_bal[l["id"]], l["name"])
            elif l["nature"] in ("Income", "Expense"):
                self.assertEqual(n.balances()[n.ledger_id(l["name"])], 0, l["name"])
        self.assertEqual(n.balances()[n.ledger_id("Profit & Loss A/c (b/f)")], -plan["profit"])
        # stock: weighted-average closing carried as the new opening
        old_stock = {p[0]["name"]: (p[3], p[5]) for p in reports.stock_positions(self.b, END)}
        new_stock = {i["name"]: (i["opening_qty"], i["opening_value"]) for i in n.stock_items()}
        for name, v in old_stock.items():
            self.assertEqual(new_stock[name], v, name)
        self.assertEqual(new_stock["Freight"], (0, 0))
        self.assertEqual(sum(i["is_service"] for i in n.stock_items()), 1)
        # statements of the new year
        self.assertNotIn("Difference (check opening balances)", [x[0] for x in reports.balance_sheet(n, "2026-07-01").rows])
        bs = {x[0].strip(): x[1] for x in reports.balance_sheet(n, "2026-07-01").rows}
        self.assertEqual(bs["Profit & Loss A/c (net, to date)"], "0.00")
        self.assertEqual(bs["Total Assets"], bs["Total Liabilities"])
        pl = {x[0].strip(): x for x in reports.run_report(n, "Profit & Loss", "2026-07-01", "2027-03-31").rows}
        self.assertTrue(all(c in ("", "0.00") for k, v in pl.items() if k.startswith("NET") for c in v[1:]))
        self.assertEqual(sum(n.balances().values()), -sum(p[5] for p in reports.stock_positions(n, "2026-07-01")))

    def test_masters_settings_and_rules_come_along(self):
        self.b.set_settings({"address": "1 Main Rd", "invoice_prefix": "INV/", "round_invoices": "1", "terms": "Net 30"})
        self.b.update_ledger(self.b.ledger_id("Acme"), credit_days=45, gstin="29AAAAA0000A1Z5")
        n = open_new(self, self.b.close_year(END, "Masters Next", lock=False)["slug"])
        self.assertEqual((n.setting("address"), n.setting("invoice_prefix"), n.setting("round_invoices"), n.setting("terms")),
                         ("1 Main Rd", "INV/", "1", "Net 30"))
        self.assertEqual(n.setting("name"), "Masters Next")
        acme = n.get_ledger(n.ledger_id("Acme"))
        self.assertEqual((acme["credit_days"], acme["gstin"], acme["state"]), (45, "29AAAAA0000A1Z5", "29"))
        self.assertEqual(n.conn.execute("SELECT l.name FROM bank_rules r JOIN ledgers l ON l.id=r.ledger_id WHERE keyword='RENT'").fetchone()[0], "Rent")
        self.assertEqual(n.conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0], 0)               # no transactions carried
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0], 12)          # the old year is untouched

    def test_lock_blocks_every_way_of_changing_a_closed_year(self):
        r = self.b.close_year(END, "Locked Next", lock=True)
        self.assertTrue(r["locked"])
        self.assertEqual(self.b.setting("lock_date"), END)
        cash, acme, item = self.b.ledger_id("Cash"), self.b.ledger_id("Acme"), self.b.stock_items()[0]["id"]
        vid = self.b.conn.execute("SELECT id FROM vouchers WHERE vtype='Payment' LIMIT 1").fetchone()[0]
        inv = self.b.conn.execute("SELECT voucher_id FROM invoices LIMIT 1").fetchone()[0]
        for call in (lambda: self.b.add_voucher("Receipt", "30-06-2026", [(cash, "Dr", 5), (acme, "Cr", 5)]),
                     lambda: self.b.add_invoice("Sales", "01-04-2026", acme, [(item, 1, "10")]),
                     lambda: self.b.update_voucher(vid, "02-05-2026", [(cash, "Dr", 5), (acme, "Cr", 5)]),
                     lambda: self.b.update_invoice(inv, "02-05-2026", acme, [(item, 1, "10")]),
                     lambda: self.b.delete_voucher(vid)):
            with self.assertRaises(ValueError) as cm:
                call()
            self.assertIn("locked", str(cm.exception))
        self.b.add_voucher("Receipt", "01-07-2026", [(cash, "Dr", 5), (acme, "Cr", 5)])                   # a day later is fine
        with self.assertRaises(ValueError):                                                              # moving INTO the lock is refused too
            self.b.update_voucher(self.b.conn.execute("SELECT MAX(id) FROM vouchers").fetchone()[0], "30-06-2026",
                                  [(cash, "Dr", 5), (acme, "Cr", 5)])
        self.b.set_settings({"lock_date": ""})
        self.b.add_voucher("Receipt", "30-06-2026", [(cash, "Dr", 5), (acme, "Cr", 5)])                   # unlocked again

    def test_preview_changes_nothing_and_a_second_close_chains(self):
        before = self.b.conn.execute("SELECT COUNT(*) FROM ledgers").fetchone()[0]
        plan = self.b.year_close_plan(END)
        self.assertEqual((self.b.setting("lock_date"), self.b.conn.execute("SELECT COUNT(*) FROM ledgers").fetchone()[0]), ("", before))
        self.assertEqual(plan["suggested_name"], f"{self.b.setting('name')} 2026-27")
        n1 = open_new(self, self.b.close_year(END, "Chain Y2", lock=False)["slug"])
        acme, cash = n1.ledger_id("Acme"), n1.ledger_id("Cash")
        item = [i["id"] for i in n1.stock_items() if i["name"] == "Widget"][0]
        n1.add_invoice("Sales", "10-08-2026", acme, [(item, 2, "300")], ref="Y2S1")
        n1.add_voucher("Receipt", "20-08-2026", [(cash, "Dr", 100), (acme, "Cr", 100)])
        self.assertEqual(n1.year_close_plan("2027-03-31")["suggested_name"], "Chain Y2 2027-28")
        n2 = open_new(self, n1.close_year("2027-03-31", "Chain Y3", lock=False)["slug"])
        self.assertNotIn("Difference (check opening balances)", [x[0] for x in reports.balance_sheet(n2, "2027-04-01").rows])
        self.assertEqual(n2.balances()[n2.ledger_id("Acme")], n1.balances()[acme])
        ret1 = n1.balances()[n1.ledger_id("Profit & Loss A/c (b/f)")]
        plan2 = n1.year_close_plan("2027-03-31")
        self.assertEqual(n2.balances()[n2.ledger_id("Profit & Loss A/c (b/f)")], ret1 - plan2["profit"])    # profits accumulate year on year

    def test_warnings_and_input_checks(self):
        w = " ".join(self.b.year_close_plan(END)["warnings"])
        self.assertIn("not reconciled", w)
        with self.assertRaises(ValueError):
            self.b.close_year(END, "")
        with self.assertRaises(ValueError):
            self.b.close_year("not a date", "X")
        self.b.close_year(END, "Dup Next", lock=False)
        with self.assertRaises(ValueError):
            self.b.close_year(END, "Dup Next", lock=False)                                                # the name is taken


class YearCloseHttp(WebBase):
    def test_admin_only_flow(self):
        self.admin(); self.company()
        j = self.c.j
        j("/api/ledgers", {"name": "Capital", "group": "Capital Account", "opening": "1000", "side": "Cr"})
        j("/api/ledgers", {"name": "Cash2", "group": "Bank Accounts", "opening": "1000"})
        s, p = j("/api/year/preview?end=2026-03-31")
        self.assertEqual(s, 200, p)
        self.assertEqual((p["profit"], p["stock_value"]), ("0.00", "0.00"))
        self.assertIn(str(2026), p["suggested_name"])
        name = f"Year Next {self.tag}"
        s, r = j("/api/year/close", {"end": "2026-03-31", "name": name, "lock": True})
        self.assertEqual(s, 200, r)
        self.assertIn(r["slug"], [x["slug"] for x in j("/api/companies")[1]])
        self.assertEqual(j("/api/settings")[1]["lock_date"], "2026-03-31")
        self.assertEqual(j("/api/vouchers", {"vtype": "Journal", "date": "2026-03-01", "lines": []})[0], 400)
        s, e = j("/api/vouchers", {"vtype": "Receipt", "date": "2026-03-01", "lines": [
            {"ledger_id": 1, "side": "Dr", "amount": "5"}, {"ledger_id": 2, "side": "Cr", "amount": "5"}]})
        self.assertEqual(s, 400); self.assertIn("locked", str(e))
        self.assertEqual(j("/api/year/close", {"end": "2026-03-31", "name": name})[0], 400)               # name taken
        self.assertEqual(j("/api/settings", {"lock_date": ""})[0], 200)
        self.assertEqual(j("/api/settings")[1]["lock_date"], "")
        self.assertIn("Financial year closed", str(j("/api/audit")[1]))
        self.c.j("/api/users", {"username": "acct1", "password": PW, "role": "accountant"})
        from tests.test_web import Client
        a = Client(self.base); a.j("/api/auth/login", {"username": "acct1", "password": PW})
        mine = [x["slug"] for x in a.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        a.j("/api/company/open", {"slug": mine})
        self.assertEqual(a.j("/api/year/preview?end=2026-03-31")[0], 403)
        self.assertEqual(a.j("/api/year/close", {"end": "2026-03-31", "name": "Nope"})[0], 403)


if __name__ == "__main__":
    unittest.main()
