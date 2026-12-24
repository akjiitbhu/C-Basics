"""The Tally-style report pack: group summary, books, registers, receipts & payments, cash flow, ratios,
trading account, HSN summary, stock ledger, voucher register.

Every report returns a `Report`; cells that can be clicked carry a drill-down link
(`report.link(column, kind, id)`) so a total can be followed down to its ledger and then to the voucher.
"""
from datetime import datetime

from .accounting import Books, display_date
from .money import fmt, fmt_dr_cr
from .reports import Report, _cr, _dr, stock_value

CASH_BANK_GROUPS = ("Cash-in-Hand", "Bank Accounts")
INVESTING_ROOTS = ("Fixed Assets", "Investments")
FINANCING_ROOTS = ("Capital Account", "Loans (Liability)")


# ---------------------------------------------------------------------------------------- helpers
def _groups(b: Books) -> dict:
    return {r["id"]: {"name": r["name"], "parent": r["parent_id"], "nature": r["nature"]}
            for r in b.conn.execute("SELECT id, name, parent_id, nature FROM groups")}


def _root(gmap: dict, gid: int) -> str:
    while gmap[gid]["parent"] is not None:
        gid = gmap[gid]["parent"]
    return gmap[gid]["name"]


def _subtree(gmap: dict, name: str) -> set:
    """Ids of the named group and every group below it."""
    start = [gid for gid, g in gmap.items() if g["name"] == name]
    out = set(start)
    todo = list(start)
    while todo:
        cur = todo.pop()
        for gid, g in gmap.items():
            if g["parent"] == cur and gid not in out:
                out.add(gid)
                todo.append(gid)
    return out


def _ledgers_under(b: Books, gmap: dict, *names) -> list:
    ids = set()
    for n in names:
        ids |= _subtree(gmap, n)
    return [l for l in b.ledgers() if l["group_id"] in ids]


def _movements(b: Books, start: str, end: str) -> dict:
    """{ledger_id: dict(opening, dr, cr, closing)}; opening and closing are signed (Dr positive)."""
    rows = {r["ledger_id"]: r for r in b.conn.execute(
        """SELECT e.ledger_id,
                  SUM(CASE WHEN v.date < :s THEN e.amount ELSE 0 END) AS before,
                  SUM(CASE WHEN v.date BETWEEN :s AND :e AND e.amount > 0 THEN e.amount ELSE 0 END) AS dr,
                  SUM(CASE WHEN v.date BETWEEN :s AND :e AND e.amount < 0 THEN -e.amount ELSE 0 END) AS cr
           FROM entries e JOIN vouchers v ON v.id = e.voucher_id GROUP BY e.ledger_id""", {"s": start, "e": end})}
    out = {}
    for led in b.ledgers():
        r = rows.get(led["id"])
        opening = led["opening"] + (r["before"] if r else 0)
        dr, cr = (r["dr"], r["cr"]) if r else (0, 0)
        out[led["id"]] = {"opening": opening, "dr": dr, "cr": cr, "closing": opening + dr - cr}
    return out


def _month(iso: str) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%B %Y")


def _qty(q: float) -> str:
    return f"{q:g}"


