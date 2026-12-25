import os
import sqlite3
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import budgets as bu, costcentres as cc, db, reports
from easytally.accounting import Books


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = Books.create(f"Bud {self.id().split('.')[-1]}", state="27")
        self.addCleanup(b.close)
        self.cash = b.ledger_id("Cash")
        self.rent = b.add_ledger("Rent", "Indirect Expenses")
        self.fuel = b.add_ledger("Fuel", "Indirect Expenses")
        self.fees = b.add_ledger("Consulting Fees", "Indirect Incomes")
        self.bud = bu.create(b, "FY 26-27", "2026-04-15", "2027-03-10")

    def pay(self, ledger, amount, date, allocs=None):
        return self.b.add_voucher("Payment", date, [(ledger, "Dr", amount), (self.cash, "Cr", amount)], allocs=allocs)

    def earn(self, amount, date):
        return self.b.add_voucher("Receipt", date, [(self.cash, "Dr", amount), (self.fees, "Cr", amount)])

    def rep(self, upto="2026-06-30", **kw):
        return reports.run_report(self.b, "Budget vs Actual", "2026-04-01", upto, budget_id=self.bud, **kw)


class Masters(Base):
    def test_whole_months_limits_and_names(self):
        g = bu.get(self.b, self.bud)
        self.assertEqual((g["start"], g["end"], len(g["months"])), ("2026-04-01", "2027-03-31", 12))
        for args, msg in ((("", "2026-04-01", "2027-03-31"), "name"), (("X", "2027-04-01", "2026-04-01"), "end before"),
                          (("Long", "2026-04-01", "2030-03-31"), "at most 36"), (("fy 26-27", "2026-04-01", "2027-03-31"), "already exists")):
            with self.assertRaises(ValueError) as e:
                bu.create(self.b, *args)
            self.assertIn(msg, str(e.exception))
        self.assertEqual(bu.listing(self.b)[0]["months"], 12)
        bu.delete(self.b, self.bud)
        self.assertEqual(bu.listing(self.b), [])

    def test_set_lines_rules_and_replace(self):
        bu.set_lines(self.b, self.bud, [{"ledger_id": self.rent, "amounts": {"2026-04": "1000", "2026-05": 1000, "2026-06": "0"}}])
        g = bu.get(self.b, self.bud)
        self.assertEqual(g["rows"][0]["amounts"], {"2026-04": 1000.0, "2026-05": 1000.0})
        for rows, msg in (([{"ledger_id": self.cash, "amounts": {"2026-04": 5}}], "income and expense"),
                          ([{"ledger_id": self.rent, "amounts": {"2025-04": 5}}], "outside the budget"),
                          ([{"ledger_id": self.rent, "amounts": {"2026-04": -5}}], "negative"),
                          ([{"ledger_id": self.rent, "amounts": {}}, {"ledger_id": self.rent, "amounts": {}}], "twice"),
                          ([{"ledger_id": self.rent, "cc_id": 99, "amounts": {}}], "Unknown cost centre"),
                          ([{"amounts": {}}], "Choose a ledger")):
            with self.assertRaises(ValueError) as e:
                bu.set_lines(self.b, self.bud, rows)
            self.assertIn(msg, str(e.exception))
        self.assertEqual(len(bu.get(self.b, self.bud)["rows"]), 1)           # a refused save changes nothing
        bu.set_lines(self.b, self.bud, [])
        self.assertEqual(bu.get(self.b, self.bud)["rows"], [])


