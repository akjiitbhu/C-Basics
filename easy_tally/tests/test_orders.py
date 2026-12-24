import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import orders, reports
from easytally.accounting import Books
from easytally.invoice_pdf import invoice_html

END = "2026-06-30"


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = Books.create(f"Ord {self.id().split('.')[-1]}", state="27")
        self.addCleanup(b.close)
        self.cust = b.add_ledger("Cust", "Sundry Debtors", state="27")
        self.sup = b.add_ledger("Sup", "Sundry Creditors", state="27")
        self.w = b.add_stock_item("Widget", opening_qty=100, opening_value="10000")
        self.g = b.add_stock_item("Gadget", opening_qty=50, opening_value="5000")
        self.svc = b.add_stock_item("Installation", is_service=True)

    def so(self, lines=None, date="01-04-2026", **kw):
        lines = [{"item_id": self.w, "qty": 10, "rate": "200"}, {"item_id": self.g, "qty": 4, "rate": "500", "disc_pct": 10}] if lines is None else lines
        return orders.add_order(self.b, "Sales Order", date, self.cust, lines, **kw)


class Orders(Base):
    def test_numbering_value_and_party_group(self):
        a, c = self.so(), self.so()
        self.assertEqual([o["number"] for o in orders.list_orders(self.b, "Sales Order")], ["SO-0002", "SO-0001"])
        self.assertEqual(orders.add_order(self.b, "Purchase Order", "01-04-2026", self.sup, [{"item_id": self.w, "qty": 1, "rate": "1"}]) and
                         orders.list_orders(self.b, "Purchase Order")[0]["number"], "PO-0001")      # numbers run per type
        o = orders.get_order(self.b, a)
        self.assertEqual(o["value"], 10 * 20000 + int(4 * 50000 * 0.9))                             # discount applied, GST excluded
        self.assertEqual(o["status"], "Open")
        for call in (lambda: orders.add_order(self.b, "Sales Order", "01-04-2026", self.sup, [{"item_id": self.w, "qty": 1}]),
                     lambda: orders.add_order(self.b, "Purchase Order", "01-04-2026", self.cust, [{"item_id": self.w, "qty": 1}]),
                     lambda: orders.add_order(self.b, "Quote", "01-04-2026", self.cust, [{"item_id": self.w, "qty": 1}]),
                     lambda: self.so(lines=[]), lambda: self.so(lines=[{"item_id": self.w, "qty": 0, "rate": "1"}]),
                     lambda: self.so(lines=[{"item_id": self.w, "qty": 1}, {"item_id": self.w, "qty": 2}]),
                     lambda: self.so(lines=[{"item_id": self.w, "qty": 1, "disc_pct": 150}]),
                     lambda: self.so(lines=[{"item_id": 999, "qty": 1}]),
                     lambda: self.so(due_date="01-03-2026")):
            with self.assertRaises(ValueError):
                call()

    def test_orders_do_not_touch_the_books_or_stock(self):
        before = (dict(self.b.balances()), reports.stock_value(self.b, END))
        self.so(); oid = self.so()
        orders.add_note(self.b, oid, "05-04-2026", [{"item_id": self.w, "qty": 3}])
        self.assertEqual((dict(self.b.balances()), reports.stock_value(self.b, END)), before)
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0], 0)

    def test_edit_delete_and_close(self):
        oid = self.so()
        orders.update_order(self.b, oid, "02-04-2026", self.cust, [{"item_id": self.w, "qty": 7, "rate": "250"}], due_date="30-04-2026", ref="PO/77")
        o = orders.get_order(self.b, oid)
        self.assertEqual((o["number"], len(o["lines"]), o["lines"][0]["qty"], o["due_date"], o["ref"]), ("SO-0001", 1, 7, "2026-04-30", "PO/77"))
        orders.set_closed(self.b, oid)
        self.assertEqual(orders.status(self.b, oid), "Closed")
        with self.assertRaises(ValueError):
            orders.invoice_draft(self.b, oid)
        orders.set_closed(self.b, oid, False)
        orders.delete_order(self.b, oid)
        with self.assertRaises(ValueError):
            orders.get_order(self.b, oid)
        self.assertEqual(self.b.conn.execute("SELECT COUNT(*) FROM order_lines").fetchone()[0], 0)


class Notes(Base):
    def test_delivery_notes_track_quantity_and_refuse_over_delivery(self):
        oid = self.so()
        n = orders.add_note(self.b, oid, "05-04-2026", [{"item_id": self.w, "qty": 6}], "first lorry")
        p = {l["item"]: l for l in orders.progress(self.b, oid)}
        self.assertEqual((p["Widget"]["delivered"], p["Widget"]["pending_deliver"]), (6, 4))
        self.assertEqual(orders.status(self.b, oid), "Partly done")
        self.assertEqual(orders.notes_for(self.b, oid)[0]["number"], "DN-0001")
        with self.assertRaises(ValueError) as cm:
            orders.add_note(self.b, oid, "06-04-2026", [{"item_id": self.w, "qty": 5}])
        self.assertIn("only 4", str(cm.exception))
        with self.assertRaises(ValueError):
            orders.add_note(self.b, oid, "06-04-2026", [{"item_id": self.svc, "qty": 1}])        # not on the order
        orders.delete_note(self.b, n)
        self.assertEqual(orders.progress(self.b, oid)[0]["pending_deliver"], 10)

    def test_receipt_notes_for_purchase_orders_and_services_are_not_delivered(self):
        po = orders.add_order(self.b, "Purchase Order", "01-04-2026", self.sup,
                              [{"item_id": self.w, "qty": 20, "rate": "100"}, {"item_id": self.svc, "qty": 1, "rate": "500"}])
        orders.add_note(self.b, po, "05-04-2026", [{"item_id": self.w, "qty": 20}])
        self.assertEqual(orders.notes_for(self.b, po)[0]["number"], "RN-0001")
        with self.assertRaises(ValueError):
            orders.add_note(self.b, po, "05-04-2026", [{"item_id": self.svc, "qty": 1}])        # services are invoiced, not received
        self.assertEqual([l["pending_deliver"] for l in orders.progress(self.b, po)], [0, 0])


