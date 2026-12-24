import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import reports, tds
from easytally.accounting import Books
from easytally.invoice_pdf import invoice_html

END = "2027-03-31"


def sec(b, code):
    return b.conn.execute("SELECT id FROM tax_sections WHERE code=?", (code,)).fetchone()["id"]


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = Books.create(f"Tds {self.id().split('.')[-1]}", state="27")
        self.addCleanup(b.close)
        self.sup = b.add_ledger("Supplier", "Sundry Creditors", state="27", pan="abcde1234f")
        self.nopan = b.add_ledger("No PAN Co", "Sundry Creditors", state="27")
        self.cust = b.add_ledger("Customer", "Sundry Debtors", state="27")
        self.fee = b.add_stock_item("Consulting", is_service=True)
        self.item = b.add_stock_item("Scrap metal", opening_qty=1000, opening_value="100000")

    def buy(self, amount, section, date="10-04-2026", party=None, qty=1):
        return self.b.add_invoice("Purchase", date, party or self.sup, [{"item_id": self.fee, "qty": qty, "rate": str(amount)}],
                                  tax_section=sec(self.b, section))

    def bal(self, name):
        return self.b.balances().get(self.b.ledger_id(name), 0) if isinstance(self.b.balances(), dict) else None


class Sections(Base):
    def test_standard_sections_are_seeded_and_editable(self):
        codes = {s["code"]: s for s in tds.sections(self.b)}
        self.assertIn("194C-Oth", codes); self.assertEqual(codes["194J-Prof"]["rate"], 10)
        self.assertEqual({s["kind"] for s in codes.values()}, {"TDS", "TCS"})
        sid = tds.save_section(self.b, "TDS", "194C-Oth", "Contractors", 2.5, 20, "30000", "100000", section_id=codes["194C-Oth"]["id"])
        self.assertEqual(self.b.conn.execute("SELECT rate FROM tax_sections WHERE id=?", (sid,)).fetchone()[0], 2.5)
        new = tds.save_section(self.b, "TDS", "MY1", "Mine", 5)
        for call in (lambda: tds.save_section(self.b, "TDS", "MY1", "Dup", 5), lambda: tds.save_section(self.b, "TDS", "", "x", 5),
                     lambda: tds.save_section(self.b, "XYZ", "A", "x", 5), lambda: tds.save_section(self.b, "TDS", "B", "x", 0),
                     lambda: tds.save_section(self.b, "TDS", "B", "x", 5, 2), lambda: tds.save_section(self.b, "TDS", "B", "x", 5, on_excess=True)):
            with self.assertRaises(ValueError):
                call()
        tds.delete_section(self.b, new)

    def test_pan_rules(self):
        self.assertEqual(self.b.get_ledger(self.sup)["pan"], "ABCDE1234F")
        for bad in ("ABC123", "12345ABCDE"):
            with self.assertRaises(ValueError):
                self.b.add_ledger("Bad" + bad, "Sundry Creditors", pan=bad)
        g = self.b.add_ledger("Has GSTIN", "Sundry Creditors", gstin="27AAPFU0939F1ZV", state="27")
        self.assertEqual(tds.party_pan(self.b.get_ledger(g)), "AAPFU0939F")                 # taken from the GSTIN
        self.assertEqual(tds.party_pan(self.b.get_ledger(self.nopan)), "")
        self.b.update_ledger(self.nopan, pan="BBBBB2222B", tax_section_id=sec(self.b, "194H"))
        self.assertEqual((self.b.get_ledger(self.nopan)["pan"], self.b.get_ledger(self.nopan)["tax_section_id"]), ("BBBBB2222B", sec(self.b, "194H")))
        self.b.update_ledger(self.nopan, name="No PAN Co")                                  # untouched fields survive
        self.assertEqual(self.b.get_ledger(self.nopan)["pan"], "BBBBB2222B")
        self.b.update_ledger(self.nopan, pan="", tax_section_id=None)


