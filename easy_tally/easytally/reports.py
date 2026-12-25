"""Reports. Every report returns a Report(title, columns, rows) so the UI and CSV export share it."""
import csv
from dataclasses import dataclass, field

from .accounting import Books, display_date
from .money import fmt, fmt_dr_cr


@dataclass
class Report:
    title: str
    columns: list
    rows: list = field(default_factory=list)
    red: list = field(default_factory=list)      # per row: column indexes to show in red (may be shorter than rows)
    links: list = field(default_factory=list)    # per row: {column: [kind, id]} for drill-down (kind: ledger|voucher|group|item|bills)

    def link(self, column, kind, ident):
        """Make a cell of the most recently added row clickable."""
        while len(self.links) < len(self.rows):
            self.links.append({})
        self.links[len(self.rows) - 1][column] = [kind, ident]

    def mark_red(self, columns):
        """Flag columns of the most recently added row."""
        while len(self.red) < len(self.rows) - 1:
            self.red.append([])
        self.red.append(list(columns))


def _dr(p):  # debit column text
    return fmt(p) if p > 0 else ""


def _cr(p):
    return fmt(-p) if p < 0 else ""


def day_book(b: Books, start, end) -> Report:
    r = Report(f"Day Book  {display_date(start)} to {display_date(end)}",
               ["Date", "Type", "No.", "Particulars", "Debit", "Credit", "Narration"])
    for v in b.vouchers(start, end):
        rows = b.conn.execute(
            "SELECT e.ledger_id, e.amount, l.name FROM entries e JOIN ledgers l ON l.id=e.ledger_id "
            "WHERE e.voucher_id=? ORDER BY e.amount DESC, e.id", (v["id"],)).fetchall()
        over = {x[0] for x in b.cash_single_excess([(e["ledger_id"], e["amount"]) for e in rows])}
        for e in rows:
            r.rows.append([display_date(v["date"]), v["vtype"], v["number"], e["name"],
                           _dr(e["amount"]), _cr(e["amount"]), v["narration"]])
            r.link(1, "voucher", v["id"]); r.link(2, "voucher", v["id"]); r.link(3, "ledger", e["ledger_id"])
            if e["ledger_id"] in over:                  # cash entry above the limit
                r.mark_red([4] if e["amount"] > 0 else [5])
    return r


def ledger_statement(b: Books, ledger_id: int, start, end) -> Report:
    led = b.get_ledger(ledger_id)
    r = Report(f"Ledger: {led['name']}  {display_date(start)} to {display_date(end)}",
               ["Date", "Type", "No.", "Particulars", "Debit", "Credit", "Balance"])
    running = _opening_on(b, ledger_id, start)
    r.rows.append(["", "", "", "Opening Balance", "", "", fmt_dr_cr(running)])
    rows = b.conn.execute(
        """SELECT v.id, v.date, v.vtype, v.number, e.amount FROM entries e
           JOIN vouchers v ON v.id = e.voucher_id
           WHERE e.ledger_id=? AND v.date BETWEEN ? AND ? ORDER BY v.date, v.id, e.id""",
        (ledger_id, start, end)).fetchall()
    for row in rows:
        others = ", ".join(x["name"] for x in b.voucher_entries(row["id"]) if x["name"] != led["name"])
        running += row["amount"]
        r.rows.append([display_date(row["date"]), row["vtype"], row["number"], others or led["name"],
                       _dr(row["amount"]), _cr(row["amount"]), fmt_dr_cr(running)])
        for col in (0, 1, 2):
            r.link(col, "voucher", row["id"])
        others_ids = [x["ledger_id"] for x in b.conn.execute(
            "SELECT DISTINCT ledger_id FROM entries WHERE voucher_id=? AND ledger_id != ?", (row["id"], ledger_id))]
        if len(others_ids) == 1:
            r.link(3, "ledger", others_ids[0])
        if led["group_name"] == "Cash-in-Hand":
            signed = [(x["ledger_id"], x["amount"]) for x in b.conn.execute(
                "SELECT ledger_id, amount FROM entries WHERE voucher_id=?", (row["id"],))]
            if any(x[0] == ledger_id for x in b.cash_single_excess(signed)):
                r.mark_red([4] if row["amount"] > 0 else [5])
    r.rows.append(["", "", "", "Closing Balance", "", "", fmt_dr_cr(running)])
    return r