# ---------------------------------------------------------------------------------------- group summary / books
def group_summary(b: Books, group_name: str, start: str, end: str) -> Report:
    """Balances of a group's sub-groups and ledgers for a period. Click a sub-group to go deeper."""
    gmap = _groups(b)
    mov = _movements(b, start, end)
    r = Report(f"Group Summary: {group_name or 'All primary groups'}  {display_date(start)} to {display_date(end)}",
               ["Particulars", "Opening", "Debit", "Credit", "Closing"])
    if group_name:
        gid = next((g for g, v in gmap.items() if v["name"] == group_name), None)
        if gid is None:
            raise ValueError(f"Unknown group: {group_name}")
        child_groups = [g for g, v in gmap.items() if v["parent"] == gid]
        direct = [l for l in b.ledgers() if l["group_id"] == gid]
    else:
        child_groups = [g for g, v in gmap.items() if v["parent"] is None]
        direct = []
    tot = {"opening": 0, "dr": 0, "cr": 0, "closing": 0}

    def add_row(label, m, kind, ident):
        if not (m["opening"] or m["dr"] or m["cr"] or m["closing"]):
            return
        r.rows.append([label, fmt_dr_cr(m["opening"]), fmt(m["dr"]) if m["dr"] else "",
                       fmt(m["cr"]) if m["cr"] else "", fmt_dr_cr(m["closing"])])
        r.link(0, kind, ident)
        for k in tot:
            tot[k] += m[k]

    for g in sorted(child_groups, key=lambda x: gmap[x]["name"]):
        ids = _subtree(gmap, gmap[g]["name"])
        sub = {k: 0 for k in tot}
        for led in b.ledgers():
            if led["group_id"] in ids:
                for k in sub:
                    sub[k] += mov[led["id"]][k]
        add_row(gmap[g]["name"], sub, "group", gmap[g]["name"])
    for led in direct:
        add_row("   " + led["name"], mov[led["id"]], "ledger", led["id"])
    r.rows.append(["TOTAL", fmt_dr_cr(tot["opening"]), fmt(tot["dr"]), fmt(tot["cr"]), fmt_dr_cr(tot["closing"])])
    return r


def cash_bank_book(b: Books, start: str, end: str) -> Report:
    """Cash and bank ledgers with opening, receipts (debits), payments (credits) and closing."""
    gmap = _groups(b)
    mov = _movements(b, start, end)
    r = Report(f"Cash / Bank Book  {display_date(start)} to {display_date(end)}",
               ["Ledger", "Opening", "Receipts (Dr)", "Payments (Cr)", "Closing"])
    tot = {"opening": 0, "dr": 0, "cr": 0, "closing": 0}
    for led in _ledgers_under(b, gmap, *CASH_BANK_GROUPS):
        m = mov[led["id"]]
        r.rows.append([led["name"], fmt_dr_cr(m["opening"]), fmt(m["dr"]) if m["dr"] else "",
                       fmt(m["cr"]) if m["cr"] else "", fmt_dr_cr(m["closing"])])
        r.link(0, "ledger", led["id"])
        for k in tot:
            tot[k] += m[k]
    r.rows.append(["TOTAL", fmt_dr_cr(tot["opening"]), fmt(tot["dr"]), fmt(tot["cr"]), fmt_dr_cr(tot["closing"])])
    return r


def voucher_register(b: Books, vtype: str, start: str, end: str) -> Report:
    if not vtype:
        raise ValueError("Choose a voucher type for the Voucher Register.")
    r = Report(f"Voucher Register: {vtype}  {display_date(start)} to {display_date(end)}",
               ["Date", "Type", "No.", "Particulars", "Amount", "Narration"])
    total = 0
    for v in b.vouchers(start, end, vtype):
        inv = b.conn.execute("SELECT i.total, l.name, i.party_id FROM invoices i JOIN ledgers l ON l.id=i.party_id "
                             "WHERE i.voucher_id=?", (v["id"],)).fetchone()
        entries = b.voucher_entries(v["id"])
        amount = inv["total"] if inv else sum(e["amount"] for e in entries if e["amount"] > 0)
        who = inv["name"] if inv else " / ".join(e["name"] for e in entries)
        r.rows.append([display_date(v["date"]), v["vtype"], v["number"], who, fmt(amount), v["narration"]])
        r.link(0, "voucher", v["id"]); r.link(1, "voucher", v["id"]); r.link(2, "voucher", v["id"])
        if inv:
            r.link(3, "ledger", inv["party_id"])
        total += amount
    r.rows.append(["TOTAL", "", "", "", fmt(total), ""])
    return r


