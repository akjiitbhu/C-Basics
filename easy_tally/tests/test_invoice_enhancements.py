import io
import os
import sqlite3
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import db, gst_returns, reports
from easytally.accounting import Books


def books(testcase, **kw):
    b = Books.create(f"Inv {testcase.id().split('.')[-1]}", **{"state": "27", **kw})
    testcase.addCleanup(b.close)
    return b


class Base(unittest.TestCase):
    def setUp(self):
        self.b = books(self)
        self.item = self.b.add_stock_item("Widget", hsn="8501", gst_rate=18)
        self.local = self.b.add_ledger("Local", "Sundry Debtors", state="27")
        self.far = self.b.add_ledger("Far", "Sundry Debtors", state="29")

    def line_rows(self, vid):
        return self.b.conn.execute("SELECT * FROM invoice_lines WHERE voucher_id=? ORDER BY id", (vid,)).fetchall()

    def inv_row(self, vid):
        return self.b.conn.execute("SELECT * FROM invoices WHERE voucher_id=?", (vid,)).fetchone()


class Discounts(Base):
    def test_percentage_discount_reduces_the_taxable_value_and_the_gst(self):
        inv = self.b.preview_invoice("Sales", self.local, [{"item_id": self.item, "qty": 10, "rate": "100", "disc_pct": 10}])
        l = inv["lines"][0]
        self.assertEqual((l["gross"], l["discount"], l["taxable"]), (100000, 10000, 90000))          # 1000 - 10%
        self.assertEqual((l["cgst"], l["sgst"]), (8100, 8100))                                       # 9% of 900 each
        self.assertEqual(inv["total"], 106200)

    def test_amount_discount_and_both_forms_rejected(self):
        inv = self.b.preview_invoice("Sales", self.far, [{"item_id": self.item, "qty": 2, "rate": "500", "disc_amt": "150"}])
        self.assertEqual((inv["lines"][0]["taxable"], inv["igst"]), (85000, 15300))
        for bad in ({"disc_pct": 5, "disc_amt": "10"}, {"disc_pct": 101}, {"disc_pct": -1}, {"disc_amt": "5000"}, {"disc_pct": "abc"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.b.preview_invoice("Sales", self.far, [{"item_id": self.item, "qty": 1, "rate": "100", **bad}])

    def test_discount_is_saved_and_returns_use_the_net_value(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.local,
                                 [{"item_id": self.item, "qty": 10, "rate": "100", "disc_pct": 10},
                                  {"item_id": self.item, "qty": 1, "rate": "200", "disc_amt": "50"}], ref="D1")
        rows = self.line_rows(vid)
        self.assertEqual([(r["discount"], r["disc_pct"], r["taxable"]) for r in rows], [(10000, 10.0, 90000), (5000, None, 15000)])
        self.assertEqual(sum(self.b.balances().values()), 0)
        self.assertEqual(self.b.balances()[self.b.ledger_id("Sales")], -105000)
        v = self.b.get_voucher(vid)["invoice"]["lines"]
        self.assertEqual((v[0]["disc_pct"], v[0]["disc_amt"], v[1]["disc_pct"], v[1]["disc_amt"]), (10.0, None, None, 50.0))
        data, _ = gst_returns.gstr1(self.b, 2026, 4)
        self.assertEqual(data["b2cs"][0]["txval"], 1050.0)                                           # net of discount, not 1,200
        # tuples (the old form) still work and mean "no discount"
        self.assertEqual(self.b.preview_invoice("Sales", self.local, [(self.item, 1, "100")])["taxable"], 10000)

    def test_editing_keeps_the_discount(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.local, [{"item_id": self.item, "qty": 1, "rate": "1000", "disc_pct": 5}])
        self.b.update_invoice(vid, "05-04-2026", self.local, [{"item_id": self.item, "qty": 2, "rate": "1000", "disc_pct": 5}])
        self.assertEqual(self.line_rows(vid)[0]["taxable"], 190000)


class RoundOff(Base):
    def entries(self, vid):
        return {r["name"]: r["amount"] for r in self.b.voucher_entries(vid)}

    def test_sale_rounds_to_the_nearest_rupee_and_stays_balanced(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.item, 1, "99.99")], round_off=True)   # 99.99 + 18.00 = 117.99
        inv = self.inv_row(vid)
        self.assertEqual((inv["total"], inv["round_off"]), (11800, 1))                                      # +0.01
        e = self.entries(vid)
        self.assertEqual((e["Far"], e["Round Off"]), (11800, -1))                                           # party Dr 118.00, Round Off Cr 0.01
        self.assertEqual(sum(self.b.balances().values()), 0)

    def test_negative_round_off_sits_on_the_party_side(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.item, 1, "99.90")], round_off=True)   # 117.88 -> 118
        self.assertEqual(self.inv_row(vid)["round_off"], 12)
        vid2 = self.b.add_invoice("Sales", "06-04-2026", self.far, [(self.item, 1, "99.50")], round_off=True)  # 117.41 -> 117
        inv = self.inv_row(vid2)
        self.assertEqual((inv["total"], inv["round_off"]), (11700, -41))
        e = self.entries(vid2)
        self.assertEqual((e["Far"], e["Round Off"]), (11700, 41))                                            # Dr 117.00 and Dr 0.41 round off
        self.assertEqual(sum(self.b.balances().values()), 0)

    def test_every_document_kind_stays_balanced(self):
        sup = self.b.add_ledger("Sup", "Sundry Creditors", state="29")
        for kind, party in (("Sales", self.far), ("Credit Note", self.far), ("Purchase", sup), ("Debit Note", sup)):
            for price in ("99.99", "99.50", "100"):
                self.b.add_invoice(kind, "05-04-2026", party, [(self.item, 1, price)], round_off=True)
        self.assertEqual(sum(self.b.balances().values()), 0)
        self.assertTrue(all(r["total"] % 100 == 0 for r in self.b.conn.execute("SELECT total FROM invoices")))

    def test_company_setting_turns_it_on_and_an_invoice_can_override(self):
        self.b.set_settings({"round_invoices": "1"})
        vid = self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.item, 1, "99.99")])
        self.assertEqual(self.inv_row(vid)["total"], 11800)
        vid = self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.item, 1, "99.99")], round_off=False)
        self.assertEqual(self.inv_row(vid)["total"], 11799)
        with self.assertRaises(ValueError):
            self.b.set_settings({"round_invoices": "yes"})


