import os
import tempfile
import unittest

os.environ["EASYTALLY_HOME"] = tempfile.mkdtemp()

from easytally import budgets, costcentres, reports
from easytally.accounting import Books

START, END = "2026-04-01", "2026-06-30"


def book(testcase) -> Books:
    """A small year of trading: stock in, stock out, returns, a loan, an asset, a cash transfer."""
    b = Books.create(f"Pack {testcase.id().split('.')[-1]}", state="27")
    testcase.addCleanup(b.close)
    b.add_ledger("HDFC", "Bank Accounts", opening="100000")
    b.add_ledger("Petty Cash", "Cash-in-Hand", opening="5000")
    b.add_ledger("Capital", "Capital Account", opening="105000", side="Cr")
    acme = b.add_ledger("Acme", "Sundry Debtors", state="29")
    sup = b.add_ledger("Supplier", "Sundry Creditors", state="27")
    rent = b.add_ledger("Rent", "Indirect Expenses")
    loan = b.add_ledger("Bank Loan", "Secured Loans")
    comp = b.add_ledger("Computer", "Fixed Assets")
    widget = b.add_stock_item("Widget", hsn="8501", gst_rate=18)
    snack = b.add_stock_item("Snack", hsn="2106", unit="Kg", gst_rate=5)
    L = b.ledger_id
    b.add_invoice("Purchase", "02-04-2026", sup, [(widget, 10, "100")], ref="P1")
    b.add_invoice("Purchase", "03-04-2026", sup, [(snack, 20, "50")], ref="P2")
    b.add_invoice("Sales", "05-04-2026", acme, [(widget, 4, "200")], ref="S1")
    b.add_invoice("Sales", "10-05-2026", acme, [(snack, 10, "80")], ref="S2")
    b.add_invoice("Credit Note", "15-05-2026", acme, [(widget, 1, "200")], ref="CN1")
    b.add_invoice("Debit Note", "20-05-2026", sup, [(widget, 2, "100")], ref="DN1")
    hd, pc = L("HDFC"), L("Petty Cash")
    b.add_voucher("Journal", "10-04-2026", [(hd, "Dr", 50000), (loan, "Cr", 50000)], "term loan")
    b.add_voucher("Payment", "12-04-2026", [(comp, "Dr", 20000), (hd, "Cr", 20000)], "laptops")
    b.add_voucher("Contra", "15-04-2026", [(pc, "Dr", 2000), (hd, "Cr", 2000)])
    b.add_voucher("Receipt", "25-04-2026", [(hd, "Dr", 944), (acme, "Cr", 944)])
    b.add_voucher("Payment", "28-04-2026", [(sup, "Dr", 1180), (hd, "Cr", 1180)])
    b.add_voucher("Payment", "01-06-2026", [(rent, "Dr", 5000), (pc, "Cr", 5000)])
    return b


def cells(report, label_col=0):
    """{first column text: row} for quick lookups."""
    return {r[label_col].strip(): r for r in report.rows}


