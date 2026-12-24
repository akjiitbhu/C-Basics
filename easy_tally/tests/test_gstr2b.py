import json
import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import gstr2b, reports
from easytally.accounting import Books

CO = "27AAPFU0939F1ZV"
S1, S2, S3 = "27AABCS1429B1ZB", "29AABCT1332L1ZA", "24AAACC4175D1Z1"


def inv(num, dt, taxable, cgst=0.0, sgst=0.0, igst=0.0, **kw):
    d = {"inum": num, "typ": "R", "dt": dt, "val": round(taxable + cgst + sgst + igst, 2), "pos": "27", "rev": "N", "itcavl": "Y",
         "txval": taxable, "cgst": cgst, "sgst": sgst, "igst": igst, "cess": 0}
    d.update(kw)
    return d


def file(period="042026", b2b=None, cdnr=None, gstin=CO, extra=None):
    doc = {"b2b": b2b or [], "cdnr": cdnr or []}
    doc.update(extra or {})
    return json.dumps({"data": {"gstin": gstin, "rtnprd": period, "docdata": doc}}).encode()


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = Books.create(f"G2b {self.id().split('.')[-1]}", state="27", gstin=CO)
        self.addCleanup(b.close)
        self.s1 = b.add_ledger("Alpha Traders", "Sundry Creditors", gstin=S1, state="27")
        self.s2 = b.add_ledger("Beta Supplies", "Sundry Creditors", gstin=S2, state="29")
        self.nog = b.add_ledger("Unregistered Co", "Sundry Creditors")
        self.item = b.add_stock_item("Widget", opening_qty=500, opening_value="50000")

    def buy(self, party, ref, date, taxable, rate=18):
        return self.b.add_invoice("Purchase", date, party, [{"item_id": self.item, "qty": 1, "rate": str(taxable), "gst_rate": rate}], ref=ref)

    def imp(self, **kw):
        return gstr2b.import_file(self.b, file(**kw), "gstr2b.json")

    def statuses(self, period="2026-04"):
        return {(t["number"] or t["book"]["ref"]): t["status"] for t in gstr2b.rows(self.b, period)}


class Parsing(unittest.TestCase):
    def test_reads_invoice_level_and_item_level_figures_and_credit_notes(self):
        data = json.dumps({"data": {"gstin": CO, "rtnprd": "052026", "docdata": {
            "b2b": [{"ctin": S1, "trdnm": "Alpha", "inv": [
                inv("A/1", "05-05-2026", 1000, 90, 90),
                {"inum": "A/2", "dt": "06-05-2026", "val": 2360, "itcavl": "N", "rsn": "POS", "items": [
                    {"num": 1, "rt": 18, "txval": 1000, "igst": 180, "cgst": 0, "sgst": 0, "cess": 0},
                    {"num": 2, "rt": 18, "txval": 1000, "igst": 180, "cgst": 0, "sgst": 0, "cess": 0}]}]}],
            "cdnr": [{"ctin": S1, "nt": [{"ntnum": "CN1", "typ": "C", "dt": "09-05-2026", "val": 118, "txval": 100, "igst": 18}]}],
            "isd": [{"x": 1}]}}}).encode()
        p = gstr2b.parse(data)
        self.assertEqual((p["period"], p["gstin"], p["skipped"]), ("2026-05", CO, {"isd": 1}))
        a1, a2, cn = p["docs"]
        self.assertEqual((a1["taxable"], a1["cgst"], a1["itc"]), (100000, 9000, "Y"))
        self.assertEqual((a2["taxable"], a2["igst"], a2["itc"], a2["reason"]), (200000, 36000, "N", "POS"))   # items are summed
        self.assertEqual((cn["kind"], cn["date"], cn["igst"]), ("Credit Note", "2026-05-09", 1800))

    def test_bad_files_get_plain_messages(self):
        for bad, msg in ((b"not json at all", "not a JSON"), (b'{"hello": 1}', "GSTR-2B"),
                         (file(period="132026"), "return period"), (b'{"data": {"docdata": {}}}', "return period"),
                         (json.dumps({"data": {"rtnprd": "042026", "docdata": {"b2b": [{"ctin": S1, "inv": [{"dt": "01-04-2026"}]}]}}}).encode(), "no number"),
                         (file(b2b=[{"ctin": S1, "inv": [inv("X", "2026/04/01x", 1)]}]), "date")):
            with self.assertRaises(ValueError) as cm:
                gstr2b.parse(bad)
            self.assertIn(msg, str(cm.exception), bad[:40])