class Deduction(Base):
    def test_purchase_posts_net_to_supplier_and_tds_to_a_payable_ledger(self):
        v = self.buy(100000, "194J-Prof")                                                  # fee 1,00,000 + 18% GST
        inv = self.b.get_voucher(v)["invoice"]
        self.assertEqual((inv["tds"]["amount"], inv["tds"]["rate"], inv["tds"]["base"]), (1000000, 10, 10000000))     # 10% of the taxable value, not of GST
        bal = {l["name"]: l["balance"] for l in reports.trial_rows(self.b)} if hasattr(reports, "trial_rows") else None
        ent = {self.b.get_ledger(e["ledger_id"])["name"]: e["amount"] for e in self.b.conn.execute("SELECT * FROM entries WHERE voucher_id=?", (v,))}
        self.assertEqual(ent["Supplier"], -(11800000 - 1000000))                            # we owe 1,18,000 less TDS 10,000
        self.assertEqual(ent["TDS Payable - 194J-Prof"], -1000000)
        self.assertEqual(sum(ent.values()), 0)                                              # the voucher still balances
        self.assertIn("Duties & Taxes", [l["group_name"] for l in self.b.ledgers() if l["name"] == "TDS Payable - 194J-Prof"])

    def test_pending_bills_show_the_net_amount(self):
        self.buy(100000, "194J-Prof")
        bills, _ = reports.party_bills(self.b, self.sup, "2026-06-30")
        self.assertEqual(bills[0]["pending"], 10800000)

    def test_threshold_then_catch_up_on_the_whole_year(self):
        self.buy(30000, "194J-Prof", "01-04-2026")                                         # 30,000 < 50,000: nothing yet
        self.assertEqual(self.b.get_voucher(self.buy(15000, "194J-Prof", "02-04-2026"))["invoice"]["tds"]["amount"], 0)
        v = self.buy(10000, "194J-Prof", "03-04-2026")                                      # total 55,000 crosses 50,000
        t = self.b.get_voucher(v)["invoice"]["tds"]
        self.assertEqual((t["gross"], t["base"], t["amount"]), (1000000, 5500000, 550000))  # 10% of the full 55,000
        t2 = self.b.get_voucher(self.buy(20000, "194J-Prof", "04-04-2026"))["invoice"]["tds"]
        self.assertEqual((t2["base"], t2["amount"]), (2000000, 200000))                    # then only the new bill

    def test_single_bill_threshold_and_a_new_year_resets(self):
        t = self.b.get_voucher(self.buy(31000, "194C-Oth", "01-04-2026"))["invoice"]["tds"]  # one bill over 30,000
        self.assertEqual((t["base"], t["amount"]), (3100000, 62000))
        t2 = self.b.get_voucher(self.buy(10000, "194C-Oth", "05-04-2026"))["invoice"]["tds"]  # under 30,000 and year total 41,000 < 1,00,000
        self.assertEqual(t2["amount"], 0)
        t3 = self.b.get_voucher(self.buy(31000, "194C-Oth", "05-04-2027"))["invoice"]["tds"]  # next financial year: counted afresh
        self.assertEqual((t3["base"], t3["amount"]), (3100000, 62000))

    def test_tax_only_on_the_excess_over_the_annual_limit(self):
        t = self.b.get_voucher(self.buy(4000000, "194Q", "01-04-2026"))["invoice"]["tds"]   # 40 lakh: below 50 lakh
        self.assertEqual(t["amount"], 0)
        t = self.b.get_voucher(self.buy(2000000, "194Q", "01-05-2026"))["invoice"]["tds"]   # 60 lakh: only 10 lakh is taxed at 0.1%
        self.assertEqual((t["base"], t["amount"]), (100000000, 100000))

    def test_no_pan_uses_the_higher_rate_and_is_flagged(self):
        v = self.buy(100000, "194J-Prof", party=self.nopan)
        t = self.b.get_voucher(v)["invoice"]["tds"]
        self.assertEqual((t["rate"], t["amount"]), (20, 2000000))
        r = reports.run_report(self.b, "TDS / TCS Register", "2026-04-01", END)
        self.assertEqual((r.rows[0][3], r.red[0]), ("MISSING", [3]))

    def test_rounds_to_the_nearest_rupee(self):
        t = self.b.get_voucher(self.buy("33333.33", "194H"))["invoice"]["tds"]
        self.assertEqual(t["amount"] % 100, 0)
        self.assertEqual(t["amount"], 66700)

    def test_wrong_side_and_unknown_or_inactive_sections_are_refused(self):
        line = [{"item_id": self.fee, "qty": 1, "rate": "100000"}]
        with self.assertRaises(ValueError):
            self.b.add_invoice("Purchase", "10-04-2026", self.sup, line, tax_section=sec(self.b, "206C-Scrap"))
        with self.assertRaises(ValueError):
            self.b.add_invoice("Sales", "10-04-2026", self.cust, line, tax_section=sec(self.b, "194J-Prof"))
        with self.assertRaises(ValueError):
            self.b.add_invoice("Debit Note", "10-04-2026", self.sup, line, tax_section=sec(self.b, "194J-Prof"))
        with self.assertRaises(ValueError):
            self.b.add_invoice("Purchase", "10-04-2026", self.sup, line, tax_section=9999)
        tds.save_section(self.b, "TDS", "194J-Prof", "Prof", 10, 20, "0", "50000", active=False, section_id=sec(self.b, "194J-Prof"))
        with self.assertRaises(ValueError):
            self.buy(100000, "194J-Prof")
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0], 0)    # nothing half-posted

    def test_edit_recalculates_and_keeps_or_removes_the_section(self):
        v = self.buy(100000, "194J-Prof")
        self.b.update_invoice(v, "10-04-2026", self.sup, [{"item_id": self.fee, "qty": 1, "rate": "200000"}])
        self.assertEqual(self.b.get_voucher(v)["invoice"]["tds"]["amount"], 2000000)        # kept, recalculated, not double counted
        self.b.update_invoice(v, "10-04-2026", self.sup, [{"item_id": self.fee, "qty": 1, "rate": "200000"}], tax_section=None)
        self.assertIsNone(self.b.get_voucher(v)["invoice"]["tds"])
        ent = [e["amount"] for e in self.b.conn.execute("SELECT amount FROM entries WHERE voucher_id=?", (v,))]
        self.assertEqual(sum(ent), 0); self.assertEqual(len(ent), 4)                         # party, purchase, CGST, SGST: no TDS leg
        self.b.delete_voucher(v)
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM invoice_tds").fetchone()[0], 0)