def _opening_on(b: Books, ledger_id: int, start: str) -> int:
    """Balance of a ledger just before `start` (ledger opening + earlier vouchers)."""
    led = b.get_ledger(ledger_id)
    row = b.conn.execute(
        "SELECT COALESCE(SUM(e.amount),0) AS s FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
        "WHERE e.ledger_id=? AND v.date < ?", (ledger_id, start)).fetchone()
    return led["opening"] + row["s"]


def trial_balance(b: Books, as_on) -> Report:
    bal = b.balances(upto=as_on)
    r = Report(f"Trial Balance as on {display_date(as_on)}", ["Ledger", "Group", "Debit", "Credit"])
    td = tc = 0
    for led in b.ledgers():
        p = bal.get(led["id"], 0)
        if p == 0:
            continue
        r.rows.append([led["name"], led["group_name"], _dr(p), _cr(p)])
        r.link(0, "ledger", led["id"])
        td += max(p, 0)
        tc += max(-p, 0)
    opening_stock = stock_value(b, "1900-01-01")
    if opening_stock:
        r.rows.append(["Opening Stock", "Stock-in-Hand", fmt(opening_stock), ""])
        td += opening_stock
    r.rows.append(["TOTAL", "", fmt(td), fmt(tc)])
    if td != tc:
        diff = td - tc   # positive: debits exceed credits
        r.rows.append(["Difference (check opening balances)", "", "" if diff > 0 else fmt(-diff),
                       fmt(diff) if diff > 0 else ""])
    return r


def profit_and_loss(b: Books, start, end) -> Report:
    bal = b.balances(upto=end, start=start, with_opening=False)
    r = Report(f"Profit & Loss  {display_date(start)} to {display_date(end)}", ["Particulars", "Amount"])
    income = expense = 0
    from datetime import date, timedelta
    open_stock = stock_value(b, (date.fromisoformat(start) - timedelta(days=1)).isoformat())
    close_stock = stock_value(b, end)
    sections = (("Income", "Income"), ("Expense", "Expenses"))
    for nature, label in sections:
        r.rows.append([label.upper(), ""])
        total = 0
        if nature == "Income" and close_stock:
            total += close_stock
            r.rows.append(["   Closing Stock", fmt(close_stock)])
        if nature == "Expense" and open_stock:
            total += open_stock
            r.rows.append(["   Opening Stock", fmt(open_stock)])
        for led in b.ledgers():
            if led["nature"] != nature:
                continue
            p = bal.get(led["id"], 0)
            if p == 0:
                continue
            amount = -p if nature == "Income" else p
            total += amount
            r.rows.append([f"   {led['name']}", fmt(amount)])
            r.link(0, "ledger", led["id"])
        r.rows.append([f"Total {label}", fmt(total)])
        if nature == "Income":
            income = total
        else:
            expense = total
    net = income - expense
    r.rows.append(["NET PROFIT" if net >= 0 else "NET LOSS", fmt(abs(net))])
    return r


def balance_sheet(b: Books, as_on) -> Report:
    """Assets vs Liabilities. Net profit to date (incl. stock movement) is carried in.

    Opening stock is not a ledger, so enter capital/opening balances that include its value.
    """
    bal = b.balances(upto=as_on)
    r = Report(f"Balance Sheet as on {display_date(as_on)}", ["Particulars", "Amount"])
    nominal = sum(p for led in b.ledgers() if led["nature"] in ("Income", "Expense")
                  for p in [bal.get(led["id"], 0)])
    closing = stock_value(b, as_on)
    opening_all = stock_value(b, "1900-01-01")          # opening stock before any transaction
    profit = -nominal + closing - opening_all
    liab = 0
    r.rows.append(["LIABILITIES", ""])
    for led in b.ledgers():
        if led["nature"] == "Liability" and bal.get(led["id"], 0):
            amt = -bal[led["id"]]
            liab += amt
            r.rows.append([f"   {led['name']}", fmt(amt)])
            r.link(0, "ledger", led["id"])
    r.rows.append(["   Profit & Loss A/c (net, to date)", fmt(profit)])
    liab += profit
    r.rows.append(["Total Liabilities", fmt(liab)])
    assets = 0
    r.rows.append(["ASSETS", ""])
    if closing:
        assets += closing
        r.rows.append(["   Stock-in-Hand (closing)", fmt(closing)])
    for led in b.ledgers():
        if led["nature"] == "Asset" and bal.get(led["id"], 0):
            assets += bal[led["id"]]
            r.rows.append([f"   {led['name']}", fmt(bal[led["id"]])])
            r.link(0, "ledger", led["id"])
    r.rows.append(["Total Assets", fmt(assets)])
    if assets != liab:
        r.rows.append(["Difference (check opening balances)", fmt(assets - liab)])
    return r


