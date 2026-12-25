import os
import sqlite3
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import costcentres as cc, db, reports
from easytally.accounting import Books

D = "2026-04-10"


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = Books.create(f"CC {self.id().split('.')[-1]}", state="27")
        self.addCleanup(b.close)
        self.cash = b.ledger_id("Cash")
        self.rent = b.add_ledger("Rent", "Indirect Expenses")
        self.fuel = b.add_ledger("Fuel", "Indirect Expenses")
        self.fees = b.add_ledger("Consulting Fees", "Indirect Incomes")
        self.cust = b.add_ledger("Acme", "Sundry Debtors", gstin="", state="27")
        self.item = b.add_stock_item("Widget", opening_qty=100, opening_value="10000")
        self.proj = cc.add(b, "Projects")
        self.pune = cc.add(b, "Pune site", self.proj)
        self.goa = cc.add(b, "Goa site", self.proj)
        self.hq = cc.add(b, "Head office")

    def pay(self, ledger, amount, allocs=None, date=D):
        return self.b.add_voucher("Payment", date, [(ledger, "Dr", amount), (self.cash, "Cr", amount)], allocs=allocs)

    def result(self, name, start="2026-04-01", end="2026-04-30", **kw):
        return reports.run_report(self.b, name, start, end, **kw)


class Masters(Base):
    def test_tree_rename_move_and_guards(self):
        self.assertEqual([(c["name"], c["depth"]) for c in cc.centres(self.b)],
                         [("Head office", 0), ("Projects", 0), ("Goa site", 1), ("Pune site", 1)])
        self.assertEqual(sorted(cc.descendants(self.b, self.proj)), sorted([self.proj, self.pune, self.goa]))
        with self.assertRaises(ValueError):
            cc.add(self.b, "pune SITE")
        with self.assertRaises(ValueError):
            cc.update(self.b, self.proj, parent_id=self.pune)               # a loop
        cc.update(self.b, self.goa, name="Goa plant", parent_id=None)
        self.assertEqual(cc.centres(self.b)[0]["name"], "Goa plant")
        with self.assertRaises(ValueError):
            cc.delete(self.b, self.proj)                                    # has a sub-centre
        self.pay(self.rent, 100, [(self.rent, self.pune, 100)])
        with self.assertRaises(ValueError) as e:
            cc.delete(self.b, self.pune)
        self.assertIn("used in 1 voucher", str(e.exception))
        cc.delete(self.b, self.hq)

    def test_names_validated(self):
        for bad in ("", "  ", "x" * 61):
            with self.assertRaises(ValueError):
                cc.add(self.b, bad)
        with self.assertRaises(ValueError):
            cc.add(self.b, "Orphan", 999)


class Allocation(Base):
    def test_split_a_line_and_sign_follows_the_entry(self):
        v = self.pay(self.rent, 1000, [(self.rent, self.pune, 600), (self.rent, self.goa, 300)])
        self.assertEqual([(a["cc"], a["amount"]) for a in cc.allocs_of(self.b, v)], [("Pune site", 600.0), ("Goa site", 300.0)])
        r = self.b.add_voucher("Receipt", D, [(self.cash, "Dr", 500), (self.fees, "Cr", 500)], allocs=[(self.fees, self.pune, 500)])
        self.assertLess(self.b.conn.execute("SELECT amount FROM cost_allocs WHERE voucher_id=?", (r,)).fetchone()[0], 0)

    def test_rules(self):
        for allocs, msg in (([(self.cash, self.pune, 100)], "income and expense ledgers only"),
                            ([(self.rent, self.pune, 600), (self.rent, self.goa, 500)], "more than the"),
                            ([(self.fuel, self.pune, 100)], "not in this voucher"),
                            ([(self.rent, self.pune, 0)], "greater than zero"),
                            ([(self.rent, 999, 10)], "not found")):
            with self.assertRaises(ValueError) as e:
                self.pay(self.rent, 1000, allocs)
            self.assertIn(msg, str(e.exception))
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0], 0)      # nothing half-saved

    def test_edit_keeps_replaces_or_rejects_tags(self):
        v = self.pay(self.rent, 1000, [(self.rent, self.pune, 1000)])
        ent = lambda a: [(self.rent, "Dr", a), (self.cash, "Cr", a)]
        self.b.update_voucher(v, D, ent(1500))                                  # not given: kept as it still fits
        self.assertEqual(len(cc.allocs_of(self.b, v)), 1)
        with self.assertRaises(ValueError):
            self.b.update_voucher(v, D, ent(400))                               # no longer fits
        self.assertEqual(cc.allocs_of(self.b, v)[0]["amount"], 1000.0)          # rolled back
        self.b.update_voucher(v, D, ent(400), allocs=[(self.rent, self.goa, 400)])
        self.assertEqual([a["cc"] for a in cc.allocs_of(self.b, v)], ["Goa site"])
        self.b.update_voucher(v, D, ent(400), allocs=[])
        self.assertEqual(cc.allocs_of(self.b, v), [])
        self.assertEqual(self.b.get_voucher(v)["allocs"], [])

    def test_deleting_a_voucher_removes_its_tags(self):
        v = self.pay(self.rent, 100, [(self.rent, self.pune, 100)])
        self.b.delete_voucher(v)
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM cost_allocs").fetchone()[0], 0)


