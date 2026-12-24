import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_web import Client, PW, WebBase


class OrdersOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin(); self.company()
        j = self.c.j
        self.item = j("/api/items", {"name": "Widget", "gst_rate": 18, "opening_qty": "100", "opening_value": "10000"})[1]["id"]
        self.cust = j("/api/ledgers", {"name": "Cust", "group": "Sundry Debtors"})[1]["id"]
        self.sup = j("/api/ledgers", {"name": "Sup", "group": "Sundry Creditors"})[1]["id"]

    def new_order(self, **kw):
        body = {"kind": "Sales Order", "date": "2026-04-01", "party_id": self.cust, "due_date": "2026-04-30", "ref": "CUST/9",
                "lines": [{"item_id": self.item, "qty": "10", "rate": "200", "disc_pct": "5"}]}
        body.update(kw)
        s, r = self.c.j("/api/orders", body)
        self.assertEqual(s, 200, r)
        return r["id"]

    def test_full_cycle_order_note_invoice(self):
        j = self.c.j
        oid = self.new_order()
        s, o = j(f"/api/orders/get?id={oid}")
        self.assertEqual((o["number"], o["status"], o["value"], o["lines"][0]["pending_invoice"]), ("SO-0001", "Open", "1,900.00", "10"))
        s, n = j("/api/orders/note", {"order_id": oid, "date": "2026-04-05", "lines": [{"item_id": self.item, "qty": "4"}], "narration": "lorry 1"})
        self.assertEqual(s, 200, n)
        self.assertEqual(j("/api/orders/note", {"order_id": oid, "date": "2026-04-05", "lines": [{"item_id": self.item, "qty": "7"}]})[0], 400)
        s, d = j(f"/api/orders/draft?id={oid}")
        self.assertEqual((d["kind"], d["party_id"], d["lines"]), ("Sales", self.cust, [{"item_id": self.item, "qty": "10", "rate": "200.00", "disc_pct": "5"}]))
        s, inv = j("/api/invoices", {"kind": "Sales", "date": "2026-04-10", "party_id": self.cust, "order_id": oid,
                                     "lines": [{"item_id": self.item, "qty": "10", "rate": "200", "disc_pct": "5"}]})
        self.assertEqual(s, 200, inv)
        s, o = j(f"/api/orders/get?id={oid}")
        self.assertEqual((o["status"], o["invoices"][0]["id"], o["notes"][0]["number"], o["notes"][0]["items"]), ("Completed", inv["id"], "DN-0001", "Widget 4"))
        # editing the invoice without mentioning the order keeps the link
        j("/api/invoices/update", {"id": inv["id"], "date": "2026-04-10", "party_id": self.cust,
                                   "lines": [{"item_id": self.item, "qty": "9", "rate": "200"}]})
        self.assertEqual(j(f"/api/orders/get?id={oid}")[1]["status"], "Partly done")
        self.assertEqual(j("/api/orders/delete", {"id": oid})[0], 400)
        self.assertEqual(j("/api/orders?pending=1")[1][0]["number"], "SO-0001")
        self.assertEqual(j("/api/orders?kind=Purchase%20Order")[1], [])

    def test_edit_close_delete_and_reports(self):
        j = self.c.j
        oid = self.new_order()
        self.assertEqual(j("/api/orders/update", {"id": oid, "date": "2026-04-02", "party_id": self.cust,
                                                  "lines": [{"item_id": self.item, "qty": "3", "rate": "250"}]})[0], 200)
        self.assertEqual(j(f"/api/orders/get?id={oid}")[1]["value"], "750.00")
        self.assertEqual(j("/api/orders", {"kind": "Sales Order", "date": "2026-04-01", "party_id": self.sup, "lines": []})[0], 400)
        s, r = j("/api/report?name=Pending%20Sales%20Orders&start=2026-04-01&end=2026-06-30")
        self.assertEqual(r["rows"][0][1], "SO-0001")
        self.assertIn("Order Register", [x["name"] for x in j("/api/meta")[1]["report_catalog"]])
        j("/api/orders/close", {"id": oid})
        self.assertEqual(j(f"/api/orders/get?id={oid}")[1]["status"], "Closed")
        self.assertEqual(j("/api/report?name=Pending%20Sales%20Orders&start=2026-04-01&end=2026-06-30")[1]["rows"], [])
        self.assertEqual(j("/api/orders/delete", {"id": oid})[0], 200)
        self.assertIn("Order deleted", str(j("/api/audit")[1]))

    def test_viewer_may_read_orders_but_not_change_them(self):
        oid = self.new_order()
        self.c.j("/api/users", {"username": "orderview", "password": PW, "role": "viewer"})
        v = Client(self.base); v.j("/api/auth/login", {"username": "orderview", "password": PW})
        mine = [x["slug"] for x in v.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        v.j("/api/company/open", {"slug": mine})
        self.assertEqual((v.j("/api/orders")[0], v.j(f"/api/orders/get?id={oid}")[0]), (200, 200))
        for path, body in (("/api/orders", {}), ("/api/orders/update", {}), ("/api/orders/close", {"id": oid}),
                           ("/api/orders/note", {}), ("/api/orders/delete", {"id": oid}), ("/api/orders/note/delete", {"id": 1})):
            self.assertEqual(v.j(path, body)[0], 403, path)


if __name__ == "__main__":
    unittest.main()
