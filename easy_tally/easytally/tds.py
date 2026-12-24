"""TDS (tax deducted at source, on purchases) and TCS (tax collected at source, on sales).

A *section* says what to charge: a rate (with PAN and without), an annual and/or single-bill threshold and the
basis. Sections are data, not code: rates and thresholds change from time to time, so the starting list below is
editable under Admin > TDS / TCS sections. Check the figures with your tax adviser before relying on them.

How it is applied
  * A Purchase invoice with a TDS section deducts tax from what you owe the supplier:
        Dr Purchase / Input GST      Cr Supplier (net of TDS)      Cr TDS Payable - <section>
  * A Sales invoice with a TCS section adds tax to what the customer owes you:
        Dr Customer (incl. TCS)      Cr Sales / Output GST         Cr TCS Payable - <section>
  * Paying the tax to the government is an ordinary Payment voucher: Dr TDS Payable, Cr Bank.
  * Thresholds are counted per party, per section, per financial year. Once the annual threshold is crossed the
    tax is deducted on the whole of the year's amount so far (catching up on earlier bills); for sections marked
    "on excess" only the part above the threshold is taxed. The tax is rounded to the nearest rupee.
  * With no PAN on the party (neither entered nor inside its GSTIN) the higher no-PAN rate is used and the register
    flags it in red.
"""
import re
from datetime import date, timedelta

from .accounting import Books, display_date, fy_start, parse_date, to_paise
from .money import fmt
from .reports import Report

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")

# kind, code, name, rate %, rate with no PAN %, single-bill threshold Rs, annual threshold Rs, on total, on excess
SEED = [
    ("TDS", "194C-Ind", "Contractors: individual / HUF", 1, 20, 30000, 100000, 0, 0),
    ("TDS", "194C-Oth", "Contractors: others", 2, 20, 30000, 100000, 0, 0),
    ("TDS", "194J-Prof", "Professional fees", 10, 20, 0, 50000, 0, 0),
    ("TDS", "194J-Tech", "Technical services / call centre", 2, 20, 0, 50000, 0, 0),
    ("TDS", "194H", "Commission or brokerage", 2, 20, 0, 20000, 0, 0),
    ("TDS", "194I-Mach", "Rent: plant and machinery", 2, 20, 0, 600000, 0, 0),
    ("TDS", "194I-Land", "Rent: land, building, furniture", 10, 20, 0, 600000, 0, 0),
    ("TDS", "194A", "Interest (other than on securities)", 10, 20, 0, 10000, 0, 0),
    ("TDS", "194Q", "Purchase of goods (above the annual limit)", 0.1, 5, 0, 5000000, 0, 1),
    ("TCS", "206C-Scrap", "Sale of scrap", 1, 5, 0, 0, 0, 0),
]


def seed(conn):
    """Add the starting sections to a company file that has none of them (never overwrites an edited one)."""
    for kind, code, name, rate, nopan, single, annual, on_total, excess in SEED:
        conn.execute("INSERT OR IGNORE INTO tax_sections(kind, code, name, rate, rate_nopan, th_single, th_annual,"
                     " on_total, on_excess) VALUES (?,?,?,?,?,?,?,?,?)",
                     (kind, code, name, rate, nopan, single * 100, annual * 100, on_total, excess))


def clean_pan(value) -> str:
    pan = (value or "").strip().upper()
    if pan and not PAN_RE.match(pan):
        raise ValueError("PAN must look like ABCDE1234F (5 letters, 4 digits, 1 letter)")
    return pan


def party_pan(ledger) -> str:
    """The PAN on the ledger, or the one inside its GSTIN (characters 3 to 12)."""
    if ledger["pan"]:
        return ledger["pan"]
    g = (ledger["gstin"] or "").upper()
    return g[2:12] if len(g) == 15 and PAN_RE.match(g[2:12]) else ""


# ---------------------------------------------------------------------------------------------- sections
def sections(b: Books, kind=None, active_only=False):
    q = "SELECT * FROM tax_sections WHERE (? IS NULL OR kind=?)" + (" AND active=1" if active_only else "") + " ORDER BY kind, code"
    return b.conn.execute(q, (kind, kind)).fetchall()


def _check_section(code, name, kind, rate, rate_nopan, th_single, th_annual):
    code, name = (code or "").strip(), (name or "").strip()
    if not code or not name:
        raise ValueError("A section needs a code and a name")
    if kind not in ("TDS", "TCS"):
        raise ValueError("Type must be TDS or TCS")
    try:
        rate, rate_nopan = float(rate), float(rate_nopan if rate_nopan not in (None, "") else rate)
    except (TypeError, ValueError):
        raise ValueError("Rates must be numbers")
    if not 0 < rate <= 100 or not 0 < rate_nopan <= 100:
        raise ValueError("Rates must be between 0 and 100")
    if rate_nopan < rate:
        raise ValueError("The rate without PAN cannot be lower than the normal rate")
    single, annual = to_paise(th_single or "0"), to_paise(th_annual or "0")
    if single < 0 or annual < 0:
        raise ValueError("Thresholds cannot be negative")
    return code, name, rate, rate_nopan, single, annual


