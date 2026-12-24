"""Inventory depth: godowns (locations), batches with expiry, stock transfers and adjustments, reorder levels.

Quantities are worked out from events, never stored as running totals, so an edited or deleted invoice or
journal always leaves the figures right:

    opening stock (item total, minus what is opening in other godowns, sits in the Main Location)
  + purchases and sales returns (credit notes)      - sales and purchase returns (debit notes)
  + stock journal: transfers move quantity between godowns, adjustments add or remove it
"""
from collections import defaultdict
from datetime import date, timedelta

from .accounting import Books, display_date, parse_date
from .money import fmt
from .reports import Report

MAIN = "Main Location"
INWARD = ("Purchase", "Credit Note")


def main_godown(b: Books) -> int:
    return b.conn.execute("SELECT id FROM godowns WHERE name=?", (MAIN,)).fetchone()[0]


def godown_balances(b: Books, as_on, exclude_voucher=None):
    """{(item_id, godown_id): qty} on a date (inclusive). `exclude_voucher` leaves one invoice out (used when editing it)."""
    iso = as_on                                                       # callers pass ISO dates
    main = main_godown(b)
    bal = defaultdict(float)
    elsewhere = defaultdict(float)
    for r in b.conn.execute("SELECT item_id, godown_id, qty FROM opening_godown"):
        bal[(r["item_id"], r["godown_id"])] += r["qty"]
        elsewhere[r["item_id"]] += r["qty"]
    for it in b.conn.execute("SELECT id, opening_qty FROM stock_items WHERE is_service=0"):
        bal[(it["id"], main)] += it["opening_qty"] - elsewhere[it["id"]]
    for x in b.conn.execute(
            """SELECT l.item_id, COALESCE(l.godown_id, ?) AS g, l.qty, i.kind FROM invoice_lines l
               JOIN invoices i ON i.voucher_id=l.voucher_id JOIN vouchers v ON v.id=i.voucher_id
               WHERE v.date <= ? AND (? IS NULL OR v.id <> ?)""", (main, iso, exclude_voucher, exclude_voucher)):
        bal[(x["item_id"], x["g"])] += x["qty"] if x["kind"] in INWARD else -x["qty"]
    for m in b.conn.execute("SELECT * FROM stock_moves WHERE date <= ?", (iso,)):
        if m["kind"] == "Transfer":
            bal[(m["item_id"], m["godown_id"])] -= m["qty"]
            bal[(m["item_id"], m["to_godown_id"])] += m["qty"]
        else:
            bal[(m["item_id"], m["godown_id"])] += m["qty"]          # adjustments carry their sign
    return dict(bal)


def batch_balances(b: Books, as_on, exclude_voucher=None):
    """{(item_id, batch_no): [qty, expiry_iso_or_'']} on a date."""
    iso = as_on
    out = defaultdict(lambda: [0.0, ""])
    for r in b.conn.execute("SELECT item_id, batch_no, expiry, qty FROM batch_opening"):
        e = out[(r["item_id"], r["batch_no"])]
        e[0] += r["qty"]; e[1] = e[1] or r["expiry"]
    for x in b.conn.execute(
            """SELECT l.item_id, l.batch_no, l.expiry, l.qty, i.kind FROM invoice_lines l
               JOIN invoices i ON i.voucher_id=l.voucher_id JOIN vouchers v ON v.id=i.voucher_id
               WHERE l.batch_no <> '' AND v.date <= ? AND (? IS NULL OR v.id <> ?) ORDER BY v.date, v.id""",
            (iso, exclude_voucher, exclude_voucher)):
        e = out[(x["item_id"], x["batch_no"])]
        e[0] += x["qty"] if x["kind"] in INWARD else -x["qty"]
        e[1] = e[1] or x["expiry"]
    for m in b.conn.execute("SELECT item_id, batch_no, qty FROM stock_moves WHERE kind='Adjustment' AND batch_no<>'' AND date <= ?", (iso,)):
        out[(m["item_id"], m["batch_no"])][0] += m["qty"]
    return {k: v for k, v in out.items()}