KIND_LABEL = {"Sales": "Sales (output)", "Credit Note": "Credit Note (reduces output)",
              "Purchase": "Purchase (input)", "Debit Note": "Debit Note (reduces input)"}
KIND_ORDER = {"Sales": 0, "Credit Note": 1, "Purchase": 2, "Debit Note": 3}


def gst_summary(b: Books, start, end) -> Report:
    r = Report(f"GST Summary  {display_date(start)} to {display_date(end)}",
               ["Kind", "GST %", "Taxable", "CGST", "SGST", "IGST"])
    rows = b.conn.execute(
        """SELECT i.kind, l.gst_rate, SUM(l.taxable) t, SUM(l.cgst) c, SUM(l.sgst) s, SUM(l.igst) g
           FROM invoice_lines l JOIN invoices i ON i.voucher_id = l.voucher_id
           JOIN vouchers v ON v.id = i.voucher_id
           WHERE v.date BETWEEN ? AND ? GROUP BY i.kind, l.gst_rate""", (start, end)).fetchall()
    rows = sorted(rows, key=lambda x: (KIND_ORDER.get(x["kind"], 9), x["gst_rate"]))
    out = [0, 0, 0]      # net output tax: Sales - Credit Notes
    inp = [0, 0, 0]      # net input tax:  Purchase - Debit Notes
    for x in rows:
        r.rows.append([KIND_LABEL.get(x["kind"], x["kind"]), f"{x['gst_rate']}%", fmt(x["t"]),
                       fmt(x["c"]), fmt(x["s"]), fmt(x["g"])])
        sign = -1 if x["kind"] in ("Credit Note", "Debit Note") else 1
        bucket = out if x["kind"] in ("Sales", "Credit Note") else inp
        for i, k in enumerate(("c", "s", "g")):
            bucket[i] += sign * x[k]
    for i, name in enumerate(("CGST", "SGST", "IGST")):
        net = out[i] - inp[i]
        cells = ["", "", ""]
        cells[i] = fmt(abs(net))
        r.rows.append([f"Net {name} payable" if net >= 0 else f"Net {name} credit", "", ""] + cells)
    return r


def stock_positions(b: Books, as_on):
    """[(item_row, inward_qty, outward_qty, closing_qty, avg_cost_paise, value_paise)] as on a date.

    Valuation is weighted-average cost over opening stock plus purchases up to the date.
    """
    out = []
    for it in b.stock_items():
        if it["is_service"]:                 # freight, packing, labour...: taxed like goods but never held in stock
            continue
        q = b.conn.execute(
            """SELECT i.kind, SUM(l.qty) q, SUM(l.taxable) t FROM invoice_lines l
               JOIN invoices i ON i.voucher_id=l.voucher_id JOIN vouchers v ON v.id=i.voucher_id
               WHERE l.item_id=? AND v.date <= ? GROUP BY i.kind""", (it["id"], as_on)).fetchall()
        d = {x["kind"]: x for x in q}
        adj = b.conn.execute("SELECT COALESCE(SUM(qty), 0) FROM stock_moves WHERE item_id=? AND kind='Adjustment' AND date<=?",
                             (it["id"], as_on)).fetchone()[0]

        def g(kind, f):
            return d[kind][f] if kind in d else 0
        # Debit notes (purchase returns) reduce purchases; credit notes (sales returns) reduce sales.
        pq = g("Purchase", "q") - g("Debit Note", "q")
        pv = g("Purchase", "t") - g("Debit Note", "t")
        sq = g("Sales", "q") - g("Credit Note", "q")
        base_qty = it["opening_qty"] + pq
        avg = (it["opening_value"] + pv) / base_qty if base_qty else 0      # adjustments do not change the average cost
        in_qty = base_qty + max(adj, 0)
        out_qty = sq + max(-adj, 0)
        close = in_qty - out_qty
        out.append((it, in_qty, out_qty, close, avg, int(round(avg * close))))
    return out


def stock_value(b: Books, as_on) -> int:
    return sum(p[5] for p in stock_positions(b, as_on))