class Matching(Base):
    def test_every_status(self):
        self.buy(self.s1, "AL/001", "05-04-2026", 10000)                       # will match exactly
        self.buy(self.s1, "AL/002", "06-04-2026", 20000)                       # 2B says 19,000: mismatch
        self.buy(self.s2, "BS-77", "07-04-2026", 5000, 18)                     # supplier reported as BS-0077-A: probable (amounts agree)
        self.buy(self.s1, "AL/009", "08-04-2026", 3000)                        # not in 2B at all
        self.buy(self.nog, "UN/1", "09-04-2026", 1000)                         # unregistered supplier: never expected in 2B
        self.imp(b2b=[
            {"ctin": S1, "trdnm": "Alpha", "inv": [inv("al001", "05-04-2026", 10000, 900, 900), inv("AL/002", "06-04-2026", 19000, 1710, 1710),
                                                  inv("AL/050", "10-04-2026", 4000, 360, 360)]},
            {"ctin": S2, "trdnm": "Beta", "inv": [inv("BS-0077-A", "07-04-2026", 5000, 0, 0, 900)]}])
        st = self.statuses()
        self.assertEqual(st, {"al001": "Matched", "AL/002": "Mismatch", "BS-0077-A": "Probable", "AL/050": "Missing in books", "AL/009": "In books only"})
        rows = {t["number"] or t["book"]["ref"]: t for t in gstr2b.rows(self.b, "2026-04")}
        self.assertIn("taxable value differs by 1,000.00 (books higher)", rows["AL/002"]["note"])
        self.assertIn("books have 'BS-77'", rows["BS-0077-A"]["note"])
        self.assertNotIn("UN/1", st)
        order = [t["status"] for t in gstr2b.rows(self.b, "2026-04")]
        self.assertEqual(order, ["Mismatch", "Probable", "Missing in books", "In books only", "Matched"])   # problems first

    def test_number_normalisation_and_tolerance(self):
        self.assertEqual(gstr2b.norm_no(" inv-/00012 "), gstr2b.norm_no("INV12"))
        self.buy(self.s1, "INV 0012", "05-04-2026", 10000)
        self.imp(b2b=[{"ctin": S1, "inv": [inv("INV-12", "05-04-2026", 10000.5, 900.4, 900.4)]}])            # off by paise only
        self.assertEqual(self.statuses(), {"INV-12": "Matched"})

    def test_igst_and_credit_notes_pair_with_debit_notes(self):
        self.buy(self.s2, "BS/1", "05-04-2026", 8000)
        self.b.add_invoice("Debit Note", "20-04-2026", self.s2, [{"item_id": self.item, "qty": 1, "rate": "1000", "gst_rate": 18}], ref="DN/1")
        self.imp(b2b=[{"ctin": S2, "inv": [inv("BS/1", "05-04-2026", 8000, 0, 0, 1440)]}],
                 cdnr=[{"ctin": S2, "nt": [{"ntnum": "DN/1", "typ": "C", "dt": "20-04-2026", "val": 1180, "txval": 1000, "igst": 180}]}])
        self.assertEqual(self.statuses(), {"BS/1": "Matched", "DN/1": "Matched"})

    def test_each_books_invoice_matches_one_2b_document_only(self):
        self.buy(self.s1, "AL/1", "05-04-2026", 10000)
        self.imp(b2b=[{"ctin": S1, "inv": [inv("AL/1", "05-04-2026", 10000, 900, 900), inv("AL-1", "05-04-2026", 10000, 900, 900)]}])
        self.assertEqual(sorted(self.statuses().values()), ["Matched", "Missing in books"])

    def test_late_invoice_from_an_earlier_month_still_matches_and_is_not_reused(self):
        self.buy(self.s1, "AL/M", "28-03-2026", 10000)                           # booked in March, supplier reported it in the April 2B
        self.imp(b2b=[{"ctin": S1, "inv": [inv("AL/M", "28-03-2026", 10000, 900, 900)]}])
        self.assertEqual(self.statuses(), {"AL/M": "Matched"})
        gstr2b.import_file(self.b, file(period="052026", b2b=[{"ctin": S1, "inv": [inv("AL/M", "28-03-2026", 10000, 900, 900)]}]), "may.json")
        self.assertEqual(self.statuses("2026-05"), {"AL/M": "Missing in books"})      # already used by April's match

    def test_missing_gstin_hint(self):
        self.imp(b2b=[{"ctin": S3, "trdnm": "Gamma", "inv": [inv("G1", "05-04-2026", 100, 9, 9)]}])
        self.assertIn("No ledger has this supplier's GSTIN", gstr2b.rows(self.b, "2026-04")[0]["note"])
        self.b.add_ledger("Gamma Ltd", "Sundry Creditors", gstin=S3, state="24")
        gstr2b.rematch(self.b, gstr2b.imports(self.b)[0]["id"])
        self.assertEqual(gstr2b.rows(self.b, "2026-04")[0]["note"], "")