def check_outflow(b: Books, outflows, iso, exclude_voucher=None):
    """Raise when the company blocks negative stock and an outflow would take a godown or batch below zero.

    outflows: [(item_id, godown_id, batch_no, qty)]. Does nothing unless the 'stock_check' setting is 'block'.
    """
    if b.setting("stock_check") != "block" or not outflows:
        return
    gb = godown_balances(b, iso, exclude_voucher)
    bb = batch_balances(b, iso, exclude_voucher)
    need_g, need_b = defaultdict(float), defaultdict(float)
    for item, godown, batch, qty in outflows:
        need_g[(item, godown)] += qty
        if batch:
            need_b[(item, batch)] += qty
    for (item, godown), q in need_g.items():
        have = gb.get((item, godown), 0)
        if q > have + 1e-9:
            name = b.conn.execute("SELECT name FROM stock_items WHERE id=?", (item,)).fetchone()["name"]
            place = b.conn.execute("SELECT name FROM godowns WHERE id=?", (godown,)).fetchone()["name"]
            raise ValueError(f"Not enough stock: {name} has {have:g} in {place} on {display_date(iso)}, but {q:g} is needed.")
    for (item, batch), q in need_b.items():
        have = bb.get((item, batch), [0.0, ""])[0]
        if q > have + 1e-9:
            name = b.conn.execute("SELECT name FROM stock_items WHERE id=?", (item,)).fetchone()["name"]
            raise ValueError(f"Not enough stock: batch {batch} of {name} has {have:g} on {display_date(iso)}, but {q:g} is needed.")


# ---------------------------------------------------------------------------------------------- reports
def _q(x):
    return f"{x:g}"


def godown_summary(b: Books, as_on) -> Report:
    iso = parse_date(as_on)
    gods = b.conn.execute("SELECT id, name FROM godowns ORDER BY (name <> ?), name", (MAIN,)).fetchall()
    bal = godown_balances(b, iso)
    r = Report(f"Godown-wise Stock as on {display_date(iso)}", ["Item", "Unit"] + [g["name"] for g in gods] + ["Total"])
    tot = [0.0] * (len(gods) + 1)
    for it in b.stock_items():
        if it["is_service"]:
            continue
        vals = [bal.get((it["id"], g["id"]), 0) for g in gods]
        if not any(vals):
            continue
        r.rows.append([it["name"], it["unit"]] + [_q(v) for v in vals] + [_q(sum(vals))])
        r.link(0, "item", it["id"])
        if any(v < 0 for v in vals):
            r.mark_red([2 + i for i, v in enumerate(vals) if v < 0])
        for i, v in enumerate(vals + [sum(vals)]):
            tot[i] += v
    r.rows.append(["TOTAL", ""] + [_q(v) for v in tot])
    return r


def _batch_rows(b: Books, as_on, within=None):
    iso = parse_date(as_on)
    today = date.fromisoformat(iso)
    names = {i["id"]: i for i in b.stock_items()}
    rows = []
    for (item, batch), (qty, expiry) in batch_balances(b, iso).items():
        if abs(qty) < 1e-9:
            continue
        days = (date.fromisoformat(expiry) - today).days if expiry else None
        if within is not None and (days is None or days > within):
            continue
        rows.append((names[item], batch, expiry, qty, days))
    rows.sort(key=lambda t: (t[2] == "", t[2], t[0]["name"], t[1]))
    return rows


def _batch_report(b, title, rows):
    r = Report(title, ["Item", "Batch", "Expiry", "Qty", "Days to expiry"])
    for it, batch, expiry, qty, days in rows:
        r.rows.append([it["name"], batch, display_date(expiry) if expiry else "", _q(qty), "" if days is None else str(days)])
        r.link(0, "item", it["id"])
        if days is not None and days < 0:
            r.mark_red([2, 4])
    return r


def batch_summary(b: Books, as_on) -> Report:
    return _batch_report(b, f"Batch Summary as on {display_date(parse_date(as_on))}", _batch_rows(b, as_on))


def expiry_report(b: Books, as_on, within=90) -> Report:
    """Batches already expired or expiring in the next `within` days, earliest first."""
    return _batch_report(b, f"Expiry Report (expired or within {within} days) as on {display_date(parse_date(as_on))}",
                         _batch_rows(b, as_on, within))


def reorder_report(b: Books, as_on) -> Report:
    from .reports import stock_positions
    r = Report(f"Reorder Report as on {display_date(parse_date(as_on))}",
               ["Item", "Unit", "Closing Qty", "Reorder level", "Shortfall"])
    for it, _in, _out, close, _avg, _val in stock_positions(b, parse_date(as_on)):
        level = it["reorder_level"]
        if level > 0 and close <= level:
            r.rows.append([it["name"], it["unit"], _q(close), _q(level), _q(level - close)])
            r.link(0, "item", it["id"])
            if close <= 0:
                r.mark_red([2])
    return r