# ---------------------------------------------------------------------------------------- registers
def register(b: Books, start: str, end: str, purchase: bool = False) -> Report:
    """Sales or purchase register, document by document, with monthly totals. Credit/debit notes are negative."""
    kinds = ("Purchase", "Debit Note") if purchase else ("Sales", "Credit Note")
    label = "Purchase" if purchase else "Sales"
    r = Report(f"{label} Register  {display_date(start)} to {display_date(end)}",
               ["Date", "Particulars", "Type", "Doc no.", "GSTIN", "Taxable", "CGST", "SGST", "IGST", "Total"])
    rows = b.conn.execute(
        """SELECT v.id, v.date, v.number, v.ref, i.kind, i.party_id, i.taxable, i.cgst, i.sgst, i.igst, i.total,
                  l.name, l.gstin
           FROM invoices i JOIN vouchers v ON v.id = i.voucher_id JOIN ledgers l ON l.id = i.party_id
           WHERE v.date BETWEEN ? AND ? AND i.kind IN (?, ?) ORDER BY v.date, v.id""", (start, end, *kinds)).fetchall()
    month_tot, grand, current = [0] * 5, [0] * 5, None

    def month_row():
        if current is not None:
            r.rows.append([f"Total {current}", "", "", "", ""] + [fmt(x) for x in month_tot])

    for x in rows:
        m = _month(x["date"])
        if m != current:
            month_row()
            current, month_tot = m, [0] * 5
        sign = -1 if x["kind"] in ("Credit Note", "Debit Note") else 1
        vals = [sign * x[k] for k in ("taxable", "cgst", "sgst", "igst", "total")]
        r.rows.append([display_date(x["date"]), x["name"], x["kind"], x["ref"] or str(x["number"]), x["gstin"] or "Unregistered"]
                      + [fmt(v) for v in vals])
        r.link(0, "voucher", x["id"]); r.link(3, "voucher", x["id"]); r.link(1, "ledger", x["party_id"])
        month_tot = [a + c for a, c in zip(month_tot, vals)]
        grand = [a + c for a, c in zip(grand, vals)]
    month_row()
    r.rows.append(["NET PURCHASES" if purchase else "NET SALES", "", "", "", ""] + [fmt(x) for x in grand])
    return r


def hsn_summary(b: Books, start: str, end: str, inward: bool = False) -> Report:
    """HSN/SAC-wise quantity, taxable value and tax, net of credit/debit notes."""
    from .gst_returns import UQC
    plus, minus = (("Purchase",), ("Debit Note",)) if inward else (("Sales",), ("Credit Note",))
    r = Report(f"HSN Summary ({'Purchase' if inward else 'Sales'})  {display_date(start)} to {display_date(end)}",
               ["HSN/SAC", "Description", "UQC", "Qty", "Taxable", "IGST", "CGST", "SGST", "Total"])
    data = {}
    for x in b.conn.execute(
            """SELECT s.hsn, s.name, s.unit, i.kind, l.qty, l.taxable, l.igst, l.cgst, l.sgst
               FROM invoice_lines l JOIN invoices i ON i.voucher_id = l.voucher_id JOIN vouchers v ON v.id = i.voucher_id
               JOIN stock_items s ON s.id = l.item_id
               WHERE v.date BETWEEN ? AND ? AND i.kind IN (?, ?)""", (start, end, *plus, *minus)):
        sign = -1 if x["kind"] in minus else 1
        d = data.setdefault(x["hsn"] or "", {"desc": x["name"], "unit": x["unit"], "q": 0.0, "t": 0, "i": 0, "c": 0, "s": 0})
        d["q"] += sign * x["qty"]; d["t"] += sign * x["taxable"]
        d["i"] += sign * x["igst"]; d["c"] += sign * x["cgst"]; d["s"] += sign * x["sgst"]
    tot = [0, 0, 0, 0, 0]
    for hsn, d in sorted(data.items()):
        row = [d["t"], d["i"], d["c"], d["s"], d["t"] + d["i"] + d["c"] + d["s"]]
        r.rows.append([hsn or "(no HSN)", d["desc"], UQC.get(d["unit"].strip().lower(), "OTH"), _qty(d["q"])] + [fmt(v) for v in row])
        tot = [a + c for a, c in zip(tot, row)]
    r.rows.append(["TOTAL", "", "", ""] + [fmt(v) for v in tot])
    return r


# ---------------------------------------------------------------------------------------- stock
INWARD = ("Purchase", "Credit Note")        # a sales return brings stock back
OUTWARD = ("Sales", "Debit Note")           # a purchase return sends it out