class Invoicing(Base):
    def test_invoice_from_order_tracks_progress_to_completion(self):
        oid = self.so()
        d = orders.invoice_draft(self.b, oid)
        self.assertEqual((d["kind"], d["party_id"], [(l["qty"], l["rate"], l["disc_pct"]) for l in d["lines"]]),
                         ("Sales", self.cust, [("10", "200.00", ""), ("4", "500.00", "10")]))
        v1 = self.b.add_invoice("Sales", "10-04-2026", self.cust, [{"item_id": self.w, "qty": 6, "rate": "200"}], order_id=oid)
        self.assertEqual(orders.status(self.b, oid), "Partly done")
        self.assertEqual([l["qty"] for l in orders.invoice_draft(self.b, oid)["lines"]], ["4", "4"])
        self.b.add_invoice("Sales", "20-04-2026", self.cust, [{"item_id": self.w, "qty": 4, "rate": "200"},
                                                                {"item_id": self.g, "qty": 4, "rate": "450"}], order_id=oid)
        self.assertEqual(orders.status(self.b, oid), "Completed")
        self.assertEqual(len(orders.get_order(self.b, oid)["invoices"]), 2)
        with self.assertRaises(ValueError):
            orders.invoice_draft(self.b, oid)
        with self.assertRaises(ValueError):
            orders.delete_order(self.b, oid)                                                     # invoices hang off it
        self.assertEqual(orders.list_orders(self.b, only_pending=True), [])
        self.b.delete_voucher(v1)                                                                # deleting an invoice reopens the balance
        self.assertEqual(orders.status(self.b, oid), "Partly done")

    def test_link_rules_and_edit_keeps_the_link(self):
        oid = self.so()
        for kind, party in (("Purchase", self.sup), ("Sales", self.sup)):
            with self.assertRaises(ValueError):
                self.b.add_invoice(kind, "10-04-2026", party, [{"item_id": self.w, "qty": 1, "rate": "1"}], order_id=oid)
        with self.assertRaises(ValueError):
            self.b.add_invoice("Sales", "10-04-2026", self.cust, [(self.w, 1, "1")], order_id=9999)
        v = self.b.add_invoice("Sales", "10-04-2026", self.cust, [(self.w, 2, "200")], order_id=oid)
        self.b.update_invoice(v, "10-04-2026", self.cust, [(self.w, 3, "200")])
        self.assertEqual(self.b.get_voucher(v)["invoice"]["order_id"], oid)
        self.assertEqual(orders.progress(self.b, oid)[0]["invoiced"], 3)
        with self.assertRaises(ValueError):
            orders.update_order(self.b, oid, "01-04-2026", self.b.add_ledger("Other", "Sundry Debtors"), [{"item_id": self.w, "qty": 1}])

    def test_order_number_appears_on_the_printed_invoice(self):
        oid = self.so()
        v = self.b.add_invoice("Sales", "10-04-2026", self.cust, [(self.w, 2, "200")], order_id=oid)
        self.assertIn("SO-0001", invoice_html(self.b, v))
        v2 = self.b.add_invoice("Sales", "10-04-2026", self.cust, [(self.w, 2, "200")])
        self.assertNotIn("Order no.", invoice_html(self.b, v2))


class OrderReports(Base):
    def test_pending_orders_and_register(self):
        a = self.so(due_date="30-04-2026")
        self.so(date="02-04-2026")
        orders.add_note(self.b, a, "05-04-2026", [{"item_id": self.w, "qty": 6}])
        self.b.add_invoice("Sales", "10-04-2026", self.cust, [(self.w, 6, "200")], order_id=a)
        r = reports.run_report(self.b, "Pending Sales Orders", "2026-04-01", END)
        self.assertEqual(r.columns[5], "Delivered")
        self.assertEqual([(x[1], x[3], x[4], x[5], x[6], x[7]) for x in r.rows],
                         [("SO-0001", "Widget", "10", "6", "6", "4"), ("SO-0001", "Gadget", "4", "0", "0", "4"),
                          ("SO-0002", "Widget", "10", "0", "0", "10"), ("SO-0002", "Gadget", "4", "0", "0", "4")])
        self.assertEqual(r.red[0], [8])                                                          # SO-0001 was due 30 Apr: overdue at 30 Jun
        self.assertEqual(r.links[0][2][0], "ledger")
        early = reports.run_report(self.b, "Pending Sales Orders", "2026-04-01", "2026-04-01")
        self.assertEqual({x[1] for x in early.rows}, {"SO-0001"})                                # SO-0002 not yet placed on 1 Apr
        reg = reports.run_report(self.b, "Order Register", "2026-04-01", END)
        self.assertEqual([x[1] for x in reg.rows], ["SO-0001", "SO-0002"])
        self.assertEqual(reg.rows[0][6], "Partly done")
        self.assertEqual(reports.run_report(self.b, "Pending Purchase Orders", "2026-04-01", END).rows, [])
        self.assertEqual(reports.run_report(self.b, "Pending Purchase Orders", "2026-04-01", END).title[:23], "Pending Purchase Orders")


if __name__ == "__main__":
    unittest.main()
