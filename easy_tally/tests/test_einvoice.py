import json
import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import einvoice
from easytally.accounting import Books

CO, BUY, BUY2 = "27AAPFU0939F1ZV", "27AABCS1429B1ZB", "29AABCT1332L1ZA"


class Base(unittest.TestCase):
    def setUp(self):
        self.b = b = Books.create(f"Einv {self.id().split('.')[-1]}", state="27", gstin=CO)
        self.addCleanup(b.close)
        b.set_settings({"address": "12 Mill Road, Andheri", "city": "Mumbai", "pincode": "400053", "phone": "+91 98200 12345",
                        "invoice_prefix": "INV/"})
        self.cust = b.add_ledger("Alpha Traders", "Sundry Debtors", gstin=BUY, state="27", address="5 Market St", city="Pune",
                                 pincode="411001")
        self.far = b.add_ledger("Beta Exports", "Sundry Debtors", gstin=BUY2, state="29", address="9 Brigade Rd", city="Bengaluru",
                                pincode="560001")
        self.item = b.add_stock_item("Widget", unit="Nos", hsn="8501", gst_rate=18, opening_qty=100, opening_value="10000")
        self.svc = b.add_stock_item("Installation", unit="Nos", hsn="9954", gst_rate=18, is_service=True)

    def sale(self, party=None, lines=None, **kw):
        lines = lines or [{"item_id": self.item, "qty": 2, "rate": "30000", "gst_rate": 18}]
        return self.b.add_invoice("Sales", "2026-04-10", party or self.cust, lines, **kw)


class EInvoiceJson(Base):
    def test_intra_state_document_has_the_portal_structure_and_totals(self):
        vid = self.sale(vehicle_no="mh 12 ab 1234", transporter="Fast Cargo", trans_id="27AAACF1234A1Z5", distance=150)
        doc, problems = einvoice.build_einvoice(self.b, vid)
        self.assertEqual(problems, [])
        self.assertEqual(doc["Version"], "1.1")
        self.assertEqual(doc["DocDtls"], {"Typ": "INV", "No": "INV/0001", "Dt": "10/04/2026"})
        self.assertEqual(doc["SellerDtls"]["Gstin"], CO)
        self.assertEqual((doc["SellerDtls"]["Stcd"], doc["SellerDtls"]["Pin"], doc["SellerDtls"]["Ph"]), ("27", 400053, "919820012345"))
        self.assertEqual((doc["BuyerDtls"]["Gstin"], doc["BuyerDtls"]["Pos"], doc["BuyerDtls"]["Pin"]), (BUY, "27", 411001))
        it = doc["ItemList"][0]
        self.assertEqual((it["HsnCd"], it["Qty"], it["UnitPrice"], it["AssAmt"], it["GstRt"]), ("8501", 2.0, 30000.0, 60000.0, 18.0))
        self.assertEqual((it["CgstAmt"], it["SgstAmt"], it["IgstAmt"], it["TotItemVal"]), (5400.0, 5400.0, 0.0, 70800.0))
        self.assertEqual((doc["ValDtls"]["AssVal"], doc["ValDtls"]["CgstVal"], doc["ValDtls"]["TotInvVal"]), (60000.0, 5400.0, 70800.0))
        self.assertEqual(doc["EwbDtls"], {"Distance": 150, "TransMode": "1", "TransId": "27AAACF1234A1Z5", "TransName": "Fast Cargo",
                                          "VehNo": "MH12AB1234", "VehType": "R"})
        json.dumps(doc)

    def test_inter_state_uses_igst(self):
        doc, problems = einvoice.build_einvoice(self.b, self.sale(self.far))
        self.assertEqual(problems, [])
        v = doc["ValDtls"]
        self.assertEqual((v["IgstVal"], v["CgstVal"], v["SgstVal"], v["TotInvVal"]), (10800.0, 0.0, 0.0, 70800.0))
        self.assertEqual(doc["BuyerDtls"]["Stcd"], "29")

    def test_discount_round_off_and_services(self):
        vid = self.sale(lines=[{"item_id": self.item, "qty": 3, "rate": "333.33", "gst_rate": 18, "disc_amt": "10"},
                               {"item_id": self.svc, "qty": 1, "rate": "500", "gst_rate": 18}], round_off=True)
        doc, problems = einvoice.build_einvoice(self.b, vid)
        self.assertEqual(problems, [])
        a, s = doc["ItemList"]
        self.assertEqual((a["Discount"], s["IsServc"], s["HsnCd"]), (10.0, "Y", "9954"))
        v = doc["ValDtls"]
        self.assertAlmostEqual(sum(i["TotItemVal"] for i in doc["ItemList"]) + v["RndOffAmt"], v["TotInvVal"], places=2)

    def test_problems_are_explained(self):
        b = self.b
        nopin = b.add_ledger("No Details", "Sundry Debtors", gstin="24AAACC4175D1Z1", state="24")
        item = b.add_stock_item("Nohsn", unit="Nos", hsn="", gst_rate=18, opening_qty=10, opening_value="100")
        vid = b.add_invoice("Sales", "2026-04-10", nopin, [{"item_id": item, "qty": 1, "rate": "100", "gst_rate": 18}], ref="0-BAD NO")
        text = " | ".join(einvoice.build_einvoice(b, vid)[1])
        for frag in ("No Details: address", "PIN code", "HSN", "will be rejected"):
            self.assertIn(frag, text)
        plain = b.add_ledger("Walk-in", "Sundry Debtors")
        self.assertIn("no GSTIN", " ".join(einvoice.build_einvoice(b, self.sale(plain))[1]))

    def test_only_sales_and_credit_notes(self):
        p = self.b.add_invoice("Purchase", "2026-04-10", self.cust, [{"item_id": self.item, "qty": 1, "rate": "100", "gst_rate": 18}])
        self.assertIn("not for a Purchase", einvoice.build_einvoice(self.b, p)[1][0])
        vid = self.sale()
        cn = self.b.add_invoice("Credit Note", "2026-04-12", self.cust, [{"item_id": self.item, "qty": 1, "rate": "30000", "gst_rate": 18}],
                                ref="CN/1")
        doc, problems = einvoice.build_einvoice(self.b, cn)
        self.assertEqual((problems, doc["DocDtls"]["Typ"]), ([], "CRN"))

    def test_company_details_are_checked(self):
        b = Books.create("Einv bare", state="27", gstin="")
        self.addCleanup(b.close)
        c = b.add_ledger("C", "Sundry Debtors", gstin=BUY, state="27", address="x street", city="Pune", pincode="411001")
        i = b.add_stock_item("W", hsn="8501", opening_qty=5, opening_value="50")
        v = b.add_invoice("Sales", "2026-04-10", c, [{"item_id": i, "qty": 1, "rate": "100", "gst_rate": 18}], ref="A/1")
        text = " ".join(einvoice.build_einvoice(b, v)[1])
        self.assertIn("company's GSTIN", text)
        self.assertIn("company's address", text)

    def test_ship_to_and_bad_vehicle(self):
        vid = self.sale(ship_to="Godown 4, Hadapsar", vehicle_no="BADVEH")
        doc, problems = einvoice.build_einvoice(self.b, vid)
        self.assertEqual(doc["ShipDtls"]["Addr1"], "Godown 4")
        self.assertIn("Vehicle number", problems[0])