def stock_summary(b: Books, as_on) -> Report:
    r = Report(f"Stock Summary as on {display_date(as_on)}",
               ["Item", "Unit", "Inward", "Outward", "Closing Qty", "Avg Cost", "Value"])
    total = 0
    for it, in_qty, sq, close, avg, value in stock_positions(b, as_on):
        total += value
        r.rows.append([it["name"], it["unit"], f"{in_qty:g}", f"{sq:g}", f"{close:g}",
                       fmt(int(round(avg))), fmt(value)])
    r.rows.append(["TOTAL", "", "", "", "", "", fmt(total)])
    return r


def cash_exceptions(b: Books, start, end) -> Report:
    """Cash entries above the company's cash limits, plus same-day totals to one person that add up past them."""
    pay, recv, mode = b.cash_limits()
    r = Report(f"Cash Limit Exceptions  {display_date(start)} to {display_date(end)}   "
               f"(payments over {fmt(pay)}, receipts over {fmt(recv)})",
               ["Date", "Type", "No.", "Cash A/c", "Kind", "Party", "Amount", "Limit", "Issue"])
    if mode == "off":
        r.rows.append(["Cash limit checking is switched off (Admin > Company details).", "", "", "", "", "", "", "", ""])
        return r
    days = {}
    for v in b.vouchers(start, end):
        signed = [(x["ledger_id"], x["amount"]) for x in
                  b.conn.execute("SELECT ledger_id, amount FROM entries WHERE voucher_id=?", (v["id"],))]
        split = b._cash_split(signed)
        if not split:
            continue
        cash, others, info = split
        party = ", ".join(info[l][0] for l, _ in others)
        for lid, amt, kind, limit in b.cash_single_excess(signed):
            r.rows.append([display_date(v["date"]), v["vtype"], v["number"], info[lid][0], kind.title(), party,
                           fmt(amt), fmt(limit), "Single cash entry above the limit"])
            r.mark_red(range(len(r.columns)))
        if len(others) == 1:
            for l, a in cash:
                key = (v["date"], others[0][0], "receipt" if a > 0 else "payment")
                t = days.setdefault(key, [0, 0, party])
                t[0] += abs(a); t[1] += 1
    for (d, pid, kind), (total, n, party) in sorted(days.items()):
        limit = recv if kind == "receipt" else pay
        if n > 1 and limit > 0 and total > limit:
            r.rows.append([display_date(d), "Day total", "", "(several)", kind.title(), party, fmt(total), fmt(limit),
                           f"{n} cash entries on the same day add up to more than the limit"])
            r.mark_red(range(len(r.columns)))
    if not r.rows:
        r.rows.append(["No cash entries above the limit in this period.", "", "", "", "", "", "", "", ""])
    return r


BUCKETS = [("0-30", 0, 30), ("31-60", 31, 60), ("61-90", 61, 90), ("Over 90", 91, 10 ** 6)]


def party_bills(b: Books, ledger_id: int, as_on: str):
    """Open bills for a debtor/creditor using FIFO settlement.

    Bills are entries on the party's natural side (Dr for debtors, Cr for creditors): invoices,
    debit/credit adjustments and the opening balance. Entries on the other side (receipts, payments,
    credit/debit notes) settle the oldest bills first. Returns (open_bills, advance_paise) where each
    bill is dict(date, label, amount, pending, age) and `advance` is unmatched settlement.
    """
    from datetime import date
    led = b.get_ledger(ledger_id)
    sign = 1 if led["group_name"] == "Sundry Debtors" else -1
    bills, settle = [], 0
    if led["opening"] * sign > 0:
        bills.append({"date": None, "label": "Opening balance", "amount": abs(led["opening"])})
    elif led["opening"] * sign < 0:
        settle += abs(led["opening"])
    rows = b.conn.execute(
        """SELECT v.id, v.date, v.vtype, v.number, v.ref, e.amount, i.due_date
           FROM entries e JOIN vouchers v ON v.id=e.voucher_id LEFT JOIN invoices i ON i.voucher_id=v.id
           WHERE e.ledger_id=? AND v.date <= ? ORDER BY v.date, v.id, e.id""", (ledger_id, as_on)).fetchall()
    for x in rows:
        amt = x["amount"] * sign
        if amt > 0:
            bills.append({"date": x["date"], "amount": amt, "vid": x["id"], "due": x["due_date"] or None,
                          "label": x["ref"] or f"{x['vtype']} {x['number']}"})
        else:
            settle += -amt
    today = date.fromisoformat(as_on)
    for bill in bills:
        use = min(bill["amount"], settle)
        bill["pending"] = bill["amount"] - use
        settle -= use
        bill["age"] = (today - date.fromisoformat(bill["date"])).days if bill["date"] else None
    return [x for x in bills if x["pending"] > 0], settle