class Variance(Base):
    def test_report_budget_to_date_actual_variance_and_red(self):
        m = lambda v: {f"2026-{x:02d}": v for x in (4, 5, 6)}
        bu.set_lines(self.b, self.bud, [{"ledger_id": self.rent, "amounts": {**m(1000), "2026-07": 1000}},
                                        {"ledger_id": self.fuel, "amounts": m(200)},
                                        {"ledger_id": self.fees, "amounts": m(5000)}])
        self.pay(self.rent, 1200, "2026-04-10")          # over in April
        self.pay(self.rent, 500, "2026-05-10")
        self.pay(self.fuel, 100, "2026-06-02")
        self.pay(self.rent, 9999, "2026-07-02")          # after the report date: not counted
        self.earn(6000, "2026-04-20")
        r = self.rep()
        by = {x[0].strip(): x for x in r.rows}
        self.assertEqual(by["Rent"][1:6], ["3,000.00", "1,700.00", "1,300.00", "+43.3%", "4,000.00"])     # budget 3 months, full 4 months
        self.assertEqual(by["Fuel"][1:4], ["600.00", "100.00", "500.00"])
        self.assertEqual(by["Consulting Fees"][1:4], ["15,000.00", "6,000.00", "(9,000.00)"])        # income shortfall = unfavourable
        self.assertEqual(by["Total expense"][1:4], ["3,600.00", "1,800.00", "1,800.00"])
        self.assertEqual(by["Surplus / (deficit)"][1:4], ["11,400.00", "4,200.00", "(7,200.00)"])
        red_rows = {r.rows[i][0].strip() for i, cols in enumerate(r.red) if cols}
        self.assertIn("Consulting Fees", red_rows)
        self.assertNotIn("Rent", red_rows)
        later = self.rep(upto="2026-07-31")
        self.assertEqual({x[0].strip(): x for x in later.rows}["Rent"][1:4], ["4,000.00", "11,699.00", "(7,699.00)"])
        self.assertTrue(any("Rent" == later.rows[i][0].strip() for i, c in enumerate(later.red) if c))

    def test_cost_centre_budget_uses_tagged_amounts_and_sub_centres(self):
        top = cc.add(self.b, "Projects")
        pune = cc.add(self.b, "Pune", top)
        self.pay(self.rent, 1000, "2026-04-05", [(self.rent, pune, 600)])
        self.pay(self.rent, 300, "2026-04-06", [(self.rent, top, 300)])
        bu.set_lines(self.b, self.bud, [{"ledger_id": self.rent, "cc_id": top, "amounts": {"2026-04": 2000}},
                                        {"ledger_id": self.rent, "cc_id": pune, "amounts": {"2026-04": 500}},
                                        {"ledger_id": self.rent, "amounts": {"2026-04": 3000}}])
        by = {x[0].strip(): x for x in self.rep(upto="2026-04-30").rows}
        self.assertEqual(by["Rent  [Projects]"][2], "900.00")                  # own 300 + Pune's 600
        self.assertEqual(by["Rent  [Projects > Pune]"][2], "600.00")
        self.assertEqual(by["Rent"][2], "1,300.00")                            # the whole company
        with self.assertRaises(ValueError):
            cc.delete(self.b, pune)                                            # a budget uses it

    def test_empty_and_missing(self):
        self.assertIn("No budget lines yet", self.rep().rows[0][0])
        with self.assertRaises(ValueError):
            reports.run_report(self.b, "Budget vs Actual", "2026-04-01", "2026-06-30")
        early = bu.report(self.b, self.bud, "2025-01-31")                       # before the period: shows the first month
        self.assertTrue(early.title)


class FromActuals(Base):
    def test_fill_from_last_year_with_uplift(self):
        self.pay(self.rent, 1000, "2025-04-10")
        self.pay(self.rent, 400, "2025-06-10")
        self.earn(900, "2025-05-03")
        n = bu.from_actuals(self.b, self.bud, "2025-04-01", 10)
        self.assertEqual(n, 2)
        rows = {r["ledger"]: r["amounts"] for r in bu.get(self.b, self.bud)["rows"]}
        self.assertEqual(rows["Rent"], {"2026-04": 1100.0, "2026-06": 440.0})
        self.assertEqual(rows["Consulting Fees"], {"2026-05": 990.0})
        with self.assertRaises(ValueError):
            bu.from_actuals(self.b, self.bud, "2025-04-01", "abc")
        with self.assertRaises(ValueError):
            bu.from_actuals(self.b, self.bud, "2025-04-01", -150)


class Migration(Base):
    def test_migration_from_v10(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        db.init_company(c, "Old", "27", "")
        c.execute("DROP TABLE budget_lines")
        c.execute("DROP TABLE budgets")
        c.execute("PRAGMA user_version=10")
        db.migrate(c)
        self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        c.execute("SELECT * FROM budgets")


if __name__ == "__main__":
    unittest.main()
