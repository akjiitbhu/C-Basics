import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_web import Client, PW, WebBase


class InvoiceOptionsOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin(); self.company()
        j = self.c.j
        self.cust = j("/api/ledgers", {"name": "Acme", "group": "Sundry Debtors", "state": "29", "credit_days": 30})[1]["id"]
        self.item = j("/api/items", {"name": "Widget", "hsn": "8501", "gst_rate": 18})[1]["id"]

    def lines(self, **extra):
        return [{"item_id": self.item, "qty": "10", "rate": "99.99", **extra}]

    def test_preview_reports_discount_round_off_and_place_of_supply(self):
        s, p = self.c.j("/api/invoices/preview", {"kind": "Sales", "party_id": self.cust, "lines": self.lines(disc_pct="10"),
                                                  "round_off": True})
        self.assertEqual(s, 200, p)
        self.assertEqual((p["taxable"], p["lines"][0]["discount"], p["lines"][0]["gross"]), ("899.91", "99.99", "999.90"))
        self.assertEqual((p["igst"], p["round_off"], p["total"]), ("161.98", "0.11", "1,062.00"))       # 899.91 + 161.98 = 1,061.89
        s, p = self.c.j("/api/invoices/preview", {"kind": "Sales", "party_id": self.cust, "lines": self.lines(), "pos": "27"})
        self.assertEqual((p["intra_state"], p["pos"], p["round_off"]), (True, "27", "0.00"))             # delivered in the home state

    def test_save_edit_and_list_with_all_options(self):
        s, r = self.c.j("/api/invoices", {"kind": "Sales", "date": "2026-04-01", "party_id": self.cust, "lines": self.lines(disc_amt="49.99"),
                                          "ship_to": "Depot 3", "vehicle_no": "MH12AB1234", "round_off": False})
        self.assertEqual(s, 200, r)
        vid = r["id"]
        v = self.c.j(f"/api/voucher?id={vid}")[1]["invoice"]
        self.assertEqual((v["credit_days"], v["due_date"], v["ship_to"], v["vehicle_no"], v["round_off"]), (30, "2026-05-01", "Depot 3", "MH12AB1234", 0))
        self.assertEqual((v["lines"][0]["disc_amt"], v["lines"][0]["disc_pct"]), (49.99, None))
        row = [x for x in self.c.j("/api/invoices")[1] if x["id"] == vid][0]
        self.assertEqual(row["due_date"], "01-05-2026")
        s, e = self.c.j("/api/invoices/update", {"id": vid, "date": "2026-04-01", "party_id": self.cust, "lines": self.lines(disc_pct="5"),
                                                  "credit_days": "10", "round_off": True})
        self.assertEqual(s, 200, e)
        v = self.c.j(f"/api/voucher?id={vid}")[1]["invoice"]
        self.assertEqual((v["due_date"], v["lines"][0]["disc_pct"], v["round_off"] != 0), ("2026-04-11", 5.0, True))
        self.assertEqual(self.c.j("/api/invoices", {"kind": "Sales", "date": "2026-04-01", "party_id": self.cust,
                                                    "lines": self.lines(disc_pct="5", disc_amt="5")})[0], 400)       # not both

    def test_invoice_html_and_pdf_endpoints_still_work(self):
        vid = self.c.j("/api/invoices", {"kind": "Sales", "date": "2026-04-01", "party_id": self.cust,
                                         "lines": self.lines(disc_pct="10"), "round_off": True})[1]["id"]
        s, body = self.c.call(f"/api/invoice.html?id={vid}")
        self.assertEqual(s, 200); self.assertIn(b"Round off", body)
        s, body = self.c.call(f"/api/invoice.pdf?id={vid}")
        self.assertEqual((s, body[:4]), (200, b"%PDF"))

    def test_ledger_edit_item_service_and_settings(self):
        j = self.c.j
        self.assertEqual(j("/api/ledgers/update", {"id": self.cust, "name": "Acme Ltd", "credit_days": 45})[0], 200)
        led = [x for x in j("/api/ledgers")[1] if x["id"] == self.cust][0]
        self.assertEqual((led["name"], led["credit_days"], led["state"]), ("Acme Ltd", 45, "29"))
        self.assertEqual(j("/api/ledgers/update", {"id": self.cust, "credit_days": 999})[0], 400)
        fr = j("/api/items", {"name": "Freight", "hsn": "996511", "gst_rate": 18, "is_service": True})[1]["id"]
        self.assertTrue([x for x in j("/api/items")[1] if x["id"] == fr][0]["is_service"])
        self.assertEqual(j("/api/items/update", {"id": fr, "is_service": False})[0], 200)
        self.assertFalse([x for x in j("/api/items")[1] if x["id"] == fr][0]["is_service"])
        self.assertEqual(j("/api/settings", {"invoice_prefix": "INV/", "round_invoices": "1"})[0], 200)
        st = j("/api/settings")[1]
        self.assertEqual((st["invoice_prefix"], st["round_invoices"]), ("INV/", "1"))
        vid = j("/api/invoices", {"kind": "Sales", "date": "2026-04-01", "party_id": self.cust, "lines": self.lines()})[1]["id"]
        self.assertEqual(j(f"/api/voucher?id={vid}")[1]["ref"], "INV/0001")
        self.assertEqual(j("/api/settings", {"invoice_prefix": "bad prefix!"})[0], 400)

    def test_overdue_report_and_audit_for_ledger_edit(self):
        self.c.j("/api/invoices", {"kind": "Sales", "date": "2026-04-01", "party_id": self.cust, "lines": self.lines(), "ref": "OLD1"})
        from urllib.parse import urlencode
        s, r = self.c.j("/api/report?" + urlencode({"name": "Overdue Receivables", "start": "2026-04-01", "end": "2026-07-01"}))
        self.assertEqual(s, 200, r)
        self.assertEqual((r["rows"][0][0], r["rows"][0][1], r["rows"][0][3]), ("Acme", "OLD1", "01-05-2026"))
        self.assertEqual(r["links"][0]["0"], ["bills", self.cust])
        self.c.j("/api/ledgers/update", {"id": self.cust, "credit_days": 10})
        self.assertIn("Ledger changed", str(self.c.j("/api/audit")[1]))


if __name__ == "__main__":
    unittest.main()