def save_section(b: Books, kind, code, name, rate, rate_nopan=None, th_single="0", th_annual="0", on_total=False,
                 on_excess=False, active=True, section_id=None) -> int:
    code, name, rate, rate_nopan, single, annual = _check_section(code, name, kind, rate, rate_nopan, th_single, th_annual)
    if on_excess and not annual:
        raise ValueError('"On excess" needs an annual threshold')
    args = (kind, code, name, rate, rate_nopan, single, annual, int(bool(on_total)), int(bool(on_excess)), int(bool(active)))
    try:
        if section_id:
            old = b.conn.execute("SELECT kind FROM tax_sections WHERE id=?", (section_id,)).fetchone()
            if not old:
                raise ValueError("Section not found")
            if old["kind"] != kind and b.conn.execute("SELECT 1 FROM invoice_tds WHERE section_id=?", (section_id,)).fetchone():
                raise ValueError("This section has been used; its type cannot be changed")
            b.conn.execute("UPDATE tax_sections SET kind=?, code=?, name=?, rate=?, rate_nopan=?, th_single=?, th_annual=?,"
                           " on_total=?, on_excess=?, active=? WHERE id=?", args + (section_id,))
        else:
            section_id = b.conn.execute(
                "INSERT INTO tax_sections(kind, code, name, rate, rate_nopan, th_single, th_annual, on_total, on_excess, active)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)", args).lastrowid
    except Exception as e:
        b.conn.rollback()
        if "UNIQUE" in str(e):
            raise ValueError(f"Section code '{code}' already exists")
        raise
    b.conn.commit()
    return section_id


def delete_section(b: Books, section_id):
    if b.conn.execute("SELECT 1 FROM invoice_tds WHERE section_id=?", (section_id,)).fetchone():
        raise ValueError("This section has been used on invoices. Untick Active instead of deleting it.")
    b.conn.execute("UPDATE ledgers SET tax_section_id=NULL WHERE tax_section_id=?", (section_id,))
    b.conn.execute("DELETE FROM tax_sections WHERE id=?", (section_id,))
    b.conn.commit()


def payable_ledger(b: Books, section) -> int:
    """'TDS Payable - 194C-Oth', created under Duties & Taxes the first time the section is used."""
    name = f"{section['kind']} Payable - {section['code']}"
    row = b.conn.execute("SELECT id FROM ledgers WHERE name=?", (name,)).fetchone()
    if row:
        return row["id"]
    return b.conn.execute("INSERT INTO ledgers(name, group_id) VALUES (?,?)", (name, b.group_id("Duties & Taxes"))).lastrowid


# ---------------------------------------------------------------------------------------------- calculation
def fy_bounds(iso):
    start = fy_start(date.fromisoformat(iso))
    s = date.fromisoformat(start)
    return start, date(s.year + 1, 4, 1).isoformat()          # [start, next start)


def compute(b: Books, invoice_kind, party_id, section_id, taxable, total, iso, exclude_voucher=None):
    """Tax to deduct (Purchase) or collect (Sales) on one invoice. Returns a dict, or None when nothing is chargeable."""
    sec = b.conn.execute("SELECT * FROM tax_sections WHERE id=?", (section_id,)).fetchone()
    if not sec:
        raise ValueError("Unknown TDS / TCS section")
    if not sec["active"]:
        raise ValueError(f"Section {sec['code']} is switched off")
    want = {"Purchase": "TDS", "Sales": "TCS"}.get(invoice_kind)
    if want is None:
        raise ValueError("TDS applies to purchase invoices and TCS to sales invoices")
    if sec["kind"] != want:
        raise ValueError(f"{sec['code']} is a {sec['kind']} section; use a {want} section on a {invoice_kind} invoice")
    party = b.get_ledger(party_id)
    pan = party_pan(party)
    gross = total if sec["on_total"] else taxable
    start, end = fy_bounds(iso)
    prior = b.conn.execute(
        """SELECT COALESCE(SUM(t.gross),0) AS gross, COALESCE(SUM(t.base),0) AS base FROM invoice_tds t
           JOIN invoices i ON i.voucher_id=t.voucher_id JOIN vouchers v ON v.id=i.voucher_id
           WHERE i.party_id=? AND t.section_id=? AND v.date>=? AND v.date<? AND v.date<=? AND (? IS NULL OR v.id<>?)""",
        (party_id, section_id, start, end, iso, exclude_voucher, exclude_voucher)).fetchone()
    cum = prior["gross"] + gross
    single, annual = sec["th_single"], sec["th_annual"]
    if sec["on_excess"]:
        chargeable = max(cum - annual, 0)
    elif not single and not annual:
        chargeable = cum
    elif annual and cum > annual:
        chargeable = cum                                            # threshold crossed: tax on the whole year so far
    elif single and gross > single:
        chargeable = prior["base"] + gross                          # this bill alone is over the single-bill limit
    else:
        chargeable = 0
    base = max(chargeable - prior["base"], 0)
    rate = sec["rate"] if pan else sec["rate_nopan"]
    amount = int(round(base * rate / 100.0 / 100.0)) * 100          # whole rupees
    return {"section_id": sec["id"], "kind": sec["kind"], "code": sec["code"], "gross": gross, "base": base, "rate": rate,
            "amount": amount, "pan": pan, "pan_missing": not pan}