class CashReports(unittest.TestCase):
    def setUp(self):
        self.b = book(self)
        bal = self.b.balances()
        self.cash_bank = bal[self.b.ledger_id("HDFC")] + bal[self.b.ledger_id("Petty Cash")] + bal[self.b.ledger_id("Cash")]

    def test_receipts_and_payments_tie_to_the_real_balances(self):
        rp = reports.run_report(self.b, "Receipts & Payments", START, END)
        self.assertEqual(self.cash_bank, 12976400)
        rows = cells(rp)
        self.assertEqual(rows["Opening balance (cash and bank)"][1], "1,05,000.00 Dr")
        self.assertEqual(rows["Closing balance (cash and bank)"][2], "1,29,764.00 Dr")
        self.assertEqual((rows["Bank Loan"][1], rows["Acme"][1]), ("50,000.00", "944.00"))
        self.assertEqual((rows["Computer"][2], rows["Rent"][2], rows["Supplier"][2]), ("20,000.00", "5,000.00", "1,180.00"))
        total = rp.rows[-1]
        self.assertEqual((total[0], total[1], total[2]), ("TOTAL", "1,55,944.00", "1,55,944.00"))     # both sides agree
        self.assertNotIn("Petty Cash", rows)                                    # the cash<->bank transfer is not a receipt or payment

    def test_cash_flow_sections_add_up(self):
        cf = reports.run_report(self.b, "Cash Flow", START, END)
        rows = cells(cf)
        self.assertEqual(rows["Net cash from operating activities"][1], "-5,236.00")     # +944 -1,180 -5,000
        self.assertEqual(rows["Net cash from investing activities"][1], "-20,000.00")
        self.assertEqual(rows["Net cash from financing activities"][1], "50,000.00")
        self.assertEqual(rows["NET INCREASE / (DECREASE) IN CASH AND BANK"][1], "24,764.00")
        self.assertEqual(rows["Closing cash and bank balance"][1], "1,29,764.00 Dr")
        self.assertEqual(cf.links[[r[0].strip() for r in cf.rows].index("Fixed Assets")][0], ["group", "Fixed Assets"])

    def test_cash_bank_book(self):
        cb = reports.run_report(self.b, "Cash/Bank Book", START, END)
        rows = cells(cb)
        self.assertEqual(rows["HDFC"][4], "1,27,764.00 Dr")
        self.assertEqual(rows["Petty Cash"][1:5], ["5,000.00 Dr", "2,000.00", "5,000.00", "2,000.00 Dr"])
        self.assertEqual(rows["TOTAL"][4], "1,29,764.00 Dr")
        self.assertEqual(cb.links[0][0][0], "ledger")


class Registers(unittest.TestCase):
    def setUp(self):
        self.b = book(self)

    def test_sales_register_nets_credit_notes_with_month_totals(self):
        sr = reports.run_report(self.b, "Sales Register", START, END)
        by = cells(sr)
        self.assertEqual(by["Total April 2026"][5:], ["800.00", "0.00", "0.00", "144.00", "944.00"])
        self.assertEqual(by["Total May 2026"][5:], ["600.00", "0.00", "0.00", "4.00", "604.00"])           # 800 - 200 credit note
        self.assertEqual(by["NET SALES"][5:], ["1,400.00", "0.00", "0.00", "148.00", "1,548.00"])
        cn = [r for r in sr.rows if r[3] == "CN1"][0]
        self.assertEqual((cn[2], cn[5], cn[9]), ("Credit Note", "-200.00", "-236.00"))
        self.assertEqual(cn[4], "Unregistered")
        i = sr.rows.index(cn)
        self.assertEqual((sr.links[i][3][0], sr.links[i][1][0]), ("voucher", "ledger"))

    def test_purchase_register(self):
        pr = reports.run_report(self.b, "Purchase Register", START, END)
        net = cells(pr)["NET PURCHASES"]
        self.assertEqual(net[5:], ["1,800.00", "97.00", "97.00", "0.00", "1,994.00"])
        self.assertEqual(reports.run_report(self.b, "Sales Register", "2026-07-01", END).rows[-1][5], "0.00")   # empty period

    def test_hsn_summaries_are_net_of_returns(self):
        out = cells(reports.run_report(self.b, "HSN Summary (Sales)", START, END))
        self.assertEqual(out["8501"][2:], ["NOS", "3", "600.00", "108.00", "0.00", "0.00", "708.00"])
        self.assertEqual(out["2106"][2:], ["KGS", "10", "800.00", "40.00", "0.00", "0.00", "840.00"])
        inw = cells(reports.run_report(self.b, "HSN Summary (Purchase)", START, END))
        self.assertEqual(inw["8501"][3:], ["8", "800.00", "0.00", "72.00", "72.00", "944.00"])
        self.assertEqual(inw["TOTAL"][4], "1,800.00")

    def test_voucher_register_by_type(self):
        vr = reports.run_report(self.b, "Voucher Register", START, END, vtype="Payment")
        rows = cells(vr, 3)
        self.assertEqual([r[4] for r in vr.rows[:-1]], ["20,000.00", "1,180.00", "5,000.00"])
        self.assertEqual(vr.rows[-1][4], "26,180.00")
        self.assertEqual(vr.links[0][0][0], "voucher")
        inv = reports.run_report(self.b, "Voucher Register", START, END, vtype="Sales")
        self.assertEqual((inv.rows[0][3], inv.rows[0][4]), ("Acme", "944.00"))
        self.assertEqual(inv.links[0][3], ["ledger", self.b.ledger_id("Acme")])
        with self.assertRaises(ValueError):
            reports.run_report(self.b, "Voucher Register", START, END)