class EwayBill(Base):
    def test_bill_carries_goods_only_with_tax_rates(self):
        vid = self.sale(lines=[{"item_id": self.item, "qty": 2, "rate": "30000", "gst_rate": 18},
                               {"item_id": self.svc, "qty": 1, "rate": "1000", "gst_rate": 18}], vehicle_no="MH12AB1234", distance=100)
        bill, problems = einvoice.build_ewb(self.b, vid)
        self.assertEqual(problems, [])
        self.assertEqual(len(bill["itemList"]), 1)
        it = bill["itemList"][0]
        self.assertEqual((it["hsnCode"], it["cgstRate"], it["sgstRate"], it["igstRate"], it["taxableAmount"]), (8501, 9.0, 9.0, 0, 60000.0))
        self.assertEqual((bill["totalValue"], bill["cgstValue"], bill["otherValue"], bill["totInvValue"]), (60000.0, 5400.0, 1180.0, 71980.0))
        self.assertEqual((bill["docNo"], bill["docDate"], bill["transMode"], bill["vehicleNo"], bill["transDistance"]), ("INV/0001", "10/04/2026", "1", "MH12AB1234", "100"))
        self.assertEqual((bill["fromStateCode"], bill["toStateCode"], bill["toGstin"]), (27, 27, BUY))

    def test_needs_transport_details(self):
        bill, problems = einvoice.build_ewb(self.b, self.sale())
        self.assertIn("vehicle number or the transporter", problems[0])
        rail = self.sale(trans_mode="2")
        self.assertIn("transport document number", einvoice.build_ewb(self.b, rail)[1][0])

    def test_services_only_is_refused(self):
        v = self.sale(lines=[{"item_id": self.svc, "qty": 1, "rate": "500", "gst_rate": 18}], vehicle_no="MH12AB1234")
        self.assertIn("only services", " ".join(einvoice.build_ewb(self.b, v)[1]))

    def test_transport_validation(self):
        for bad, msg in (({"trans_id": "123"}, "15-character"), ({"trans_mode": "9"}, "Mode of transport"),
                         ({"distance": 9999}, "between 0 and 4000"), ({"veh_type": "X"}, "Vehicle type")):
            with self.assertRaises(ValueError) as e:
                self.sale(**bad)
            self.assertIn(msg, str(e.exception))


