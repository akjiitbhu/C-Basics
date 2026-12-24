import os
import sqlite3
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import db, reports
from easytally.accounting import Books


def books(testcase):
    b = Books.create(f"Recon {testcase.id().split('.')[-1]}", state="27")
    testcase.addCleanup(b.close)
    return b


class Recon(unittest.TestCase):
    def setUp(self):
        self.b = b = books(self)
        self.bank = b.add_ledger("HDFC", "Bank Accounts", opening="10000")
        self.cust = b.add_ledger("Customer", "Sundry Debtors")
        self.sup = b.add_ledger("Supplier", "Sundry Creditors")
        self.rent = b.add_ledger("Rent", "Indirect Expenses")
        mk = lambda vt, d, ents: b.add_voucher(vt, d, ents)
        self.r1 = mk("Receipt", "02-04-2026", [(self.bank, "Dr", 5000), (self.cust, "Cr", 5000)])      # deposit
        self.p1 = mk("Payment", "05-04-2026", [(self.rent, "Dr", 2000), (self.bank, "Cr", 2000)])      # cheque
        self.p2 = mk("Payment", "20-04-2026", [(self.sup, "Dr", 1500), (self.bank, "Cr", 1500)])       # cheque
        self.r2 = mk("Receipt", "28-04-2026", [(self.bank, "Dr", 700), (self.cust, "Cr", 700)])        # deposit
        self.eid = lambda vid: b.conn.execute("SELECT id FROM entries WHERE voucher_id=? AND ledger_id=?", (vid, self.bank)).fetchone()[0]

    def test_nothing_cleared_means_everything_is_pending(self):
        s = self.b.recon_summary(self.bank, "30-04-2026")
        self.assertEqual((s["books"], s["deposits_in_transit"], s["payments_pending"], s["bank"]), (1220000, 570000, 350000, 1000000))
        self.assertEqual(len(s["pending"]), 4)                                                           # opening balance is taken as agreed

    def test_clearing_entries_moves_the_bank_balance(self):
        self.b.set_bank_date([self.eid(self.r1), self.eid(self.p1)], "06-04-2026")
        s = self.b.recon_summary(self.bank, "30-04-2026")
        self.assertEqual((s["deposits_in_transit"], s["payments_pending"]), (70000, 150000))             # only 700 deposit and 1,500 cheque left
        self.assertEqual(s["bank"], 1220000 - 70000 + 150000)
        self.assertEqual(s["bank"], 10000_00 + 5000_00 - 2000_00)                                        # = opening + what the bank actually did

    def test_a_clearing_date_after_the_as_on_date_still_counts_as_pending(self):
        self.b.set_bank_date([self.eid(self.p2)], "03-05-2026")                                           # presented in May
        april = self.b.recon_summary(self.bank, "30-04-2026")
        self.assertEqual(april["payments_pending"], 350000)
        may = self.b.recon_summary(self.bank, "31-05-2026")
        self.assertEqual(may["payments_pending"], 200000)
        self.assertEqual(self.b.recon_summary(self.bank, "19-04-2026")["books"], 1000000 + 500000 - 200000)   # later vouchers are ignored

    def test_clearing_can_be_undone_and_only_bank_entries_qualify(self):
        e = self.eid(self.r1)
        self.b.set_bank_date([e], "03-04-2026"); self.b.set_bank_date([e], "")
        self.assertIsNone(self.b.conn.execute("SELECT bank_date FROM entries WHERE id=?", (e,)).fetchone()[0])
        other = self.b.conn.execute("SELECT id FROM entries WHERE ledger_id=?", (self.rent,)).fetchone()[0]
        for bad in ([other], [99999]):
            with self.assertRaises(ValueError):
                self.b.set_bank_date(bad, "03-04-2026")
        with self.assertRaises(ValueError):
            self.b.set_bank_date([e], "31-02-2026")
        with self.assertRaises(ValueError):
            self.b.recon_summary(self.cust, "30-04-2026")                                                # not a bank ledger

    def test_report_lists_pending_items_and_agrees_with_the_summary(self):
        self.b.set_bank_date([self.eid(self.r1), self.eid(self.p1)], "06-04-2026")
        r = reports.run_report(self.b, "Bank Reconciliation", "2026-04-01", "2026-04-30", ledger_id=self.bank)
        by = {x[0]: x for x in r.rows}
        self.assertEqual(by["Balance as per books"][2], "12,200.00 Dr")
        self.assertEqual(by["BALANCE AS PER BANK"][2], "13,000.00 Dr")                                    # 12,200 + 1,500 - 700
        pend = [x for x in r.rows if x[1]]
        self.assertEqual([(x[1], x[2]) for x in pend], [("20-04-2026", "1,500.00"), ("28-04-2026", "700.00")])
        i = r.rows.index(pend[0])
        self.assertEqual(r.links[i][0], ["voucher", self.p2])
        with self.assertRaises(ValueError):
            reports.run_report(self.b, "Bank Reconciliation", "2026-04-01", "2026-04-30")

    def test_editing_a_voucher_keeps_its_clearing_date_when_the_amount_stays(self):
        self.b.set_bank_date([self.eid(self.p1)], "06-04-2026")
        self.b.update_voucher(self.p1, "05-04-2026", [(self.rent, "Dr", 2000), (self.bank, "Cr", 2000)], narration="edited")
        self.assertEqual(self.b.conn.execute("SELECT bank_date FROM entries WHERE voucher_id=? AND ledger_id=?", (self.p1, self.bank)).fetchone()[0], "2026-04-06")
        self.b.update_voucher(self.p1, "05-04-2026", [(self.rent, "Dr", 2100), (self.bank, "Cr", 2100)])   # a different amount is a different cheque
        self.assertIsNone(self.b.conn.execute("SELECT bank_date FROM entries WHERE voucher_id=? AND ledger_id=?", (self.p1, self.bank)).fetchone()[0])