class Collection(Base):
    def test_tcs_is_added_to_what_the_customer_owes(self):
        v = self.b.add_invoice("Sales", "10-04-2026", self.cust, [{"item_id": self.item, "qty": 10, "rate": "1000"}], tax_section=sec(self.b, "206C-Scrap"))
        t = self.b.get_voucher(v)["invoice"]["tds"]
        self.assertEqual((t["kind"], t["amount"]), ("TCS", 50000))                           # customer has no PAN: 5% of 10,000 = Rs 500
        self.assertEqual(t["rate"], 5)
        self.b.update_ledger(self.cust, pan="CCCCC3333C")
        v2 = self.b.add_invoice("Sales", "11-04-2026", self.cust, [{"item_id": self.item, "qty": 10, "rate": "1000"}], tax_section=sec(self.b, "206C-Scrap"))
        t2 = self.b.get_voucher(v2)["invoice"]["tds"]
        self.assertEqual((t2["rate"], t2["amount"]), (1, 10000))
        ent = {self.b.get_ledger(e["ledger_id"])["name"]: e["amount"] for e in self.b.conn.execute("SELECT * FROM entries WHERE voucher_id=?", (v2,))}
        self.assertEqual(ent["Customer"], 1180000 + 10000)                                   # invoice + TCS
        self.assertEqual(ent["TCS Payable - 206C-Scrap"], -10000)
        self.assertEqual(sum(ent.values()), 0)
        html = invoice_html(self.b, v2)
        self.assertIn("Add: TCS 206C-Scrap @ 1%", html); self.assertIn("Amount payable", html)