def ageing(b: Books, as_on, receivable=True) -> Report:
    group = "Sundry Debtors" if receivable else "Sundry Creditors"
    r = Report(f"{'Receivables' if receivable else 'Payables'} Ageing as on {display_date(as_on)}",
               ["Party", "Outstanding"] + [n for n, _, _ in BUCKETS] + ["Advance"])
    tot = [0] * (len(BUCKETS) + 2)
    for led in b.ledgers(group):
        open_bills, advance = party_bills(b, led["id"], as_on)
        cells = [0] * len(BUCKETS)
        for bill in open_bills:
            age = bill["age"] if bill["age"] is not None else 10 ** 6      # opening balance -> oldest
            for i, (_, lo, hi) in enumerate(BUCKETS):
                if lo <= age <= hi:
                    cells[i] += bill["pending"]
                    break
        pending = sum(cells)
        if not pending and not advance:
            continue
        r.rows.append([led["name"], fmt(pending)] + [fmt(c) if c else "" for c in cells]
                      + [fmt(advance) if advance else ""])
        r.link(0, "bills", led["id"])
        for i, v in enumerate([pending] + cells + [advance]):
            tot[i] += v
    r.rows.append(["TOTAL"] + [fmt(v) for v in tot])
    return r


def overdue(b: Books, as_on, receivable=True) -> Report:
    """Bills past the due date they were saved with (credit days), most overdue first. Bills with no terms are never overdue."""
    from datetime import date
    group = "Sundry Debtors" if receivable else "Sundry Creditors"
    r = Report(f"Overdue {'Receivables' if receivable else 'Payables'} as on {display_date(as_on)}",
               ["Party", "Bill", "Bill date", "Due date", "Pending", "Days overdue"])
    today, found = date.fromisoformat(as_on), []
    for led in b.ledgers(group):
        for bill in party_bills(b, led["id"], as_on)[0]:
            if bill.get("due") and bill["due"] < as_on:
                found.append((led, bill, (today - date.fromisoformat(bill["due"])).days))
    found.sort(key=lambda t: (-t[2], t[0]["name"], t[1]["date"]))
    for led, bill, days in found:
        r.rows.append([led["name"], bill["label"], display_date(bill["date"]), display_date(bill["due"]),
                       fmt(bill["pending"]), str(days)])
        r.link(0, "bills", led["id"])
        r.link(1, "voucher", bill["vid"])
    r.rows.append(["TOTAL", "", "", "", fmt(sum(t[1]["pending"] for t in found)), ""])
    return r


def bank_reconciliation(b: Books, ledger_id: int, as_on) -> Report:
    """Bank Reconciliation Statement: books balance -> bank balance, listing what the bank has not cleared yet."""
    s = b.recon_summary(ledger_id, as_on)
    r = Report(f"Bank Reconciliation: {s['ledger']} as on {display_date(as_on)}", ["Particulars", "Date", "Amount"])

    def lines(sign):
        for i in s["pending"]:
            if (i["amount"] > 0) == (sign > 0):
                r.rows.append([f"{i['vtype']} {i['ref'] or i['number']}: {i['particulars'] or ''}", display_date(i["date"]),
                               fmt(abs(i["amount"]))])
                r.link(0, "voucher", i["voucher_id"])
    r.rows.append([f"Balance as per books", "", fmt_dr_cr(s["books"]) or "0.00"])
    r.rows.append(["Add: payments issued but not yet cleared by the bank", "", ""])
    lines(-1)
    r.rows.append(["Total", "", fmt(s["payments_pending"])])
    r.rows.append(["Less: deposits not yet credited by the bank", "", ""])
    lines(1)
    r.rows.append(["Total ", "", fmt(s["deposits_in_transit"])])
    r.rows.append(["BALANCE AS PER BANK", "", fmt_dr_cr(s["bank"]) or "0.00"])
    return r