class StatementLink(unittest.TestCase):
    def setUp(self):
        self.b = b = books(self)
        self.bank = b.add_ledger("HDFC", "Bank Accounts")
        self.cust = b.add_ledger("Customer", "Sundry Debtors")
        self.rent = b.add_ledger("Rent", "Indirect Expenses")
        imp = b.conn.execute("INSERT INTO bank_imports(bank_ledger_id, filename, imported_at) VALUES (?,?,?)",
                             (self.bank, "s.pdf", "2026-05-01")).lastrowid if self._has_cols() else None
        self.imp = imp

    def _has_cols(self):
        return True

    def txn(self, date, debit=0, credit=0, verified=1, fp=None):
        return self.b.conn.execute(
            "INSERT INTO bank_txns(import_id, bank_ledger_id, date, narration, debit, credit, fingerprint, verified) VALUES (?,?,?,?,?,?,?,?)",
            (self.imp, self.bank, date, "x", debit, credit, fp or f"{date}-{debit}-{credit}-{verified}", verified)).lastrowid

    def test_posting_a_statement_row_clears_it_automatically(self):
        t = self.txn("2026-04-03", credit=250000)
        self.b.conn.execute("UPDATE bank_txns SET counter_ledger_id=? WHERE id=?", (self.cust, t)); self.b.conn.commit()
        self.b.post_bank_transactions([t])
        self.assertEqual(self.b.recon_summary(self.bank, "30-04-2026")["pending"], [])
        self.assertEqual(self.b.recon_summary(self.bank, "30-04-2026")["bank"], 250000)

    def test_auto_match_pairs_same_amount_within_the_window_and_blocks_double_posting(self):
        v_dep = self.b.add_voucher("Receipt", "01-04-2026", [(self.bank, "Dr", 5000), (self.cust, "Cr", 5000)])
        v_chq = self.b.add_voucher("Payment", "02-04-2026", [(self.rent, "Dr", 1200), (self.bank, "Cr", 1200)])
        v_far = self.b.add_voucher("Payment", "03-04-2026", [(self.rent, "Dr", 300), (self.bank, "Cr", 300)])
        t_dep, t_chq = self.txn("2026-04-04", credit=500000), self.txn("2026-04-09", debit=120000)
        t_far = self.txn("2026-05-20", debit=30000)                                                           # too late to be the same cheque
        t_wrong = self.txn("2026-04-04", debit=500000)                                                        # right amount, wrong direction
        t_unverified = self.txn("2026-04-04", debit=777, verified=0)
        self.assertEqual(self.b.auto_match(self.bank), 2)
        s = self.b.recon_summary(self.bank, "30-04-2026")
        self.assertEqual([i["voucher_id"] for i in s["pending"]], [v_far])
        self.assertEqual(self.b.conn.execute("SELECT voucher_id FROM bank_txns WHERE id=?", (t_dep,)).fetchone()[0], v_dep)
        self.assertEqual(self.b.conn.execute("SELECT counter_ledger_id FROM bank_txns WHERE id=?", (t_chq,)).fetchone()[0], self.rent)
        pending = [t["id"] for t in self.b.bank_txns(self.bank, pending_only=True)]
        self.assertEqual(sorted(pending), sorted([t_far, t_wrong, t_unverified]))                           # matched rows no longer await posting
        self.assertEqual(self.b.auto_match(self.bank), 0)                                                    # idempotent

    def test_each_statement_row_is_used_once(self):
        a = self.b.add_voucher("Payment", "01-04-2026", [(self.rent, "Dr", 100), (self.bank, "Cr", 100)])
        c = self.b.add_voucher("Payment", "02-04-2026", [(self.rent, "Dr", 100), (self.bank, "Cr", 100)])
        self.txn("2026-04-02", debit=10000)
        self.assertEqual(self.b.auto_match(self.bank), 1)
        cleared = self.b.conn.execute("SELECT v.id FROM entries e JOIN vouchers v ON v.id=e.voucher_id WHERE e.ledger_id=? AND e.bank_date IS NOT NULL", (self.bank,)).fetchall()
        self.assertEqual([r[0] for r in cleared], [a])                                                      # earliest entry, closest-first tie keeps order


class Migration(unittest.TestCase):
    def test_a_version_3_company_gains_the_column_and_stays_unreconciled(self):
        b = Books.create("Pre Recon Co", state="27")
        path = b.path
        bank = b.add_ledger("HDFC", "Bank Accounts", opening="1000")
        cust = b.add_ledger("C", "Sundry Debtors")
        b.add_voucher("Receipt", "01-04-2026", [(bank, "Dr", 500), (cust, "Cr", 500)])
        b.close()
        c = sqlite3.connect(str(path))
        # rebuild `entries` as it was in schema v3 (no DROP COLUMN: older and newer SQLite builds parse it differently)
        c.executescript("""
            CREATE TABLE entries_v3 (id INTEGER PRIMARY KEY, voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
                                     ledger_id INTEGER NOT NULL REFERENCES ledgers(id), amount INTEGER NOT NULL);
            INSERT INTO entries_v3 SELECT id, voucher_id, ledger_id, amount FROM entries;
            DROP TABLE entries; ALTER TABLE entries_v3 RENAME TO entries;
            PRAGMA user_version = 3;""")
        c.commit(); c.close()
        b2 = Books(path)
        self.addCleanup(b2.close)
        self.assertEqual(b2.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        s = b2.recon_summary(bank, "30-04-2026")
        self.assertEqual((s["books"], s["bank"], len(s["pending"])), (150000, 100000, 1))


if __name__ == "__main__":
    unittest.main()
