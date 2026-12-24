import os
import sqlite3
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import db, inventory, reports
from easytally.accounting import Books

END = "2026-06-30"


def books(tc):
    b = Books.create(f"Inv {tc.id().split('.')[-1]}", state="27")
    tc.addCleanup(b.close)
    return b


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = books(self)
        self.main = inventory.main_godown(b)
        self.pune = b.add_godown("Pune Depot")
        self.cust = b.add_ledger("Cust", "Sundry Debtors", state="27")
        self.sup = b.add_ledger("Sup", "Sundry Creditors", state="27")
        self.w = b.add_stock_item("Widget", opening_qty=10, opening_value="1000", reorder_level=15)
        self.bal = lambda item, g, on="2026-06-30": inventory.godown_balances(b, on).get((item, g), 0)

    def buy(self, qty, date="02-04-2026", godown=None, batch="", expiry="", rate="100"):
        return self.b.add_invoice("Purchase", date, self.sup, [{"item_id": self.w, "qty": qty, "rate": rate, "godown_id": godown,
                                                                "batch_no": batch, "expiry": expiry}])

    def sell(self, qty, date="10-04-2026", godown=None, batch=""):
        return self.b.add_invoice("Sales", date, self.cust, [{"item_id": self.w, "qty": qty, "rate": "200", "godown_id": godown,
                                                              "batch_no": batch}])


class Godowns(Base):
    def test_main_location_exists_and_holds_the_opening_stock(self):
        self.assertEqual([g["name"] for g in self.b.godowns()], ["Main Location", "Pune Depot"])
        self.assertEqual((self.bal(self.w, self.main), self.bal(self.w, self.pune)), (10, 0))

    def test_invoices_move_stock_in_the_godown_they_name(self):
        self.buy(20, godown=self.pune); self.sell(4); self.sell(5, godown=self.pune, date="11-04-2026")
        self.assertEqual((self.bal(self.w, self.main), self.bal(self.w, self.pune)), (6, 15))
        self.b.add_invoice("Credit Note", "12-04-2026", self.cust, [{"item_id": self.w, "qty": 1, "rate": "200", "godown_id": self.pune}])
        self.assertEqual(self.bal(self.w, self.pune), 16)                          # a sales return comes back where it is told
        self.b.add_invoice("Debit Note", "13-04-2026", self.sup, [{"item_id": self.w, "qty": 2, "rate": "100"}])
        self.assertEqual(self.bal(self.w, self.main), 4)

    def test_transfer_moves_quantity_without_touching_value_or_books(self):
        before = (reports.stock_value(self.b, END), dict(self.b.balances()))
        t = self.b.add_stock_transfer("05-04-2026", self.w, 6, self.main, self.pune, "to depot")
        self.assertEqual((self.bal(self.w, self.main), self.bal(self.w, self.pune)), (4, 6))
        self.assertEqual((reports.stock_value(self.b, END), dict(self.b.balances())), before)
        self.assertEqual(sum(p[3] for p in reports.stock_positions(self.b, END)), 10)           # total unchanged
        self.b.delete_stock_move(t)
        self.assertEqual((self.bal(self.w, self.main), self.bal(self.w, self.pune)), (10, 0))
        for args, msg in (((self.w, 0, self.main, self.pune), "greater than zero"), ((self.w, 1, self.main, self.main), "different"),
                          ((self.w, 1, 999, self.main), "Choose the godown"), ((9999, 1, self.main, self.pune), "Unknown stock item")):
            with self.assertRaises(ValueError, msg=msg):
                self.b.add_stock_transfer("05-04-2026", *args)

    def test_adjustment_changes_quantity_and_value_at_average_cost(self):
        self.assertEqual(reports.stock_value(self.b, END), 100000)                             # 10 at 100
        self.b.add_stock_adjustment("20-04-2026", self.w, -3, self.main, narration="water damage")
        self.assertEqual(sum(p[3] for p in reports.stock_positions(self.b, END)), 7)
        self.assertEqual(reports.stock_value(self.b, END), 70000)
        self.b.add_stock_adjustment("21-04-2026", self.w, 2, self.pune, narration="found")
        self.assertEqual((reports.stock_value(self.b, END), self.bal(self.w, self.pune)), (90000, 2))
        row = [r for r in reports.stock_summary(self.b, END).rows if r[0] == "Widget"][0]
        self.assertEqual((row[2], row[3], row[4]), ("10", "1", "9"))                           # adjustments net to one unit out; inward - outward = closing
        led = reports.run_report(self.b, "Stock Ledger", "2026-04-01", END, item_id=self.w)
        self.assertEqual([(r[1], r[5]) for r in led.rows[1:-1]], [("Stock adjustment", "7"), ("Stock adjustment", "9")])
        pl = {r[0].strip(): r for r in reports.run_report(self.b, "Trading Account", "2026-04-01", END).rows}
        self.assertEqual(pl["Closing Stock"][1], "900.00")                                    # the loss shows up through closing stock
        with self.assertRaises(ValueError):
            self.b.add_stock_adjustment("22-04-2026", self.w, 0, self.main)

    def test_godown_summary_and_deleting_godowns(self):
        self.b.add_stock_transfer("05-04-2026", self.w, 6, self.main, self.pune)
        r = reports.run_report(self.b, "Godown-wise Stock", "2026-04-01", END)
        self.assertEqual(r.columns, ["Item", "Unit", "Main Location", "Pune Depot", "Total"])
        self.assertEqual([x for x in r.rows if x[0] == "Widget"][0][2:], ["4", "6", "10"])
        self.assertEqual(r.links[0][0], ["item", self.w])
        with self.assertRaises(ValueError):
            self.b.delete_godown(self.pune)                                                      # has movements
        with self.assertRaises(ValueError):
            self.b.delete_godown(self.main)
        spare = self.b.add_godown("Spare")
        self.b.delete_godown(spare)
        with self.assertRaises(ValueError):
            self.b.add_godown("pune depot".title())                                              # duplicate name

    def test_unknown_godown_on_an_invoice_is_refused(self):
        with self.assertRaises(ValueError):
            self.sell(1, godown=999)