class Invoices(Base):
    def sale(self, **kw):
        return self.b.add_invoice("Sales", D, self.cust, [{"item_id": self.item, "qty": 2, "rate": "500", "gst_rate": 18}], **kw)

    def test_invoice_charges_its_value_before_tax_to_a_centre_and_edits_keep_it(self):
        v = self.sale(cost_centre=self.pune)
        a = cc.allocs_of(self.b, v)
        self.assertEqual((a[0]["ledger"], a[0]["cc"], a[0]["amount"]), ("Sales", "Pune site", 1000.0))
        self.b.update_invoice(v, D, self.cust, [{"item_id": self.item, "qty": 3, "rate": "500", "gst_rate": 18}])
        self.assertEqual(cc.allocs_of(self.b, v)[0]["amount"], 1500.0)          # follows the new value, same centre
        self.b.update_invoice(v, D, self.cust, [{"item_id": self.item, "qty": 1, "rate": "500", "gst_rate": 18}], cost_centre=self.goa)
        self.assertEqual(cc.allocs_of(self.b, v)[0]["cc"], "Goa site")
        self.b.update_invoice(v, D, self.cust, [{"item_id": self.item, "qty": 1, "rate": "500", "gst_rate": 18}], cost_centre="")
        self.assertEqual(cc.allocs_of(self.b, v), [])

    def test_purchase_and_credit_note_signs(self):
        p = self.b.add_invoice("Purchase", D, self.cust, [{"item_id": self.item, "qty": 1, "rate": "400", "gst_rate": 18}], cost_centre=self.pune)
        n = self.b.add_invoice("Credit Note", D, self.cust, [{"item_id": self.item, "qty": 1, "rate": "100", "gst_rate": 18}], cost_centre=self.pune)
        amt = lambda v: self.b.conn.execute("SELECT amount FROM cost_allocs WHERE voucher_id=?", (v,)).fetchone()[0]
        self.assertEqual((amt(p), amt(n)), (40000, 10000))                      # purchase = expense (Dr); credit note reduces income (Dr)


class Reports(Base):
    def test_summary_rolls_up_children_and_shows_unallocated(self):
        self.pay(self.rent, 1000, [(self.rent, self.pune, 600), (self.rent, self.goa, 300)])
        self.pay(self.fuel, 200, [(self.fuel, self.hq, 200)])
        self.b.add_voucher("Receipt", D, [(self.cash, "Dr", 2000), (self.fees, "Cr", 2000)], allocs=[(self.fees, self.pune, 1500)])
        self.pay(self.fuel, 50, date="2026-05-02")                              # another month: outside the period
        r = self.result("Cost Centre Summary")
        by = {x[0].strip(): x for x in r.rows}
        self.assertEqual((by["Projects"][1], by["Projects"][2]), ("900.00", "1,500.00"))
        self.assertEqual(by["Projects"][3], "600.00 profit")
        self.assertEqual((by["Pune site"][1], by["Pune site"][2]), ("600.00", "1,500.00"))
        self.assertEqual(by["Head office"][3], "200.00 loss")
        self.assertEqual((by["(Not allocated)"][1], by["(Not allocated)"][2]), ("100.00", "500.00"))   # 100 of rent, 500 of fees
        self.assertEqual((by["Total"][1], by["Total"][2]), ("1,200.00", "2,000.00"))                  # = all P&L postings
        self.assertTrue(any(r.red))
        self.assertIn(["cc", self.pune], [lk for row in r.links for lk in row.values()])

    def test_breakup_and_vouchers_include_sub_centres(self):
        self.pay(self.rent, 1000, [(self.rent, self.pune, 600), (self.rent, self.goa, 300)])
        self.pay(self.fuel, 80, [(self.fuel, self.pune, 80)])
        r = self.result("Cost Centre Breakup", cc_id=self.proj)
        self.assertEqual([(x[0], x[1]) for x in r.rows[:2]], [("Fuel", "80.00"), ("Rent", "900.00")])
        self.assertEqual(r.rows[2][:2], ["Total", "980.00"])
        v = self.result("Cost Centre Vouchers", cc_id=self.pune)
        self.assertEqual([(x[2], x[3], x[4]) for x in v.rows], [("Pune site", "Rent", "600.00"), ("Pune site", "Fuel", "80.00")])
        with self.assertRaises(ValueError):
            self.result("Cost Centre Breakup")

    def test_empty_books_summary_explains(self):
        b = Books.create("CC empty", state="27")
        self.addCleanup(b.close)
        r = reports.run_report(b, "Cost Centre Summary", "2026-04-01", "2026-04-30")
        self.assertIn("No cost centres yet", r.rows[0][0])


class YearAndMigration(Base):
    def test_year_close_carries_centres_not_tags(self):
        self.pay(self.rent, 100, [(self.rent, self.pune, 100)])
        new = Books.open(self.b.close_year("2027-03-31", "CC next", lock=False)["slug"])
        self.addCleanup(new.close)
        self.assertEqual([c["name"] for c in cc.centres(new)], ["Head office", "Projects", "Goa site", "Pune site"])
        self.assertEqual(new.conn.execute("SELECT COUNT(*) FROM cost_allocs").fetchone()[0], 0)
        self.assertEqual({c["name"]: c["parent_id"] for c in cc.centres(new)}["Pune site"], self.proj)

    def test_migration_from_v9(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        db.init_company(c, "Old", "27", "")
        c.execute("DROP TABLE cost_allocs")
        c.execute("DROP TABLE cost_centres")
        c.execute("PRAGMA user_version=9")
        db.migrate(c)
        self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        c.execute("SELECT * FROM cost_centres")
        c.execute("SELECT * FROM cost_allocs")


if __name__ == "__main__":
    unittest.main()