class DueDatesAndTerms(Base):
    def test_due_date_follows_the_invoice_or_the_party_credit_days(self):
        slow = self.b.add_ledger("Slow Payer", "Sundry Debtors", state="27", credit_days=45)
        vid = self.b.add_invoice("Sales", "01-04-2026", slow, [(self.item, 1, "100")])
        self.assertEqual((self.inv_row(vid)["credit_days"], self.inv_row(vid)["due_date"]), (45, "2026-05-16"))
        vid = self.b.add_invoice("Sales", "01-04-2026", slow, [(self.item, 1, "100")], credit_days=10)       # this invoice only
        self.assertEqual(self.inv_row(vid)["due_date"], "2026-04-11")
        vid = self.b.add_invoice("Sales", "01-04-2026", slow, [(self.item, 1, "100")], credit_days=0)
        self.assertEqual(self.inv_row(vid)["due_date"], "")
        for bad in (-1, 400, "x"):
            with self.assertRaises(ValueError):
                self.b.add_invoice("Sales", "01-04-2026", slow, [(self.item, 1, "100")], credit_days=bad)

    def test_ledger_can_be_edited(self):
        self.b.update_ledger(self.local, name="Local Traders", credit_days=30, gstin="27AAAAA0000A1Z5")
        led = self.b.get_ledger(self.local)
        self.assertEqual((led["name"], led["credit_days"], led["gstin"], led["state"]), ("Local Traders", 30, "27AAAAA0000A1Z5", "27"))
        with self.assertRaises(ValueError):
            self.b.update_ledger(self.local, name="Far")                                                      # duplicate
        with self.assertRaises(ValueError):
            self.b.update_ledger(self.local, state="29")                                                      # GSTIN says 27
        with self.assertRaises(ValueError):
            self.b.update_ledger(9999, name="x")

    def test_overdue_reports_list_bills_past_their_due_date(self):
        slow = self.b.add_ledger("Slow Payer", "Sundry Debtors", state="27", credit_days=30)
        self.b.add_invoice("Sales", "01-04-2026", slow, [(self.item, 1, "1000")], ref="OLD")                  # due 1 May
        self.b.add_invoice("Sales", "20-05-2026", slow, [(self.item, 1, "500")], ref="NEW")                   # due 19 Jun
        r = reports.run_report(self.b, "Overdue Receivables", "2026-04-01", "2026-06-10")
        rows = [x for x in r.rows if x[1] in ("OLD", "NEW")]
        self.assertEqual([(x[1], x[3], x[5]) for x in rows], [("OLD", "01-05-2026", "40")])                  # NEW is not due yet
        self.assertEqual(r.rows[-1][4], "1,180.00")
        self.assertEqual(r.links[r.rows.index(rows[0])][0], ["bills", slow])
        later = reports.run_report(self.b, "Overdue Receivables", "2026-04-01", "2026-07-30")
        self.assertEqual([x[1] for x in later.rows if x[1] in ("OLD", "NEW")], ["OLD", "NEW"])               # most overdue first
        # a part payment settles the oldest bill first (FIFO), shrinking what is overdue
        cash = self.b.ledger_id("Cash")
        self.b.add_voucher("Receipt", "05-06-2026", [(cash, "Dr", 1180), (slow, "Cr", 1180)])
        r = reports.run_report(self.b, "Overdue Receivables", "2026-04-01", "2026-06-10")
        self.assertEqual(r.rows[-1][4], "0.00")
        self.assertEqual(reports.run_report(self.b, "Overdue Payables", "2026-04-01", "2026-06-10").rows[-1][4], "0.00")


