import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_gstr2b import CO, S1, file, inv
from tests.test_web import Client, PW, WebBase


class Gstr2bOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin()
        self.company(gstin=CO)
        j = self.c.j
        self.item = j("/api/items", {"name": "Widget", "gst_rate": 18, "opening_qty": "100", "opening_value": "10000"})[1]["id"]
        self.sup = j("/api/ledgers", {"name": "Alpha", "group": "Sundry Creditors", "gstin": S1, "state": "27"})[1]["id"]
        for ref, d, rate in (("AL/1", "2026-04-05", "10000"), ("AL/2", "2026-04-06", "4000")):
            self.assertEqual(j("/api/invoices", {"kind": "Purchase", "date": d, "party_id": self.sup, "ref": ref,
                                                 "lines": [{"item_id": self.item, "qty": "1", "rate": rate}]})[0], 200)

    def test_import_review_link_and_report(self):
        j = self.c.j
        data = file(b2b=[{"ctin": S1, "trdnm": "Alpha", "inv": [inv("AL/1", "05-04-2026", 10000, 900, 900), inv("AL/7", "07-04-2026", 4000, 360, 360)]}])
        s, r = j("/api/gstr2b/import?filename=apr.json", None, raw=data)
        self.assertEqual(s, 200, r)
        self.assertEqual((r["period"], r["total"], r["counts"]), ("2026-04", 2, {"Matched": 1, "Probable": 1}))
        self.assertEqual(j("/api/gstr2b/import?filename=apr.json", None, raw=data)[0], 400)                # already imported
        self.assertEqual(j("/api/gstr2b/import?filename=apr.json&replace=1", None, raw=data)[0], 200)
        self.assertEqual(j("/api/gstr2b/import", None, raw=b"junk")[0], 400)
        self.assertEqual(j("/api/gstr2b")[1][0]["period_text"], "04-2026")
        rows = j("/api/gstr2b/rows?period=2026-04")[1]
        self.assertEqual([x["status"] for x in rows], ["Probable", "Matched"])
        probable = rows[0]
        self.assertEqual((probable["number"], probable["book"]["ref"], probable["date"]), ("AL/7", "AL/2", "07-04-2026"))
        self.assertEqual(j("/api/gstr2b/link", {"doc_id": probable["doc_id"], "voucher_id": probable["book"]["id"]})[0], 200)
        self.assertEqual(j("/api/gstr2b/rows?period=2026-04")[1][0]["status"], "Matched (manual)")
        self.assertEqual(j("/api/gstr2b/unlink", {"doc_id": probable["doc_id"]})[0], 200)
        self.assertEqual(j("/api/gstr2b/rows?period=2026-04")[1][0]["status"], "Probable")
        self.assertEqual(j("/api/gstr2b/candidates?doc_id=%d" % probable["doc_id"])[0], 200)
        rep = j("/api/report?name=GSTR-2B%20Reconciliation&start=2026-04-01&end=2026-04-30")[1]
        self.assertEqual([r[0] for r in rep["rows"]], ["Probable", "Matched"])
        self.assertIn("GSTR-2B ITC Summary", [x["name"] for x in j("/api/meta")[1]["report_catalog"]])
        self.assertIn("GSTR-2B imported", str(j("/api/audit")[1]))
        self.assertEqual(j("/api/gstr2b/rematch", {"id": j("/api/gstr2b")[1][0]["id"]})[0], 200)
        self.assertEqual(j("/api/gstr2b/delete", {"id": j("/api/gstr2b")[1][0]["id"]})[0], 200)
        self.assertEqual(j("/api/gstr2b")[1], [])

    def test_viewer_reads_but_does_not_change(self):
        self.c.j("/api/gstr2b/import?filename=a.json", None, raw=file(b2b=[{"ctin": S1, "inv": [inv("AL/1", "05-04-2026", 10000, 900, 900)]}]))
        self.c.j("/api/users", {"username": "g2bview", "password": PW, "role": "viewer"})
        v = Client(self.base); v.j("/api/auth/login", {"username": "g2bview", "password": PW})
        mine = [x["slug"] for x in v.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        v.j("/api/company/open", {"slug": mine})
        self.assertEqual((v.j("/api/gstr2b")[0], v.j("/api/gstr2b/rows?period=2026-04")[0]), (200, 200))
        for path, body, raw in (("/api/gstr2b/import", None, b"x"), ("/api/gstr2b/link", {"doc_id": 1, "voucher_id": 1}, None),
                                ("/api/gstr2b/unlink", {"doc_id": 1}, None), ("/api/gstr2b/rematch", {"id": 1}, None),
                                ("/api/gstr2b/delete", {"id": 1}, None)):
            self.assertEqual(v.j(path, body, raw=raw)[0], 403, path)


if __name__ == "__main__":
    unittest.main()