class StockReports(unittest.TestCase):
    def setUp(self):
        self.b = book(self)
        self.widget = [i["id"] for i in self.b.stock_items() if i["name"] == "Widget"][0]

    def test_stock_ledger_running_balance_matches_stock_summary(self):
        sl = reports.run_report(self.b, "Stock Ledger", START, END, item_id=self.widget)
        self.assertEqual([r[5] for r in sl.rows], ["0", "10", "6", "7", "5", "5"])        # opening, +10, -4, +1, -2, closing
        self.assertEqual([r[1] for r in sl.rows[1:-1]], ["Purchase", "Sales", "Credit Note", "Debit Note"])
        self.assertEqual(sl.rows[-1][3:6], ["11", "6", "5"])
        summary = [r for r in reports.stock_summary(self.b, END).rows if r[0] == "Widget"][0]
        self.assertEqual(summary[4], "5")                                                 # same closing quantity
        self.assertEqual(sl.links[1][2], ["ledger", self.b.ledger_id("Supplier")])
        with self.assertRaises(ValueError):
            reports.run_report(self.b, "Stock Ledger", START, END)

    def test_stock_ledger_opening_respects_the_period_start(self):
        sl = reports.run_report(self.b, "Stock Ledger", "2026-05-01", END, item_id=self.widget)
        self.assertEqual(sl.rows[0][5], "6")                                              # 10 bought, 4 sold before May

    def test_item_wise_summary(self):
        it = reports.run_report(self.b, "Item-wise Summary", START, END)
        rows = cells(it)
        self.assertEqual(rows["Widget"][2:], ["3", "600.00", "8", "800.00"])
        self.assertEqual(rows["Snack"][2:], ["10", "800.00", "20", "1,000.00"])
        self.assertEqual((rows["TOTAL"][3], rows["TOTAL"][5]), ("1,400.00", "1,800.00"))
        self.assertEqual(it.links[0][0][0], "item")


class Statements(unittest.TestCase):
    def setUp(self):
        self.b = book(self)

    def test_trading_account_gross_profit_agrees_with_profit_and_loss(self):
        ta = cells(reports.run_report(self.b, "Trading Account", START, END))
        self.assertEqual((ta["Sales"][1], ta["Closing Stock"][1], ta["Purchase"][1]), ("1,400.00", "1,000.00", "1,800.00"))
        self.assertEqual(ta["GROSS PROFIT"][1], "600.00")
        pl = cells(reports.run_report(self.b, "Profit & Loss", START, END))
        self.assertEqual(pl["NET LOSS"][1], "4,400.00")                                  # 600 gross profit - 5,000 rent

    def test_ratio_analysis(self):
        ra = cells(reports.run_report(self.b, "Ratio Analysis", START, END))
        self.assertEqual(ra["Working capital"][1], "1,30,600.00")
        self.assertEqual(ra["Current ratio"][1], "171.05 : 1")
        self.assertEqual(ra["Quick ratio"][1], "169.75 : 1")
        self.assertEqual(ra["Gross profit %"][1], "42.86 %")
        self.assertEqual(ra["Net profit %"][1], "-314.29 %")
        self.assertEqual(ra["Debt : equity"][1], "0.50 : 1")

    def test_ratios_do_not_divide_by_zero_on_an_empty_company(self):
        b = Books.create("Empty Ratios Co", state="27")
        self.addCleanup(b.close)
        ra = cells(reports.run_report(b, "Ratio Analysis", START, END))
        self.assertEqual({r[1] for r in ra.values()} - {"0.00"}, {"n/a"})

    def test_group_summary_drills_from_primary_groups_down_to_ledgers(self):
        top = reports.run_report(self.b, "Group Summary", START, END, group="")
        rows = cells(top)
        self.assertEqual(rows["TOTAL"][4], "")                                            # all balances net to zero
        i = [r[0] for r in top.rows].index("Current Assets")
        self.assertEqual(top.links[i][0], ["group", "Current Assets"])
        ca = cells(reports.run_report(self.b, "Group Summary", START, END, group="Current Assets"))
        self.assertEqual(ca["Bank Accounts"][4], "1,27,764.00 Dr")
        self.assertEqual(ca["Sundry Debtors"][4], "604.00 Dr")
        ba = reports.run_report(self.b, "Group Summary", START, END, group="Bank Accounts")
        hd = [r for r in ba.rows if r[0].strip() == "HDFC"][0]
        self.assertEqual(hd[1:], ["1,00,000.00 Dr", "50,944.00", "23,180.00", "1,27,764.00 Dr"])
        self.assertEqual(ba.links[ba.rows.index(hd)][0], ["ledger", self.b.ledger_id("HDFC")])
        with self.assertRaises(ValueError):
            reports.run_report(self.b, "Group Summary", START, END, group="No Such Group")