class DepositAndReports(Base):
    def test_register_liability_and_paying_the_government(self):
        self.buy(100000, "194J-Prof", "10-04-2026")
        self.buy(50000, "194J-Prof", "20-05-2026")
        r = reports.run_report(self.b, "TDS / TCS Register", "2026-04-01", END)
        self.assertEqual([(x[2], x[3], x[4], x[6], x[7], x[8], x[9]) for x in r.rows[:-1]],
                         [("Supplier", "ABCDE1234F", "194J-Prof", "1,00,000.00", "10", "10,000.00", "07-05-2026"),
                          ("Supplier", "ABCDE1234F", "194J-Prof", "50,000.00", "10", "5,000.00", "07-06-2026")])
        self.assertEqual(r.rows[-1][8], "15,000.00")
        lia = reports.run_report(self.b, "TDS / TCS Liability", "2026-04-01", "2026-06-30")
        self.assertEqual([(x[1], x[2], x[4]) for x in lia.rows], [("04-2026", "10,000.00", "10,000.00"), ("05-2026", "5,000.00", "5,000.00")])
        self.assertEqual([bool(rd) for rd in lia.red], [True, True])                        # both past their deposit date
        bank = self.b.add_ledger("Bank", "Bank Accounts", opening="100000")
        self.b.add_voucher("Payment", "05-05-2026", [(self.b.ledger_id("TDS Payable - 194J-Prof"), "Dr", 10100), (bank, "Cr", 10100)])
        lia = reports.run_report(self.b, "TDS / TCS Liability", "2026-04-01", "2026-06-30")
        self.assertEqual([(x[3], x[4]) for x in lia.rows], [("10,000.00", ""), ("100.00", "4,900.00")])   # oldest month is cleared first
        early = reports.run_report(self.b, "TDS / TCS Liability", "2026-04-01", "2026-04-30")
        self.assertEqual(len(early.rows), 1); self.assertEqual(early.red, [])                # not yet due on 30 Apr

    def test_march_deposit_date_is_30_april(self):
        self.assertEqual(tds.deposit_due("TDS", "2027-03-15"), "2027-04-30")
        self.assertEqual(tds.deposit_due("TCS", "2027-03-15"), "2027-04-07")
        self.assertEqual(tds.deposit_due("TDS", "2026-12-31"), "2027-01-07")

    def test_year_close_carries_sections_pan_and_party_defaults(self):
        tds.save_section(self.b, "TDS", "194J-Prof", "Prof", 7.5, 20, "0", "50000", section_id=sec(self.b, "194J-Prof"))
        self.b.update_ledger(self.sup, tax_section_id=sec(self.b, "194J-Prof"))
        self.buy(10000, "194J-Prof")
        n = Books.open(self.b.close_year("2027-03-31", "Tds Next Year", lock=False)["slug"])
        self.addCleanup(n.close)
        s = n.conn.execute("SELECT rate FROM tax_sections WHERE code='194J-Prof'").fetchone()
        self.assertEqual(s["rate"], 7.5)
        led = [l for l in n.ledgers() if l["name"] == "Supplier"][0]
        self.assertEqual((led["pan"], n.conn.execute("SELECT code FROM tax_sections WHERE id=?", (led["tax_section_id"],)).fetchone()[0]),
                         ("ABCDE1234F", "194J-Prof"))
        self.assertEqual(n.conn.execute("SELECT COUNT(*) FROM invoice_tds").fetchone()[0], 0)          # the new year starts afresh


class MigrationFromV6(unittest.TestCase):
    def test_an_older_company_gets_the_standard_sections_once(self):
        b = Books.create("Tds Old Co", state="27")
        path = b.path
        b.conn.execute("DELETE FROM tax_sections")
        b.conn.execute("PRAGMA user_version = 6")
        b.conn.commit(); b.close()
        b2 = Books(path)
        self.addCleanup(b2.close)
        self.assertEqual(len(tds.sections(b2)), len(tds.SEED))
        tds.delete_section(b2, sec(b2, "194A"))
        b2.close()
        b3 = Books(path)                                                       # a deletion survives the next open
        self.addCleanup(b3.close)
        self.assertEqual(len(tds.sections(b3)), len(tds.SEED) - 1)


if __name__ == "__main__":
    unittest.main()