class Files(Base):
    def test_file_stops_on_problems_unless_skipping(self):
        good = self.sale(vehicle_no="MH12AB1234")
        plain = self.b.add_ledger("Walk-in", "Sundry Debtors")
        bad = self.sale(plain)
        data, bad_map = einvoice.einvoice_file(self.b, [good, bad])
        self.assertIsNone(data)
        self.assertEqual(list(bad_map), [bad])
        data, bad_map = einvoice.einvoice_file(self.b, [good, bad], skip_invalid=True)
        self.assertEqual(len(json.loads(data)), 1)
        data, _ = einvoice.ewb_file(self.b, [good])
        j = json.loads(data)
        self.assertEqual((j["version"], len(j["billLists"])), ("1.0.0123", 1))
        with self.assertRaises(ValueError):
            einvoice.einvoice_file(self.b, [bad], skip_invalid=True)


class PortalResults(Base):
    IRN = "ab" * 32

    def test_record_lock_and_clear(self):
        vid = self.sale(vehicle_no="MH12AB1234")
        einvoice.record(self.b, vid, irn=self.IRN.upper(), ack_no="112345678901234", ack_date="11-04-2026", ewb_no="123456789012",
                        ewb_date="2026-04-11", ewb_valid="12/04/2026")
        log = self.b._einv_log(vid)
        self.assertEqual((log["irn"], log["ack_date"], log["ewb_valid"]), (self.IRN, "2026-04-11", "2026-04-12"))
        self.assertEqual(self.b.get_voucher(vid)["invoice"]["einv"]["ewb_no"], "123456789012")
        with self.assertRaises(ValueError) as e:
            self.b.delete_voucher(vid)
        self.assertIn("IRN", str(e.exception))
        with self.assertRaises(ValueError):
            self.b.update_invoice(vid, "2026-04-10", self.cust, [{"item_id": self.item, "qty": 1, "rate": "5", "gst_rate": 18}])
        einvoice.clear(self.b, vid, "irn")
        self.b.update_invoice(vid, "2026-04-10", self.cust, [{"item_id": self.item, "qty": 1, "rate": "5", "gst_rate": 18}],
                              vehicle_no="MH12AB1234")
        self.assertEqual(self.b._einv_log(vid)["ewb_no"], "123456789012")      # the e-way number stays until cleared
        einvoice.clear(self.b, vid, "ewb")
        self.assertIsNone(self.b._einv_log(vid))

    def test_validation(self):
        vid = self.sale()
        for kw, msg in (({"irn": "xyz"}, "64-character"), ({"irn": self.IRN}, "acknowledgement number"),
                        ({"ack_no": "abc"}, "digits"), ({"ewb_no": "12"}, "12 digits"), ({"ack_date": "soon"}, "Unreadable date")):
            with self.assertRaises(ValueError) as e:
                einvoice.record(self.b, vid, **kw)
            self.assertIn(msg, str(e.exception))
        p = self.b.add_invoice("Purchase", "2026-04-10", self.cust, [{"item_id": self.item, "qty": 1, "rate": "100", "gst_rate": 18}])
        with self.assertRaises(ValueError):
            einvoice.record(self.b, p, irn=self.IRN, ack_no="1")

    def test_pdf_shows_irn_and_status_list(self):
        from easytally.invoice_pdf import invoice_pdf
        vid = self.sale(vehicle_no="MH12AB1234")
        einvoice.record(self.b, vid, irn=self.IRN, ack_no="112345678901234", ack_date="2026-04-11", ewb_no="123456789012")
        self.assertTrue(invoice_pdf(self.b, vid).startswith(b"%PDF"))
        rows = einvoice.status_rows(self.b, "2026-04-01", "2026-04-30")
        self.assertEqual((rows[0]["irn"], rows[0]["ewb_no"], rows[0]["einv_problems"], rows[0]["ewb_needed"]), (self.IRN, "123456789012", [], True))


class Masters(Base):
    def test_ledger_address_edit_pincode_and_year_close(self):
        self.b.update_ledger(self.cust, address="7 New Rd", pincode="411002")
        l = self.b.get_ledger(self.cust)
        self.assertEqual((l["address"], l["city"], l["pincode"]), ("7 New Rd", "Pune", "411002"))
        with self.assertRaises(ValueError):
            self.b.update_ledger(self.cust, pincode="12")
        with self.assertRaises(ValueError):
            self.b.set_settings({"pincode": "abc"})

    def test_migration_from_v8(self):
        import sqlite3
        from easytally import db
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        db.init_company(c, "Old", "27", "")
        c.execute("ALTER TABLE ledgers DROP COLUMN address")
        c.execute("ALTER TABLE invoices DROP COLUMN distance")
        c.execute("DROP TABLE einvoice_log")
        c.execute("PRAGMA user_version=8")
        db.migrate(c)
        self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        c.execute("SELECT address FROM ledgers"); c.execute("SELECT distance FROM invoices"); c.execute("SELECT * FROM einvoice_log")


if __name__ == "__main__":
    unittest.main()
