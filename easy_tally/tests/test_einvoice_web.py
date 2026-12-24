import json
import unittest

from tests.test_einvoice import BUY, CO
from tests.test_web import Client, PW, WebBase


class EInvoiceWeb(WebBase):
    def setUp(self):
        super().setUp()
        self.admin()
        self.company(gstin=CO)
        c = self.c
        c.j("/api/settings", {"address": "12 Mill Road", "city": "Mumbai", "pincode": "400053", "invoice_prefix": "INV/"})
        s, r = c.j("/api/ledgers", {"name": "Alpha", "group": "Sundry Debtors", "gstin": BUY, "state": "27",
                                        "address": "5 Market St", "city": "Pune", "pincode": "411001"})
        self.assertEqual(s, 200, r)
        self.party = r["id"]
        s, r = c.j("/api/items", {"name": "Widget", "hsn": "8501", "gst_rate": 18, "opening_qty": 50, "opening_value": "5000"})
        self.assertEqual(s, 200, r)
        self.item = r["id"]

    def sale(self, **extra):
        s, r = self.c.j("/api/invoices", {"kind": "Sales", "date": "2026-04-10", "party_id": self.party,
                                          "lines": [{"item_id": self.item, "qty": 2, "rate": "30000", "gst_rate": 18}], **extra})
        self.assertEqual(s, 200, r)
        return r["id"]

    def test_einvoice_files_status_and_portal_results_by_web(self):
        c = self.c
        ok = self.sale(vehicle_no="MH12AB1234", distance=120)
        bad = self.sale()                                   # no transport details
        s, r = c.j("/api/einvoice?start=2026-04-01&end=2026-04-30")
        self.assertEqual(s, 200)
        by = {x["id"]: x for x in r["rows"]}
        self.assertEqual((by[ok]["einv_problems"], by[ok]["ewb_problems"]), ([], []))
        self.assertTrue(by[bad]["ewb_problems"])
        self.assertEqual(c.j(f"/api/einvoice/check?id={bad}")[1]["einvoice"], [])
        s, body = c.call(f"/api/einvoice.json?ids={ok}")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)[0]["DocDtls"]["No"], "INV/0001")
        s, e = c.j(f"/api/ewaybill.json?ids={ok},{bad}")
        self.assertEqual(s, 400)
        self.assertIn("vehicle number or the transporter", e["error"])
        s, body = c.call(f"/api/ewaybill.json?ids={ok},{bad}&skip=1")
        self.assertEqual(len(json.loads(body)["billLists"]), 1)
        self.assertEqual(c.call("/api/einvoice.json")[0], 400)
        irn = "cd" * 32
        self.assertEqual(c.j("/api/einvoice/record", {"id": ok, "irn": irn, "ack_no": "11223344", "ack_date": "2026-04-11"})[0], 200)
        self.assertEqual(c.j("/api/vouchers/delete", {"ids": [ok]})[0], 400)
        self.assertEqual(c.j("/api/einvoice/clear", {"id": ok, "what": "irn"})[0], 200)
        self.assertEqual(c.j("/api/vouchers/delete", {"ids": [ok]})[0], 200)
        self.assertTrue(any("E-invoice" in a["action"] for a in c.j("/api/audit")[1]))

    def test_einvoice_roles_viewer_cannot_record(self):
        vid = self.sale()
        self.assertEqual(self.c.j("/api/users", {"username": "view", "password": PW, "role": "viewer"})[0], 200)
        v = Client(self.base)
        self.assertEqual(v.j("/api/auth/login", {"username": "view", "password": PW})[0], 200)
        self.assertEqual(v.j("/api/einvoice/record", {"id": vid, "ewb_no": "123456789012"})[0], 403)
        self.assertEqual(v.j("/api/einvoice")[0], 200)


if __name__ == "__main__":
    unittest.main()