class PlaceOfSupply(Base):
    def test_override_changes_the_tax_split_and_is_reported_in_gstr1(self):
        a = self.b.preview_invoice("Sales", self.local, [(self.item, 1, "1000")])
        b = self.b.preview_invoice("Sales", self.local, [(self.item, 1, "1000")], pos="29")
        self.assertEqual((a["cgst"], a["igst"], a["pos"]), (9000, 0, "27"))
        self.assertEqual((b["cgst"], b["igst"], b["pos"]), (0, 18000, "29"))                                 # delivered to Karnataka
        reg = self.b.add_ledger("Reg", "Sundry Debtors", gstin="27AAAAA0000A1Z5")
        self.b.add_invoice("Sales", "05-04-2026", reg, [(self.item, 1, "1000")], ref="P1", pos="29")
        data, _ = gst_returns.gstr1(self.b, 2026, 4)
        inv = data["b2b"][0]["inv"][0]
        self.assertEqual((inv["pos"], inv["itms"][0]["itm_det"]["iamt"], inv["itms"][0]["itm_det"]["camt"]), ("29", 180.0, 0))
        with self.assertRaises(ValueError):
            self.b.preview_invoice("Sales", self.local, [(self.item, 1, "10")], pos="99")


class ShippingAndNumbering(Base):
    def test_transport_details_are_stored_and_editable(self):
        vid = self.b.add_invoice("Sales", "05-04-2026", self.local, [(self.item, 1, "100")], ship_to="Godown 4, Pune",
                                 vehicle_no="MH12AB1234", transporter="Speedy Cargo", lr_no="LR-9")
        v = self.b.get_voucher(vid)["invoice"]
        self.assertEqual((v["ship_to"], v["vehicle_no"], v["transporter"], v["lr_no"]),
                         ("Godown 4, Pune", "MH12AB1234", "Speedy Cargo", "LR-9"))
        self.b.update_invoice(vid, "05-04-2026", self.local, [(self.item, 1, "100")], vehicle_no="MH14CD5678")
        self.assertEqual(self.b.get_voucher(vid)["invoice"]["vehicle_no"], "MH14CD5678")
        self.assertEqual(self.b.get_voucher(vid)["invoice"]["ship_to"], "")                                  # an edit replaces the options

    def test_sales_get_the_next_invoice_number_from_the_prefix(self):
        self.b.set_settings({"invoice_prefix": "INV/"})
        a = self.b.add_invoice("Sales", "05-04-2026", self.local, [(self.item, 1, "100")])
        b = self.b.add_invoice("Sales", "06-04-2026", self.local, [(self.item, 1, "100")])
        c = self.b.add_invoice("Sales", "07-04-2026", self.local, [(self.item, 1, "100")], ref="MANUAL-1")   # an explicit number wins
        d = self.b.add_invoice("Credit Note", "08-04-2026", self.local, [(self.item, 1, "100")])
        refs = [self.b.get_voucher(x)["ref"] for x in (a, b, c, d)]
        self.assertEqual(refs, ["INV/0001", "INV/0002", "MANUAL-1", ""])
        for bad in ("TOO-LONG-PREFIX-1", "a b", "x$"):
            with self.assertRaises(ValueError):
                self.b.set_settings({"invoice_prefix": bad})