def stock_ledger(b: Books, item_id: int, start: str, end: str) -> Report:
    item = b.conn.execute("SELECT * FROM stock_items WHERE id=?", (item_id,)).fetchone()
    if not item:
        raise ValueError("Choose an item for the Stock Ledger.")
    r = Report(f"Stock Ledger: {item['name']}  {display_date(start)} to {display_date(end)}",
               ["Date", "Type", "Particulars", "Inward", "Outward", "Balance", "Rate", "Value"])
    # (date, order, row) events from invoices and from stock-journal adjustments, in date order
    events = []
    for x in b.conn.execute(
            """SELECT v.id, v.date, i.kind, i.party_id, l.qty, l.rate, l.taxable, p.name
               FROM invoice_lines l JOIN invoices i ON i.voucher_id = l.voucher_id JOIN vouchers v ON v.id = i.voucher_id
               JOIN ledgers p ON p.id = i.party_id WHERE l.item_id = ? ORDER BY v.date, v.id, l.id""", (item_id,)):
        sign = 1 if x["kind"] in INWARD else -1
        events.append((x["date"], 0, x["id"], x["kind"], x["name"], sign * x["qty"], x["rate"], x["taxable"], x["party_id"]))
    for m in b.conn.execute("SELECT * FROM stock_moves WHERE item_id=? AND kind='Adjustment' ORDER BY date, id", (item_id,)):
        events.append((m["date"], 1, m["id"], "Stock adjustment", m["narration"] or "Adjustment", m["qty"], "", "", None))
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    bal = item["opening_qty"] + sum(e[5] for e in events if e[0] < start)
    r.rows.append(["", "", "Opening balance", "", "", _qty(bal), "", ""])
    inw = out = 0.0
    for date_, order, ident, kind, who, q, rate, value, party in events:
        if not start <= date_ <= end:
            continue
        inw += q if q > 0 else 0
        out += -q if q < 0 else 0
        bal += q
        r.rows.append([display_date(date_), kind, who, _qty(q) if q > 0 else "", _qty(-q) if q < 0 else "", _qty(bal),
                       fmt(rate) if rate != "" else "", fmt(value) if value != "" else ""])
        if order == 0:
            r.link(0, "voucher", ident); r.link(1, "voucher", ident); r.link(2, "ledger", party)
    r.rows.append(["", "", "Closing balance", _qty(inw), _qty(out), _qty(bal), "", ""])
    return r


def item_summary(b: Books, start: str, end: str) -> Report:
    """Quantity and value sold and purchased per item (net of returns)."""
    r = Report(f"Item-wise Summary  {display_date(start)} to {display_date(end)}",
               ["Item", "Unit", "Sold qty", "Sales value", "Purchased qty", "Purchase value"])
    totals = [0, 0]
    for it in b.stock_items():
        d = {"Sales": [0.0, 0], "Credit Note": [0.0, 0], "Purchase": [0.0, 0], "Debit Note": [0.0, 0]}
        for x in b.conn.execute(
                """SELECT i.kind, SUM(l.qty) q, SUM(l.taxable) t FROM invoice_lines l
                   JOIN invoices i ON i.voucher_id = l.voucher_id JOIN vouchers v ON v.id = i.voucher_id
                   WHERE l.item_id = ? AND v.date BETWEEN ? AND ? GROUP BY i.kind""", (it["id"], start, end)):
            d[x["kind"]] = [x["q"], x["t"]]
        sq, sv = d["Sales"][0] - d["Credit Note"][0], d["Sales"][1] - d["Credit Note"][1]
        pq, pv = d["Purchase"][0] - d["Debit Note"][0], d["Purchase"][1] - d["Debit Note"][1]
        if not (sq or sv or pq or pv):
            continue
        r.rows.append([it["name"], it["unit"], _qty(sq), fmt(sv), _qty(pq), fmt(pv)])
        r.link(0, "item", it["id"])
        totals[0] += sv; totals[1] += pv
    r.rows.append(["TOTAL", "", "", fmt(totals[0]), "", fmt(totals[1])])
    return r


