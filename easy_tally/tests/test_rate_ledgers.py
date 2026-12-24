import os
import sqlite3
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import db, gst_returns, reports
from easytally.accounting import Books


def books(tc, **kw):
    b = Books.create(f"Rate {tc.id().split('.')[-1]}", **{"state": "27", **kw})
    tc.addCleanup(b.close)
    return b


class RateWiseLedgers(unittest.TestCase):
    def setUp(self):
        self.b = b = books(self)
        self.local = b.add_ledger("Local", "Sundry Debtors", state="27")
        self.far = b.add_ledger("Far", "Sundry Debtors", state="29")
        self.sup = b.add_ledger("Supplier", "Sundry Creditors", state="27")
        self.g18 = b.add_stock_item("Widget", gst_rate=18)
        self.g5 = b.add_stock_item("Snack", gst_rate=5)
        self.g0 = b.add_stock_item("Milk", gst_rate=0)
        self.bal = lambda name: b.balances()[b.ledger_id(name)]

    def test_a_mixed_rate_invoice_posts_each_rate_to_its_own_ledger(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.local,
                                 [(self.g18, 1, "1000"), (self.g5, 2, "500"), (self.g0, 1, "300"), (self.g18, 1, "200")])
        self.assertEqual((self.bal("Output CGST 9%"), self.bal("Output SGST 9%")), (-(9000 + 1800), -(9000 + 1800)))
        self.assertEqual((self.bal("Output CGST 2.5%"), self.bal("Output SGST 2.5%")), (-2500, -2500))
        self.assertEqual(self.bal("Output IGST 18%"), 0)
        entries = [e["name"] for e in self.b.get_voucher(vid)["entries"]]
        self.assertEqual(entries, ["Local", "Sales", "Output CGST 2.5%", "Output CGST 9%", "Output SGST 2.5%", "Output SGST 9%"])
        self.assertEqual(sum(self.b.balances().values()), 0)                          # the 0% line adds no tax line at all
        self.assertEqual(self.bal("Local"), 276600)                                   # 2,500 taxable + 216 + 50 tax

    def test_inter_state_and_purchases_use_matching_input_ledgers(self):
        self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.g18, 1, "1000"), (self.g5, 1, "1000")])
        self.assertEqual((self.bal("Output IGST 18%"), self.bal("Output IGST 5%")), (-18000, -5000))
        self.b.add_invoice("Purchase", "06-04-2026", self.sup, [(self.g18, 10, "100")])
        self.assertEqual((self.bal("Input CGST 9%"), self.bal("Input SGST 9%")), (9000, 9000))
        self.b.add_invoice("Credit Note", "07-04-2026", self.far, [(self.g5, 1, "400")])
        self.assertEqual(self.bal("Output IGST 5%"), -5000 + 2000)                     # the note reverses at its own rate
        self.b.add_invoice("Debit Note", "08-04-2026", self.sup, [(self.g18, 2, "100")])
        self.assertEqual(self.bal("Input CGST 9%"), 9000 - 1800)
        self.assertEqual(sum(self.b.balances().values()), 0)

    def test_a_rate_without_a_default_ledger_gets_one_on_first_use(self):
        old = self.b.add_stock_item("Old Slab", gst_rate=18)
        self.b.conn.execute("UPDATE stock_items SET gst_rate=12 WHERE id=?", (old,)); self.b.conn.commit()    # an old 12% item still works
        self.assertIsNone(self.b.conn.execute("SELECT id FROM ledgers WHERE name='Output CGST 6%'").fetchone())
        self.b.add_invoice("Sales", "05-04-2026", self.local, [(old, 1, "1000")])
        self.assertEqual(self.bal("Output CGST 6%"), -6000)
        grp = {l["name"]: l["group_name"] for l in self.b.ledgers()}
        self.assertEqual(grp["Output CGST 6%"], "Duties & Taxes")

    def test_editing_moves_tax_between_rate_ledgers(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.local, [(self.g18, 1, "1000")])
        self.b.update_invoice(vid, "05-04-2026", self.local, [(self.g5, 1, "1000")])
        self.assertEqual((self.bal("Output CGST 9%"), self.bal("Output CGST 2.5%")), (0, -2500))
        self.assertEqual(sum(self.b.balances().values()), 0)

    def test_returns_and_gst_summary_do_not_depend_on_the_ledgers(self):
        self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.g18, 1, "1000"), (self.g5, 1, "1000")], ref="S1")
        gs = reports.run_report(self.b, "GST Summary", "2026-04-01", "2026-04-30")
        self.assertEqual(sorted(r[1] for r in gs.rows if r[1].endswith("%")), ["18%", "5%"])
        data = gst_returns.gstr3b(self.b, 2026, 4)[0]
        self.assertEqual(data["sup_details"]["osup_det"]["iamt"], 230.0)
        tb = {r[0]: r for r in reports.run_report(self.b, "Trial Balance", "2026-04-01", "2026-04-30").rows}
        self.assertIn("Output IGST 18%", tb); self.assertIn("Output IGST 5%", tb)

    def test_discount_and_round_off_still_balance_with_rate_ledgers(self):
        self.b.add_invoice("Sales", "05-04-2026", self.local,
                           [{"item_id": self.g18, "qty": 3, "rate": "33.33", "disc_pct": 10}, (self.g5, 1, "99.99")], round_off=True)
        self.assertEqual(sum(self.b.balances().values()), 0)


class OldCompaniesKeepWorking(unittest.TestCase):
    def test_a_company_with_the_old_single_ledgers_keeps_its_history_and_gains_rate_ledgers(self):
        b = Books.create("Old Style Co", state="27")
        path = b.path
        cust = b.add_ledger("C", "Sundry Debtors", state="27")
        item = b.add_stock_item("W", gst_rate=18)
        vid = b.add_invoice("Sales", "01-04-2026", cust, [(item, 1, "1000")], ref="OLD")
        b.close()
        # turn it into a pre-Type-B file: the old generic ledgers carry the history
        c = sqlite3.connect(str(path))
        grp = c.execute("SELECT id FROM groups WHERE name='Duties & Taxes'").fetchone()[0]
        for tax in ("CGST", "SGST", "IGST"):
            for side in ("Output", "Input"):
                c.execute("INSERT INTO ledgers(name, group_id) VALUES (?,?)", (f"{side} {tax}", grp))
        gen = {r[0]: r[1] for r in c.execute("SELECT name, id FROM ledgers")}
        c.execute("UPDATE entries SET ledger_id=? WHERE ledger_id=?", (gen["Output CGST"], gen["Output CGST 9%"]))
        c.execute("UPDATE entries SET ledger_id=? WHERE ledger_id=?", (gen["Output SGST"], gen["Output SGST 9%"]))
        c.commit(); c.close()
        b2 = Books(path)
        self.addCleanup(b2.close)
        self.assertEqual(b2.balances()[b2.ledger_id("Output CGST")], -9000)                 # history untouched
        b2.add_invoice("Sales", "02-04-2026", b2.ledger_id("C"), [(b2.stock_items()[0]["id"], 1, "1000")], ref="NEW")
        self.assertEqual((b2.balances()[b2.ledger_id("Output CGST")], b2.balances()[b2.ledger_id("Output CGST 9%")]), (-9000, -9000))
        self.assertEqual(sum(b2.balances().values()), 0)
        gs = gst_returns.gstr3b(b2, 2026, 4)[0]
        self.assertEqual(gs["sup_details"]["osup_det"]["camt"], 180.0)                      # returns read the invoices, not the ledgers


if __name__ == "__main__":
    unittest.main()