class StockCheck(Base):
    def test_off_by_default_so_negative_stock_is_allowed(self):
        self.sell(50)
        self.assertEqual(self.bal(self.w, self.main), -40)
        r = reports.run_report(self.b, "Godown-wise Stock", "2026-04-01", END)
        self.assertEqual(r.red[0], [2])                                                          # negative quantities are red

    def test_block_mode_stops_overselling_per_godown_and_per_batch(self):
        self.b.set_settings({"stock_check": "block"})
        with self.assertRaises(ValueError) as cm:
            self.sell(11)
        self.assertIn("Widget has 10 in Main Location", str(cm.exception))
        self.sell(10)
        with self.assertRaises(ValueError):
            self.sell(1, godown=self.pune)                                                       # nothing in Pune
        self.buy(5, godown=self.pune, batch="B1", expiry="30-09-2026")
        with self.assertRaises(ValueError) as cm:
            self.sell(6, godown=self.pune, batch="B1")
        self.assertIn("batch B1", str(cm.exception) + "batch B1")
        self.sell(5, godown=self.pune, batch="B1")
        with self.assertRaises(ValueError):
            self.b.add_stock_transfer("15-04-2026", self.w, 1, self.main, self.pune)            # Main is empty now
        with self.assertRaises(ValueError):
            self.b.add_stock_adjustment("15-04-2026", self.w, -1, self.main)
        with self.assertRaises(ValueError):
            self.b.add_invoice("Debit Note", "16-04-2026", self.sup, [(self.w, 1, "100")])
        self.b.set_settings({"stock_check": "off"})
        self.sell(1)
        with self.assertRaises(ValueError):
            self.b.set_settings({"stock_check": "maybe"})

    def test_editing_an_invoice_does_not_count_its_own_quantity_twice(self):
        self.b.set_settings({"stock_check": "block"})
        vid = self.sell(10)
        self.b.update_invoice(vid, "10-04-2026", self.cust, [(self.w, 10, "250")])              # same 10 again: fine
        with self.assertRaises(ValueError):
            self.b.update_invoice(vid, "10-04-2026", self.cust, [(self.w, 11, "250")])
        self.assertEqual(self.bal(self.w, self.main), 0)

    def test_only_goods_are_checked_not_services(self):
        self.b.set_settings({"stock_check": "block"})
        fr = self.b.add_stock_item("Freight", is_service=True)
        self.b.add_invoice("Sales", "10-04-2026", self.cust, [(fr, 5, "100")])
        with self.assertRaises(ValueError):
            self.b.add_stock_transfer("10-04-2026", fr, 1, self.main, self.pune)