# ---------------------------------------------------------------------------------------------- reports
def deposit_due(kind, iso):
    """7th of the following month (TDS deducted in March: 30 April)."""
    d = date.fromisoformat(iso)
    if kind == "TDS" and d.month == 3:
        return date(d.year, 4, 30).isoformat()
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(y, m, 7).isoformat()


def _deductions(b, start=None, end=None):
    return b.conn.execute(
        """SELECT t.*, v.date, v.number, v.ref, i.party_id, i.kind AS inv_kind, p.name AS party, p.pan AS ledger_pan, p.gstin,
                  s.code, s.name AS section, s.kind AS tkind
           FROM invoice_tds t JOIN invoices i ON i.voucher_id=t.voucher_id JOIN vouchers v ON v.id=i.voucher_id
           JOIN ledgers p ON p.id=i.party_id JOIN tax_sections s ON s.id=t.section_id
           WHERE (? IS NULL OR v.date>=?) AND (? IS NULL OR v.date<=?) ORDER BY v.date, v.id""",
        (start, start, end, end)).fetchall()


def register(b: Books, start, end) -> Report:
    """Every deduction / collection in the period: the data you need for the quarterly TDS statement (Form 26Q)."""
    r = Report(f"TDS / TCS Register  {display_date(start)} to {display_date(end)}",
               ["Date", "Invoice", "Party", "PAN", "Section", "Type", "Amount", "Rate %", "Tax", "Deposit by"])
    tot = 0
    for t in _deductions(b, start, end):
        pan = t["ledger_pan"] or (t["gstin"][2:12] if len(t["gstin"] or "") == 15 else "")
        r.rows.append([display_date(t["date"]), t["ref"] or f"{t['inv_kind']} {t['number']}", t["party"], pan or "MISSING",
                       t["code"], t["tkind"], fmt(t["base"]), f"{t['rate']:g}", fmt(t["amount"]),
                       display_date(deposit_due(t["tkind"], t["date"]))])
        r.link(0, "voucher", t["voucher_id"]); r.link(2, "ledger", t["party_id"])
        if not pan:
            r.mark_red([3])
        tot += t["amount"]
    r.rows.append(["TOTAL", "", "", "", "", "", "", "", fmt(tot), ""])
    return r


def liability(b: Books, as_on) -> Report:
    """Tax deducted / collected month by month against what has been paid to the government (Dr to the payable ledger).

    Deposits are matched to the oldest month first. A month still unpaid after its due date shows in red.
    """
    r = Report(f"TDS / TCS Liability as on {display_date(as_on)}",
               ["Section", "Month", "Deducted / collected", "Deposited", "Balance", "Deposit by"])
    secs = {s["id"]: s for s in sections(b)}
    months = {}
    for t in _deductions(b, None, as_on):
        months.setdefault(t["section_id"], {}).setdefault(t["date"][:7], 0)
        months[t["section_id"]][t["date"][:7]] += t["amount"]
    for sid, by_month in sorted(months.items(), key=lambda kv: secs[kv[0]]["code"]):
        sec = secs[sid]
        led = b.conn.execute("SELECT id FROM ledgers WHERE name=?", (f"{sec['kind']} Payable - {sec['code']}",)).fetchone()
        paid = 0
        if led:
            paid = b.conn.execute(
                "SELECT COALESCE(SUM(e.amount),0) FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
                "WHERE e.ledger_id=? AND e.amount>0 AND v.date<=?", (led["id"], as_on)).fetchone()[0]
        for month, amount in sorted(by_month.items()):
            use = min(paid, amount)
            paid -= use
            due = deposit_due(sec["kind"], month + "-01")
            r.rows.append([f"{sec['code']} ({sec['kind']})", month[5:] + "-" + month[:4], fmt(amount), fmt(use) if use else "",
                           fmt(amount - use) if amount - use else "", display_date(due)])
            if amount - use and due < as_on:
                r.mark_red([4, 5])
    return r