def outstanding_bills(b: Books, ledger_id: int, as_on) -> Report:
    led = b.get_ledger(ledger_id)
    r = Report(f"Outstanding bills: {led['name']} as on {display_date(as_on)}",
               ["Date", "Bill", "Amount", "Pending", "Age (days)"])
    bills, advance = party_bills(b, ledger_id, as_on)
    for x in bills:
        r.rows.append([display_date(x["date"]) if x["date"] else "", x["label"], fmt(x["amount"]),
                       fmt(x["pending"]), "" if x["age"] is None else x["age"]])
    r.rows.append(["", "TOTAL PENDING", "", fmt(sum(x["pending"] for x in bills)), ""])
    if advance:
        r.rows.append(["", "Advance / on account", "", fmt(advance), ""])
    return r


def bank_ledger_check(b: Books, bank_ledger_id: int) -> Report:
    """Staged bank rows not yet posted - quick view of what still needs a ledger."""
    r = Report("Unposted bank transactions", ["Date", "Narration", "Debit", "Credit", "Ledger"])
    for t in b.bank_txns(bank_ledger_id, pending_only=True):
        r.rows.append([display_date(t["date"]), t["narration"], _dr(t["debit"]), _dr(t["credit"]),
                       t["counter_name"] or ""])
    return r


def export_csv(report: Report, path):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:   # utf-8-sig so Excel opens it cleanly
        w = csv.writer(f)
        w.writerow([report.title])
        w.writerow(report.columns)
        w.writerows(report.rows)


# (category, name, parameters it needs, "as on" report: only the To date matters)
REPORT_CATALOG = [
    ("Books", "Day Book", [], False),
    ("Books", "Voucher Register", ["vtype"], False),
    ("Books", "Cash/Bank Book", [], False),
    ("Books", "Ledger Statement", ["ledger"], False),
    ("Books", "Group Summary", ["group"], False),
    ("Statements", "Trial Balance", [], True),
    ("Statements", "Trading Account", [], False),
    ("Statements", "Profit & Loss", [], False),
    ("Statements", "Balance Sheet", [], True),
    ("Statements", "Cash Flow", [], False),
    ("Statements", "Receipts & Payments", [], False),
    ("Statements", "Ratio Analysis", [], False),
    ("Registers", "Sales Register", [], False),
    ("Registers", "Purchase Register", [], False),
    ("GST", "GST Summary", [], False),
    ("GST", "HSN Summary (Sales)", [], False),
    ("GST", "HSN Summary (Purchase)", [], False),
    ("Stock", "Stock Summary", [], True),
    ("Stock", "Stock Ledger", ["item"], False),
    ("Stock", "Item-wise Summary", [], False),
    ("Stock", "Godown-wise Stock", [], True),
    ("Stock", "Batch Summary", [], True),
    ("Stock", "Expiry Report", [], True),
    ("Stock", "Reorder Report", [], True),
    ("Outstanding", "Receivables Ageing", [], True),
    ("Outstanding", "Payables Ageing", [], True),
    ("Books", "Bank Reconciliation", ["ledger"], True),
    ("Outstanding", "Overdue Receivables", [], True),
    ("Outstanding", "Overdue Payables", [], True),
    ("Outstanding", "Outstanding Bills", ["ledger"], True),
    ("GST", "GSTR-2B Reconciliation", [], True),
    ("GST", "GSTR-2B ITC Summary", [], True),
    ("Tax at source", "TDS / TCS Register", [], False),
    ("Tax at source", "TDS / TCS Liability", [], True),
    ("Orders", "Pending Sales Orders", [], True),
    ("Orders", "Pending Purchase Orders", [], True),
    ("Orders", "Order Register", [], False),
    ("Controls", "Cash Limit Exceptions", [], False),
    ("Budgets", "Budget vs Actual", ["budget"], True),
    ("Cost Centres", "Cost Centre Summary", [], False),
    ("Cost Centres", "Cost Centre Breakup", ["cc"], False),
    ("Cost Centres", "Cost Centre Vouchers", ["cc"], False),
]
REPORT_NAMES = [n for _, n, _, _ in REPORT_CATALOG]
# The desktop window has one ledger selector only, so it offers the reports that need nothing more.
DESKTOP_REPORTS = [n for _, n, p, _ in REPORT_CATALOG if set(p) <= {"ledger"}]


def report_catalog():
    return [{"category": c, "name": n, "params": p, "asof": a} for c, n, p, a in REPORT_CATALOG]