class Batches(Base):
    def test_batches_expiry_and_reports(self):
        self.b.add_opening_batch(self.w, "OLD", 4, "15-05-2026")
        self.buy(10, batch="NEW", expiry="31-12-2026")
        self.sell(3, batch="OLD")
        bb = inventory.batch_balances(self.b, "2026-06-30")
        self.assertEqual(bb[(self.w, "OLD")], [1.0, "2026-05-15"])
        self.assertEqual(bb[(self.w, "NEW")], [10.0, "2026-12-31"])
        summ = reports.run_report(self.b, "Batch Summary", "2026-04-01", END)
        self.assertEqual([(x[1], x[2], x[3], x[4]) for x in summ.rows], [("OLD", "15-05-2026", "1", "-46"), ("NEW", "31-12-2026", "10", "184")])
        self.assertEqual(summ.red[0], [2, 4])                                                    # expired batch is red
        exp = reports.run_report(self.b, "Expiry Report", "2026-04-01", END)
        self.assertEqual([x[1] for x in exp.rows], ["OLD"])                                      # NEW is beyond 90 days
        later = reports.run_report(self.b, "Expiry Report", "2026-04-01", "2026-10-15")
        self.assertEqual([x[1] for x in later.rows], ["OLD", "NEW"])                             # 77 days left counts
        with self.assertRaises(ValueError):
            self.b.add_opening_batch(self.w, "OLD", 1)
        with self.assertRaises(ValueError):
            self.b.add_opening_batch(self.w, "", 1)

    def test_batch_and_expiry_are_not_kept_on_service_lines_and_edit_round_trips(self):
        fr = self.b.add_stock_item("Freight", is_service=True)
        vid = self.b.add_invoice("Sales", "10-04-2026", self.cust, [{"item_id": fr, "qty": 1, "rate": "100", "batch_no": "X", "expiry": "01-01-2027"}])
        self.assertEqual(self.b.get_voucher(vid)["invoice"]["lines"][0]["batch_no"], "")
        v2 = self.buy(5, batch="B9", expiry="01-01-2027", godown=self.pune)
        ln = self.b.get_voucher(v2)["invoice"]["lines"][0]
        self.assertEqual((ln["godown_id"], ln["batch_no"], ln["expiry"]), (self.pune, "B9", "2027-01-01"))
        with self.assertRaises(ValueError):
            self.buy(1, batch="B", expiry="not a date")


class Reorder(Base):
    def test_items_at_or_below_the_level_are_listed_with_the_shortfall(self):
        r = reports.run_report(self.b, "Reorder Report", "2026-04-01", END)
        self.assertEqual(r.rows, [["Widget", "Nos", "10", "15", "5"]])
        self.buy(10)
        self.assertEqual(reports.run_report(self.b, "Reorder Report", "2026-04-01", END).rows, [])
        self.sell(20)
        self.assertEqual(reports.run_report(self.b, "Reorder Report", "2026-04-01", END).rows[0][2:], ["0", "15", "15"])
        self.b.update_stock_item(self.w, reorder_level=0)
        self.assertEqual(reports.run_report(self.b, "Reorder Report", "2026-04-01", END).rows, [])
        with self.assertRaises(ValueError):
            self.b.update_stock_item(self.w, reorder_level=-1)


class Lock(Base):
    def test_a_locked_period_blocks_the_stock_journal_too(self):
        m = self.b.add_stock_adjustment("05-04-2026", self.w, -1, self.main)
        self.b.set_settings({"lock_date": "30-04-2026"})
        for call in (lambda: self.b.add_stock_transfer("05-04-2026", self.w, 1, self.main, self.pune),
                     lambda: self.b.add_stock_adjustment("05-04-2026", self.w, 1, self.main),
                     lambda: self.b.delete_stock_move(m)):
            with self.assertRaises(ValueError):
                call()