class DrillDownLinks(unittest.TestCase):
    def setUp(self):
        self.b = book(self)

    def test_day_book_and_ledger_statement_link_to_vouchers_and_ledgers(self):
        db = reports.run_report(self.b, "Day Book", START, END)
        i = [r[3] for r in db.rows].index("Rent")
        kinds = {c: v[0] for c, v in db.links[i].items()}
        self.assertEqual(kinds, {1: "voucher", 2: "voucher", 3: "ledger"})
        self.assertEqual(db.links[i][3][1], self.b.ledger_id("Rent"))
        ls = reports.run_report(self.b, "Ledger Statement", START, END, ledger_id=self.b.ledger_id("Acme"))
        row = [r for r in ls.rows if r[1] == "Receipt"][0]
        j = ls.rows.index(row)
        self.assertEqual(ls.links[j][3], ["ledger", self.b.ledger_id("HDFC")])           # single counter-ledger is clickable
        self.assertEqual(ls.links[j][1][0], "voucher")

    def test_statements_link_their_ledgers_and_ageing_links_to_bills(self):
        tb = reports.run_report(self.b, "Trial Balance", START, END)
        i = [r[0] for r in tb.rows].index("Rent")
        self.assertEqual(tb.links[i][0], ["ledger", self.b.ledger_id("Rent")])
        bs = reports.run_report(self.b, "Balance Sheet", START, END)
        j = [r[0].strip() for r in bs.rows].index("HDFC")
        self.assertEqual(bs.links[j][0][0], "ledger")
        ag = reports.run_report(self.b, "Receivables Ageing", START, END)
        self.assertEqual(ag.links[0][0], ["bills", self.b.ledger_id("Acme")])

    def test_catalog_describes_every_report_and_every_name_runs(self):
        names = [c["name"] for c in reports.report_catalog()]
        self.assertEqual(names, reports.REPORT_NAMES)
        self.assertEqual(len(set(names)), len(names))
        self.assertTrue(set(reports.DESKTOP_REPORTS) <= set(names))
        need = {c["name"]: c["params"] for c in reports.report_catalog()}
        kw = {"ledger_id": self.b.ledger_id("Acme"), "group": "Current Assets", "vtype": "Payment",
              "item_id": self.b.stock_items()[0]["id"], "cc_id": costcentres.add(self.b, "Pune site"),
              "budget_id": budgets.create(self.b, "FY plan", "2026-04-01", "2027-03-31")}
        for name in names:
            if name == "Bank Reconciliation":
                rep = reports.run_report(self.b, name, START, END, **{**kw, "ledger_id": self.b.ledger_id("HDFC")})
            else:
                rep = reports.run_report(self.b, name, START, END, **kw)
            self.assertTrue(rep.title and rep.columns, name)
            self.assertTrue(all(len(r) == len(rep.columns) for r in rep.rows), f"ragged rows in {name}")
        self.assertEqual(need["Stock Ledger"], ["item"])
        with self.assertRaises(ValueError):
            reports.run_report(self.b, "Nonexistent", START, END)


if __name__ == "__main__":
    unittest.main()