def run_report(b: Books, name: str, start: str, end: str, ledger_id=None, group=None, item_id=None, vtype=None, cc_id=None, budget_id=None) -> Report:
    """Run a report by display name. `start`/`end` are ISO dates (end doubles as 'as on')."""
    from . import reports_tally as t
    if name == "Day Book":
        return day_book(b, start, end)
    if name == "Ledger Statement":
        if not ledger_id:
            raise ValueError("Choose a ledger for the Ledger Statement.")
        return ledger_statement(b, int(ledger_id), start, end)
    if name == "Trial Balance":
        return trial_balance(b, end)
    if name == "Profit & Loss":
        return profit_and_loss(b, start, end)
    if name == "Balance Sheet":
        return balance_sheet(b, end)
    if name == "GST Summary":
        return gst_summary(b, start, end)
    if name == "Stock Summary":
        return stock_summary(b, end)
    if name == "Cash Limit Exceptions":
        return cash_exceptions(b, start, end)
    if name == "Budget vs Actual":
        from . import budgets
        if not budget_id:
            raise ValueError("Choose a budget.")
        return budgets.report(b, int(budget_id), end)
    if name.startswith("Cost Centre "):
        from . import costcentres as cc
        if name == "Cost Centre Summary":
            return cc.summary(b, start, end)
        if not cc_id:
            raise ValueError("Choose a cost centre.")
        return (cc.breakup if name.endswith("Breakup") else cc.vouchers)(b, int(cc_id), start, end)
    if name in ("GSTR-2B Reconciliation", "GSTR-2B ITC Summary"):
        from . import gstr2b
        return (gstr2b.reconciliation if name.endswith("Reconciliation") else gstr2b.itc_summary)(b, end[:7])
    if name in ("TDS / TCS Register", "TDS / TCS Liability"):
        from . import tds
        return tds.register(b, start, end) if name.endswith("Register") else tds.liability(b, end)
    if name in ("Pending Sales Orders", "Pending Purchase Orders", "Order Register"):
        from . import orders
        if name == "Order Register":
            return orders.order_register(b, start, end)
        return orders.pending_orders(b, name[8:-1], end)       # "Sales Order" / "Purchase Order"
    if name in ("Godown-wise Stock", "Batch Summary", "Expiry Report", "Reorder Report"):
        from . import inventory
        return {"Godown-wise Stock": inventory.godown_summary, "Batch Summary": inventory.batch_summary,
                "Expiry Report": inventory.expiry_report, "Reorder Report": inventory.reorder_report}[name](b, end)
    if name == "Receivables Ageing":
        return ageing(b, end, True)
    if name == "Payables Ageing":
        return ageing(b, end, False)
    if name == "Bank Reconciliation":
        if not ledger_id:
            raise ValueError("Choose a bank account for the Bank Reconciliation.")
        return bank_reconciliation(b, int(ledger_id), end)
    if name == "Overdue Receivables":
        return overdue(b, end, True)
    if name == "Overdue Payables":
        return overdue(b, end, False)
    if name == "Outstanding Bills":
        if not ledger_id:
            raise ValueError("Choose a customer or supplier ledger for Outstanding Bills.")
        return outstanding_bills(b, int(ledger_id), end)
    if name == "Group Summary":
        return t.group_summary(b, group or "", start, end)
    if name == "Cash/Bank Book":
        return t.cash_bank_book(b, start, end)
    if name == "Voucher Register":
        return t.voucher_register(b, vtype or "", start, end)
    if name == "Sales Register":
        return t.register(b, start, end, purchase=False)
    if name == "Purchase Register":
        return t.register(b, start, end, purchase=True)
    if name == "HSN Summary (Sales)":
        return t.hsn_summary(b, start, end, inward=False)
    if name == "HSN Summary (Purchase)":
        return t.hsn_summary(b, start, end, inward=True)
    if name == "Stock Ledger":
        if not item_id:
            raise ValueError("Choose an item for the Stock Ledger.")
        return t.stock_ledger(b, int(item_id), start, end)
    if name == "Item-wise Summary":
        return t.item_summary(b, start, end)
    if name == "Receipts & Payments":
        return t.receipts_payments(b, start, end)
    if name == "Cash Flow":
        return t.cash_flow(b, start, end)
    if name == "Trading Account":
        return t.trading_account(b, start, end)
    if name == "Ratio Analysis":
        return t.ratio_analysis(b, start, end)
    raise ValueError(f"Unknown report: {name}")