# ---------------------------------------------------------------------------------------- cash movements
def _cash_bank_flows(b: Books, gmap: dict, start: str, end: str):
    """(opening, closing, [dict(ledger_id, name, group_id, receipts, payments)]) for all cash and bank ledgers.

    A voucher that only moves money between your own cash/bank accounts is ignored. For every other voucher
    each non-cash/bank line is a receipt (credit) or a payment (debit); together they equal the net movement.
    """
    cb_ids = {l["id"] for l in _ledgers_under(b, gmap, *CASH_BANK_GROUPS)}
    mov = _movements(b, start, end)
    opening = sum(mov[i]["opening"] for i in cb_ids)
    closing = sum(mov[i]["closing"] for i in cb_ids)
    ledgers = {l["id"]: l for l in b.ledgers()}
    flows = {}
    for v in b.vouchers(start, end):
        entries = b.conn.execute("SELECT ledger_id, amount FROM entries WHERE voucher_id=?", (v["id"],)).fetchall()
        if not any(e["ledger_id"] in cb_ids for e in entries):
            continue
        for e in entries:
            if e["ledger_id"] in cb_ids:
                continue
            led = ledgers[e["ledger_id"]]
            f = flows.setdefault(e["ledger_id"], {"ledger_id": e["ledger_id"], "name": led["name"],
                                                  "group_id": led["group_id"], "receipts": 0, "payments": 0})
            if e["amount"] < 0:
                f["receipts"] += -e["amount"]
            else:
                f["payments"] += e["amount"]
    return opening, closing, sorted(flows.values(), key=lambda f: f["name"].lower())


def receipts_payments(b: Books, start: str, end: str) -> Report:
    gmap = _groups(b)
    opening, closing, flows = _cash_bank_flows(b, gmap, start, end)
    r = Report(f"Receipts & Payments (cash and bank)  {display_date(start)} to {display_date(end)}",
               ["Particulars", "Receipts", "Payments"])
    r.rows.append(["Opening balance (cash and bank)", fmt_dr_cr(opening) or "0.00", ""])
    rec = pay = 0
    for f in flows:
        if f["receipts"]:
            r.rows.append([f["name"], fmt(f["receipts"]), ""]); r.link(0, "ledger", f["ledger_id"])
            rec += f["receipts"]
    for f in flows:
        if f["payments"]:
            r.rows.append([f["name"], "", fmt(f["payments"])]); r.link(0, "ledger", f["ledger_id"])
            pay += f["payments"]
    r.rows.append(["Closing balance (cash and bank)", "", fmt_dr_cr(closing) or "0.00"])
    r.rows.append(["TOTAL", fmt(opening + rec), fmt(pay + closing)])
    return r


def cash_flow(b: Books, start: str, end: str) -> Report:
    """Direct-method cash flow: movements of cash and bank, grouped into operating, investing and financing."""
    gmap = _groups(b)
    opening, closing, flows = _cash_bank_flows(b, gmap, start, end)
    r = Report(f"Cash Flow Statement  {display_date(start)} to {display_date(end)}", ["Particulars", "Amount"])
    r.rows.append(["Opening cash and bank balance", fmt_dr_cr(opening) or "0.00"])
    sections = {"Operating": {}, "Investing": {}, "Financing": {}}
    for f in flows:
        root = _root(gmap, f["group_id"])
        sec = "Investing" if root in INVESTING_ROOTS else "Financing" if root in FINANCING_ROOTS else "Operating"
        g = gmap[f["group_id"]]["name"]
        sections[sec][g] = sections[sec].get(g, 0) + f["receipts"] - f["payments"]
    net = 0
    for sec, items in sections.items():
        r.rows.append([f"{sec.upper()} ACTIVITIES", ""])
        sub = 0
        for g, amt in sorted(items.items()):
            r.rows.append([f"   {g}", fmt(amt)]); r.link(0, "group", g)
            sub += amt
        r.rows.append([f"Net cash from {sec.lower()} activities", fmt(sub)])
        net += sub
    r.rows.append(["NET INCREASE / (DECREASE) IN CASH AND BANK", fmt(net)])
    r.rows.append(["Closing cash and bank balance", fmt_dr_cr(closing) or "0.00"])
    return r


# ---------------------------------------------------------------------------------------- statements
def _period_total(b: Books, ledgers: list, bal: dict) -> int:
    return sum(bal.get(l["id"], 0) for l in ledgers)