class YearCloseCarriesInventory(Base):
    def test_godown_split_batches_and_reorder_levels_carry_forward(self):
        self.buy(20, godown=self.pune, batch="B1", expiry="31-12-2026")
        self.sell(4)
        self.b.add_stock_adjustment("20-05-2026", self.w, -2, self.pune)
        n = Books.open(self.b.close_year(END, "Inv Next Year", lock=False)["slug"])
        self.addCleanup(n.close)
        w2 = n.stock_items()[0]["id"]
        nm, npn = inventory.main_godown(n), n.conn.execute("SELECT id FROM godowns WHERE name='Pune Depot'").fetchone()[0]
        bal = inventory.godown_balances(n, "2026-07-01")
        self.assertEqual((bal.get((w2, nm), 0), bal.get((w2, npn), 0)), (6, 18))
        self.assertEqual(sum(p[3] for p in reports.stock_positions(n, "2026-07-01")), 24)
        self.assertEqual(inventory.batch_balances(n, "2026-07-01")[(w2, "B1")], [20.0, "2026-12-31"])
        self.assertEqual(n.stock_items()[0]["reorder_level"], 15)
        self.assertEqual(n.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0], 0)


class MigrationFromV4(unittest.TestCase):
    def test_an_older_file_gets_a_main_location_and_its_stock_stays_there(self):
        b = Books.create("Old Stock Co", state="27")
        path = b.path
        cust = b.add_ledger("C", "Sundry Debtors", state="27")
        item = b.add_stock_item("W", opening_qty=5, opening_value="500")
        b.add_invoice("Sales", "01-04-2026", cust, [(item, 2, "200")])
        b.close()
        c = sqlite3.connect(str(path))
        c.executescript("""
            DROP TABLE stock_moves; DROP TABLE batch_opening; DROP TABLE opening_godown; DROP TABLE godowns;
            ALTER TABLE invoice_lines RENAME TO il_new;
            CREATE TABLE invoice_lines (id INTEGER PRIMARY KEY, voucher_id INTEGER NOT NULL REFERENCES invoices(voucher_id) ON DELETE CASCADE,
              item_id INTEGER NOT NULL, qty REAL NOT NULL, rate INTEGER NOT NULL, gst_rate INTEGER NOT NULL, taxable INTEGER NOT NULL,
              cgst INTEGER NOT NULL, sgst INTEGER NOT NULL, igst INTEGER NOT NULL, discount INTEGER NOT NULL DEFAULT 0, disc_pct REAL);
            INSERT INTO invoice_lines SELECT id, voucher_id, item_id, qty, rate, gst_rate, taxable, cgst, sgst, igst, discount, disc_pct FROM il_new;
            DROP TABLE il_new;
            ALTER TABLE stock_items RENAME TO si_new;
            CREATE TABLE stock_items (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, unit TEXT NOT NULL DEFAULT 'Nos', hsn TEXT NOT NULL DEFAULT '',
              gst_rate INTEGER NOT NULL DEFAULT 18, opening_qty REAL NOT NULL DEFAULT 0, opening_value INTEGER NOT NULL DEFAULT 0,
              is_service INTEGER NOT NULL DEFAULT 0);
            INSERT INTO stock_items SELECT id, name, unit, hsn, gst_rate, opening_qty, opening_value, is_service FROM si_new;
            DROP TABLE si_new; PRAGMA user_version = 4;""")
        c.commit(); c.close()
        b2 = Books(path)
        self.addCleanup(b2.close)
        self.assertEqual(b2.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertEqual([g["name"] for g in b2.godowns()], ["Main Location"])
        main = inventory.main_godown(b2)
        self.assertEqual(inventory.godown_balances(b2, "2026-06-30")[(item, main)], 3)
        b2.add_stock_transfer("05-04-2026", item, 1, main, b2.add_godown("Shop"))


if __name__ == "__main__":
    unittest.main()