class ManualAndImport(Base):
    def test_link_accept_unlink_and_deleted_invoice(self):
        v = self.buy(self.s1, "AL/X", "05-04-2026", 10000)
        self.imp(b2b=[{"ctin": S1, "inv": [inv("DIFFERENT", "05-04-2026", 9000, 810, 810)]}])
        doc = gstr2b.rows(self.b, "2026-04")[0]
        self.assertEqual(doc["status"], "Missing in books")                                # amounts differ, number differs
        cands = gstr2b.candidates(self.b, doc["doc_id"])
        self.assertEqual([c["id"] for c in cands], [v])
        gstr2b.link(self.b, doc["doc_id"], v)
        t = [x for x in gstr2b.rows(self.b, "2026-04")][0]
        self.assertEqual(t["status"], "Matched (manual)"); self.assertIn("taxable value differs", t["note"])
        gstr2b.rematch(self.b, gstr2b.imports(self.b)[0]["id"])                           # automatic matching leaves it alone
        self.assertEqual(gstr2b.rows(self.b, "2026-04")[0]["status"], "Matched (manual)")
        with self.assertRaises(ValueError):
            gstr2b.link(self.b, doc["doc_id"], 9999)
        gstr2b.unlink(self.b, doc["doc_id"])
        self.assertEqual({t["status"] for t in gstr2b.rows(self.b, "2026-04")}, {"Missing in books", "In books only"})
        gstr2b.link(self.b, doc["doc_id"], v)
        self.b.delete_voucher(v)                                                          # deleting the invoice frees the 2B document
        self.assertEqual([t["status"] for t in gstr2b.rows(self.b, "2026-04")], ["Missing in books"])

    def test_import_rules(self):
        self.imp(b2b=[{"ctin": S1, "inv": [inv("A", "05-04-2026", 100, 9, 9)]}])
        with self.assertRaises(ValueError) as cm:
            self.imp(b2b=[])
        self.assertIn("already imported", str(cm.exception))
        gstr2b.import_file(self.b, file(b2b=[{"ctin": S1, "inv": [inv("B", "05-04-2026", 100, 9, 9)]}]), "again.json", replace=True)
        self.assertEqual([i["total"] for i in gstr2b.imports(self.b)], [1])
        with self.assertRaises(ValueError) as cm:
            gstr2b.import_file(self.b, file(period="052026", gstin="27AAAAA0000A1Z5"), "x.json")
        self.assertIn("GSTIN", str(cm.exception))
        gstr2b.delete_import(self.b, gstr2b.imports(self.b)[0]["id"])
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM gstr2b_docs").fetchone()[0], 0)

    def test_reports(self):
        self.buy(self.s1, "AL/1", "05-04-2026", 10000)
        self.buy(self.s1, "AL/2", "06-04-2026", 4000)                                     # books only
        self.imp(b2b=[{"ctin": S1, "inv": [inv("AL/1", "05-04-2026", 10000, 900, 900), inv("AL/3", "07-04-2026", 2000, 180, 180),
                                           inv("AL/4", "08-04-2026", 1000, 90, 90, itcavl="N", rsn="Section 17(5)")]}])
        rec = reports.run_report(self.b, "GSTR-2B Reconciliation", "2026-04-01", "2026-04-30")
        self.assertEqual(len(rec.columns), 12)
        self.assertEqual([r[0] for r in rec.rows], ["Missing in books", "Missing in books", "In books only", "Matched"])
        self.assertEqual(sorted(i for i, r in enumerate(rec.red) if r), [0, 1, 2])
        self.assertTrue(any("Section 17(5)" in r[11] and r[7] == "No" for r in rec.rows))
        s = reports.run_report(self.b, "GSTR-2B ITC Summary", "2026-04-01", "2026-04-30")
        v = {r[0]: r[4] for r in s.rows}
        self.assertEqual(v["ITC available per GSTR-2B"], "2,160.00")                      # 1,800 + 360
        self.assertEqual(v["ITC not available per GSTR-2B (blocked / reversed)"], "180.00")
        self.assertEqual(v["ITC booked in your purchases this month"], "2,520.00")        # 1,800 + 720
        self.assertEqual(v["Of 2B ITC: matched with your books"], "1,800.00")
        self.assertEqual(v["Of 2B ITC: not in your books (claim after booking)"], "360.00")
        self.assertEqual(v["Of your books: not in GSTR-2B (at risk)"], "720.00")
        empty = reports.run_report(self.b, "GSTR-2B Reconciliation", "2026-07-01", "2026-07-31")
        self.assertEqual((empty.rows, "not imported" in empty.title), ([], True))           # no import: a title, not a crash


class Migration(unittest.TestCase):
    def test_older_file_gains_the_tables(self):
        b = Books.create("G2b Old Co", state="27")
        path = b.path
        b.conn.executescript("DROP TABLE gstr2b_docs; DROP TABLE gstr2b_imports; PRAGMA user_version = 7;")
        b.conn.commit(); b.close()
        b2 = Books(path)
        self.addCleanup(b2.close)
        self.assertEqual(gstr2b.imports(b2), [])


if __name__ == "__main__":
    unittest.main()