def trading_account(b: Books, start: str, end: str) -> Report:
    """Sales and direct incomes against opening stock, purchases and direct expenses: the gross profit."""
    from datetime import date, timedelta
    gmap = _groups(b)
    bal = b.balances(upto=end, start=start, with_opening=False)
    open_stock = stock_value(b, (date.fromisoformat(start) - timedelta(days=1)).isoformat())
    close_stock = stock_value(b, end)
    r = Report(f"Trading Account  {display_date(start)} to {display_date(end)}", ["Particulars", "Amount"])
    income = expense = 0
    r.rows.append(["INCOME", ""])
    for led in _ledgers_under(b, gmap, "Sales Accounts", "Direct Incomes"):
        amt = -bal.get(led["id"], 0)
        if amt:
            r.rows.append([f"   {led['name']}", fmt(amt)]); r.link(0, "ledger", led["id"])
            income += amt
    if close_stock:
        r.rows.append(["   Closing Stock", fmt(close_stock)])
        income += close_stock
    r.rows.append(["Total Income", fmt(income)])
    r.rows.append(["EXPENSES", ""])
    if open_stock:
        r.rows.append(["   Opening Stock", fmt(open_stock)])
        expense += open_stock
    for led in _ledgers_under(b, gmap, "Purchase Accounts", "Direct Expenses"):
        amt = bal.get(led["id"], 0)
        if amt:
            r.rows.append([f"   {led['name']}", fmt(amt)]); r.link(0, "ledger", led["id"])
            expense += amt
    r.rows.append(["Total Expenses", fmt(expense)])
    gp = income - expense
    r.rows.append(["GROSS PROFIT" if gp >= 0 else "GROSS LOSS", fmt(abs(gp))])
    return r


def ratio_analysis(b: Books, start: str, end: str) -> Report:
    from datetime import date, timedelta
    gmap = _groups(b)
    as_on = b.balances(upto=end)
    period = b.balances(upto=end, start=start, with_opening=False)
    close_stock = stock_value(b, end)
    open_stock = stock_value(b, (date.fromisoformat(start) - timedelta(days=1)).isoformat())
    group_total = lambda bal, *names: _period_total(b, _ledgers_under(b, gmap, *names), bal)

    current_assets = group_total(as_on, "Current Assets") + close_stock
    current_liab = -group_total(as_on, "Current Liabilities")
    sales = -group_total(period, "Sales Accounts")
    direct_in = -group_total(period, "Direct Incomes")
    purchases = group_total(period, "Purchase Accounts")
    direct_ex = group_total(period, "Direct Expenses")
    gross = sales + direct_in + close_stock - (purchases + direct_ex + open_stock)
    nominal = -sum(period.get(l["id"], 0) for l in b.ledgers() if l["nature"] in ("Income", "Expense"))
    net = nominal + close_stock - open_stock
    nominal_all = -sum(as_on.get(l["id"], 0) for l in b.ledgers() if l["nature"] in ("Income", "Expense"))
    profit_to_date = nominal_all + close_stock - stock_value(b, "1900-01-01")
    debt = -group_total(as_on, "Loans (Liability)")
    equity = -group_total(as_on, "Capital Account") + profit_to_date

    ratio = lambda a, c: "n/a" if not c else f"{a / c:.2f} : 1"
    pct = lambda a, c: "n/a" if not c else f"{a * 100 / c:.2f} %"
    r = Report(f"Ratio Analysis  {display_date(start)} to {display_date(end)}", ["Ratio", "Value", "How it is worked out"])
    r.rows += [
        ["Working capital", fmt(current_assets - current_liab), f"Current assets {fmt(current_assets)} - current liabilities {fmt(current_liab)}"],
        ["Current ratio", ratio(current_assets, current_liab), "Current assets / current liabilities"],
        ["Quick ratio", ratio(current_assets - close_stock, current_liab), "(Current assets - closing stock) / current liabilities"],
        ["Gross profit %", pct(gross, sales), f"Gross profit {fmt(gross)} / net sales {fmt(sales)}"],
        ["Net profit %", pct(net, sales), f"Net profit {fmt(net)} / net sales {fmt(sales)}"],
        ["Debt : equity", ratio(debt, equity), f"Loans {fmt(debt)} / (capital + profit) {fmt(equity)}"],
    ]
    return r