class ServiceItems(Base):
    def test_services_are_taxed_but_never_enter_stock(self):
        freight = self.b.add_stock_item("Freight", unit="Job", hsn="996511", gst_rate=18, is_service=True, opening_qty=5, opening_value="500")
        self.assertEqual((self.b.stock_items()[0]["is_service"], self.b.stock_items()[0]["opening_qty"]), (1, 0))   # opening stock ignored
        self.b.add_invoice("Sales", "05-04-2026", self.far, [(self.item, 1, "1000"), (freight, 1, "200")])
        self.assertEqual(self.b.balances()[self.b.ledger_id("Output IGST 18%")], -(18000 + 3600))               # freight is taxed
        names = [r[0] for r in reports.stock_summary(self.b, "2026-04-30").rows]
        self.assertIn("Widget", names)
        self.assertNotIn("Freight", names)
        self.assertEqual(reports.stock_value(self.b, "2026-04-30"), 0)
        hsn = [r[0] for r in reports.run_report(self.b, "HSN Summary (Sales)", "2026-04-01", "2026-04-30").rows]
        self.assertIn("996511", hsn)                                                                       # and appears in the HSN summary
        self.b.update_stock_item(freight, is_service=False)
        self.assertEqual(self.b.stock_items()[0]["is_service"], 0)


class OldFilesGetTheNewColumns(unittest.TestCase):
    def test_a_version_2_company_opens_and_gains_round_off_ledger(self):
        b = Books.create("Pre Phase2 Co", state="27")
        path = b.path
        item = b.add_stock_item("W", gst_rate=18)
        cust = b.add_ledger("C", "Sundry Debtors", state="27")
        vid = b.add_invoice("Sales", "01-04-2026", cust, [(item, 1, "100")], ref="OLD1")
        b.close()
        c = sqlite3.connect(str(path))
        c.execute("DELETE FROM ledgers WHERE name='Round Off'")
        for table, cols in (("invoices", ("round_off", "due_date", "credit_days", "pos", "ship_to", "vehicle_no", "transporter", "lr_no")),
                            ("invoice_lines", ("discount", "disc_pct")), ("ledgers", ("credit_days",)), ("stock_items", ("is_service",))):
            for col in cols:
                c.execute(f"ALTER TABLE {table} DROP COLUMN {col}")                                          # make it look like v2
        c.execute("PRAGMA user_version = 2")
        c.commit(); c.close()
        b2 = Books(path)
        self.addCleanup(b2.close)
        self.assertEqual(b2.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertIsNotNone(b2.ledger_id("Round Off"))
        row = b2.conn.execute("SELECT * FROM invoices WHERE voucher_id=?", (vid,)).fetchone()
        self.assertEqual((row["round_off"], row["due_date"], row["total"]), (0, "", 11800))
        new = b2.add_invoice("Sales", "02-04-2026", cust, [{"item_id": item, "qty": 1, "rate": "100", "disc_pct": 10}], round_off=True)
        self.assertEqual(sum(b2.balances().values()), 0)


class PrintedDocuments(Base):
    def test_html_and_pdf_show_discount_round_off_due_date_and_shipping(self):
        from easytally import invoice_pdf
        self.b.set_settings({"name": "Test Co", "address": "1 Main Rd"})
        slow = self.b.add_ledger("Slow", "Sundry Debtors", state="29", credit_days=15)
        vid = self.b.add_invoice("Sales", "01-04-2026", slow,
                                 [{"item_id": self.item, "qty": 3, "rate": "33.33", "disc_pct": 10}], ref="X1",
                                 round_off=True, pos="24", vehicle_no="MH12AB1234", ship_to="Warehouse 7")
        html = invoice_pdf.invoice_html(self.b, vid)
        for want in ("Discount", "(10%)", "Round off", "Due date: 16-04-2026 (15 days)", "Vehicle no.: MH12AB1234",
                     "Ship to: Warehouse 7", "Place of supply: Gujarat (24)"):
            self.assertIn(want, html)
        self.assertEqual(html.count("<th class=\"r\">Discount</th>"), 1)
        pdf = invoice_pdf.invoice_pdf(self.b, vid)
        self.assertTrue(pdf.startswith(b"%PDF"))
        plain = self.b.add_invoice("Sales", "02-04-2026", self.local, [(self.item, 1, "100")], ref="X2")
        clean = invoice_pdf.invoice_html(self.b, plain)
        for absent in ("Discount", "Round off", "Due date", "Vehicle no.", "Ship to"):
            self.assertNotIn(absent, clean)                                         # nothing extra when nothing was used
        self.assertTrue(invoice_pdf.invoice_pdf(self.b, plain).startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
