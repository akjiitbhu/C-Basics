import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from tests.test_web import Client, PW, WebBase


class TdsOverHttp(WebBase):
    def setUp(self):
        super().setUp()
        self.admin(); self.company()
        j = self.c.j
        self.fee = j("/api/items", {"name": "Consulting", "gst_rate": 18, "is_service": True})[1]["id"]
        self.sup = j("/api/ledgers", {"name": "Supplier", "group": "Sundry Creditors", "pan": "ABCDE1234F"})[1]["id"]
        self.sections = {s["code"]: s for s in j("/api/taxsections")[1]}

    def test_ledger_pan_and_default_section(self):
        j = self.c.j
        self.assertEqual(j("/api/ledgers", {"name": "Bad", "group": "Sundry Creditors", "pan": "XYZ"})[0], 400)
        led = [l for l in j("/api/ledgers")[1] if l["id"] == self.sup][0]
        self.assertEqual((led["pan"], led["tax_section_id"]), ("ABCDE1234F", ""))
        j("/api/ledgers/update", {"id": self.sup, "tax_section_id": self.sections["194J-Prof"]["id"]})
        self.assertEqual([l for l in j("/api/ledgers")[1] if l["id"] == self.sup][0]["tax_section_id"], self.sections["194J-Prof"]["id"])
        j("/api/ledgers/update", {"id": self.sup, "name": "Supplier"})                       # an edit that omits it keeps it
        self.assertEqual([l for l in j("/api/ledgers")[1] if l["id"] == self.sup][0]["tax_section_id"], self.sections["194J-Prof"]["id"])

    def test_preview_save_and_report(self):
        j = self.c.j
        sid = self.sections["194J-Prof"]["id"]
        body = {"kind": "Purchase", "date": "2026-04-10", "party_id": self.sup, "tax_section": sid,
                "lines": [{"item_id": self.fee, "qty": "1", "rate": "100000"}]}
        s, p = j("/api/invoices/preview", body)
        self.assertEqual(s, 200, p)
        self.assertEqual((p["tds"]["code"], p["tds"]["rate"], p["tds"]["amount"], p["tds"]["payable"], p["total"]),
                         ("194J-Prof", "10", "10,000.00", "1,08,000.00", "1,18,000.00"))
        self.assertIsNone(j("/api/invoices/preview", {**body, "tax_section": ""})[1]["tds"])
        s, r = j("/api/invoices", body)
        self.assertEqual(s, 200, r)
        s, v = j(f"/api/voucher?id={r['id']}")
        self.assertEqual(v["invoice"]["tds"]["amount"], 1000000)
        j("/api/invoices/update", {"id": r["id"], "date": "2026-04-10", "party_id": self.sup, "lines": [{"item_id": self.fee, "qty": "2", "rate": "100000"}]})
        self.assertEqual(j(f"/api/voucher?id={r['id']}")[1]["invoice"]["tds"]["amount"], 2000000)    # an edit keeps the section
        rep = j("/api/report?name=TDS%20%2F%20TCS%20Register&start=2026-04-01&end=2027-03-31")[1]
        self.assertEqual(rep["rows"][0][2:5], ["Supplier", "ABCDE1234F", "194J-Prof"])
        cat = [x["name"] for x in j("/api/meta")[1]["report_catalog"]]
        self.assertIn("TDS / TCS Liability", cat)
        wrong = j("/api/invoices", {**body, "kind": "Sales", "party_id": self.sup})
        self.assertEqual(wrong[0], 400)

    def test_sections_admin_only_and_audited(self):
        j = self.c.j
        s, n = j("/api/taxsections", {"kind": "TDS", "code": "MY1", "name": "Mine", "rate": "5", "th_annual": "25000", "on_excess": True})
        self.assertEqual(s, 200, n)
        mine = [x for x in j("/api/taxsections")[1] if x["code"] == "MY1"][0]
        self.assertEqual((mine["rate"], mine["rate_nopan"], mine["th_annual"], mine["on_excess"]), ("5", "5", "25000.00", True))
        self.assertEqual(j("/api/taxsections", {"id": n["id"], "kind": "TDS", "code": "MY1", "name": "Mine", "rate": "6", "rate_nopan": "20"})[0], 200)
        self.assertEqual(j("/api/taxsections", {"kind": "TDS", "code": "MY1", "name": "Dup", "rate": "1"})[0], 400)
        self.assertEqual(j("/api/taxsections/delete", {"id": n["id"]})[0], 200)
        self.assertIn("TDS / TCS section saved", str(j("/api/audit")[1]))
        self.c.j("/api/users", {"username": "acct9", "password": PW, "role": "accountant"})
        a = Client(self.base); a.j("/api/auth/login", {"username": "acct9", "password": PW})
        mine_co = [x["slug"] for x in a.j("/api/companies")[1] if x["name"] == f"Web {self.tag}"][0]
        a.j("/api/company/open", {"slug": mine_co})
        self.assertEqual(a.j("/api/taxsections")[0], 200)                                      # everyone can read the list
        self.assertEqual(a.j("/api/taxsections", {"kind": "TDS", "code": "X", "name": "x", "rate": "1"})[0], 403)
        self.assertEqual(a.j("/api/taxsections/delete", {"id": 1})[0], 403)


if __name__ == "__main__":
    unittest.main()
