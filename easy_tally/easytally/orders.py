"""Orders: Sales Orders and Purchase Orders, with Delivery Notes and Receipt Notes against them.

These documents do not post to the books. They record what a customer has ordered from you (or what you have ordered
from a supplier) and track how much is still pending:

    ordered   - what the order says
    delivered - quantity on Delivery Notes (sales) / Receipt Notes (purchases) against the order
    invoiced  - quantity on Sales / Purchase invoices raised from the order
    pending   - ordered less invoiced (the amount still to bill), and ordered less delivered (still to ship / receive)

Stock and accounts move only when the invoice is posted, exactly as before; a Delivery or Receipt Note is the
physical record. An invoice raised from an order carries its order_id so the order's progress follows automatically.
"""
from .accounting import Books, display_date, parse_date, to_paise
from .money import fmt
from .reports import Report

KINDS = {"Sales Order": ("SO", "Sundry Debtors", "Delivery Note", "Sales"),
         "Purchase Order": ("PO", "Sundry Creditors", "Receipt Note", "Purchase")}
NOTE_PREFIX = {"Delivery Note": "DN", "Receipt Note": "RN"}


def order_no(kind, number):
    return f"{KINDS[kind][0]}-{number:04d}"


def _order(b: Books, order_id):
    row = b.conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        raise ValueError("Order not found")
    return row


def _clean_lines(b: Books, lines, priced=True):
    out, seen = [], set()
    for l in lines or []:
        item = b.conn.execute("SELECT * FROM stock_items WHERE id=?", (l.get("item_id"),)).fetchone()
        if not item:
            raise ValueError("Choose an item on every line")
        try:
            qty = float(l.get("qty"))
        except (TypeError, ValueError):
            raise ValueError(f"Enter a quantity for {item['name']}")
        if qty <= 0:
            raise ValueError(f"Quantity for {item['name']} must be greater than zero")
        if item["id"] in seen:
            raise ValueError(f"{item['name']} is on the document twice; combine the quantities")
        seen.add(item["id"])
        row = {"item_id": item["id"], "qty": qty}
        if priced:
            rate = to_paise(l.get("rate") or "0")
            if rate < 0:
                raise ValueError("Rate cannot be negative")
            try:
                dp = float(l.get("disc_pct") or 0)
            except (TypeError, ValueError):
                raise ValueError("Discount % must be a number")
            if not 0 <= dp <= 100:
                raise ValueError("Discount % must be between 0 and 100")
            row.update(rate=rate, disc_pct=dp)
        out.append(row)
    if not out:
        raise ValueError("Add at least one item")
    return out


def _party(b: Books, kind, party_id):
    p = b.conn.execute("SELECT l.id, l.name, g.name AS grp FROM ledgers l JOIN groups g ON g.id=l.group_id WHERE l.id=?",
                       (party_id,)).fetchone()
    if not p or p["grp"] != KINDS[kind][1]:
        raise ValueError(f"A {kind} needs a party from {KINDS[kind][1]}")
    return p


def _write_lines(b, order_id, lines):
    b.conn.execute("DELETE FROM order_lines WHERE order_id=?", (order_id,))
    b.conn.executemany("INSERT INTO order_lines(order_id, item_id, qty, rate, disc_pct) VALUES (?,?,?,?,?)",
                       [(order_id, l["item_id"], l["qty"], l["rate"], l["disc_pct"]) for l in lines])


def add_order(b: Books, kind, vdate, party_id, lines, due_date="", narration="", ref="") -> int:
    if kind not in KINDS:
        raise ValueError("Order type must be Sales Order or Purchase Order")
    iso = parse_date(vdate)
    _party(b, kind, party_id)
    clean = _clean_lines(b, lines)
    due = parse_date(due_date) if due_date else ""
    if due and due < iso:
        raise ValueError("The due date cannot be before the order date")
    number = b.conn.execute("SELECT COALESCE(MAX(number),0)+1 FROM orders WHERE kind=?", (kind,)).fetchone()[0]
    try:
        cur = b.conn.execute("INSERT INTO orders(kind, number, date, party_id, due_date, narration, ref) VALUES (?,?,?,?,?,?,?)",
                             (kind, number, iso, party_id, due, (narration or "").strip(), (ref or "").strip()))
        _write_lines(b, cur.lastrowid, clean)
        b.conn.commit()
    except Exception:
        b.conn.rollback()
        raise
    return cur.lastrowid


def update_order(b: Books, order_id, vdate, party_id, lines, due_date="", narration="", ref=""):
    o = _order(b, order_id)
    iso = parse_date(vdate)
    _party(b, o["kind"], party_id)
    if party_id != o["party_id"] and b.conn.execute("SELECT 1 FROM invoices WHERE order_id=?", (order_id,)).fetchone():
        raise ValueError("Invoices have been raised from this order; the party cannot be changed")
    clean = _clean_lines(b, lines)
    due = parse_date(due_date) if due_date else ""
    if due and due < iso:
        raise ValueError("The due date cannot be before the order date")
    try:
        b.conn.execute("UPDATE orders SET date=?, party_id=?, due_date=?, narration=?, ref=? WHERE id=?",
                       (iso, party_id, due, (narration or "").strip(), (ref or "").strip(), order_id))
        _write_lines(b, order_id, clean)
        b.conn.commit()
    except Exception:
        b.conn.rollback()
        raise


def delete_order(b: Books, order_id):
    _order(b, order_id)
    if b.conn.execute("SELECT 1 FROM invoices WHERE order_id=?", (order_id,)).fetchone():
        raise ValueError("Invoices have been raised from this order. Delete them first, or close the order instead.")
    b.conn.execute("DELETE FROM orders WHERE id=?", (order_id,))      # lines and notes go with it
    b.conn.commit()


def set_closed(b: Books, order_id, closed=True):
    """Close (cancel the balance of) an order, or reopen it."""
    _order(b, order_id)
    b.conn.execute("UPDATE orders SET closed=? WHERE id=?", (int(bool(closed)), order_id))
    b.conn.commit()


def progress(b: Books, order_id):
    """Per-line ordered / delivered / invoiced / pending quantities, keyed for display."""
    out = []
    for l in b.conn.execute(
            """SELECT ol.*, i.name, i.unit, i.is_service,
                 COALESCE((SELECT SUM(nl.qty) FROM note_lines nl JOIN order_notes n ON n.id=nl.note_id
                           WHERE n.order_id=ol.order_id AND nl.item_id=ol.item_id), 0) AS delivered,
                 COALESCE((SELECT SUM(il.qty) FROM invoice_lines il JOIN invoices iv ON iv.voucher_id=il.voucher_id
                           WHERE iv.order_id=ol.order_id AND il.item_id=ol.item_id), 0) AS invoiced
               FROM order_lines ol JOIN stock_items i ON i.id=ol.item_id WHERE ol.order_id=? ORDER BY ol.id""", (order_id,)):
        out.append({"item_id": l["item_id"], "item": l["name"], "unit": l["unit"], "service": bool(l["is_service"]),
                    "qty": l["qty"], "rate": l["rate"], "disc_pct": l["disc_pct"], "delivered": l["delivered"],
                    "invoiced": l["invoiced"],
                    "pending_deliver": 0.0 if l["is_service"] else max(l["qty"] - l["delivered"], 0.0),
                    "pending_invoice": max(l["qty"] - l["invoiced"], 0.0)})
    return out


def status(b: Books, order_id) -> str:
    o = _order(b, order_id)
    if o["closed"]:
        return "Closed"
    lines = progress(b, order_id)
    if all(l["pending_invoice"] <= 1e-9 for l in lines):
        return "Completed"
    if any(l["invoiced"] > 0 or l["delivered"] > 0 for l in lines):
        return "Partly done"
    return "Open"


def line_value(l):
    """Taxable value of an order line in paise (before GST)."""
    return int(round(l["qty"] * l["rate"] * (1 - l["disc_pct"] / 100.0)))


def list_orders(b: Books, kind=None, only_pending=False, start=None, end=None):
    rows = b.conn.execute(
        """SELECT o.*, p.name AS party FROM orders o JOIN ledgers p ON p.id=o.party_id
           WHERE (? IS NULL OR o.kind=?) AND (? IS NULL OR o.date>=?) AND (? IS NULL OR o.date<=?)
           ORDER BY o.date DESC, o.id DESC""", (kind, kind, start, start, end, end)).fetchall()
    out = []
    for o in rows:
        st = status(b, o["id"])
        if only_pending and st in ("Completed", "Closed"):
            continue
        lines = progress(b, o["id"])
        out.append({"id": o["id"], "kind": o["kind"], "number": order_no(o["kind"], o["number"]), "date": o["date"],
                    "party_id": o["party_id"], "party": o["party"], "due_date": o["due_date"], "ref": o["ref"],
                    "narration": o["narration"], "status": st, "closed": bool(o["closed"]),
                    "value": sum(line_value(l) for l in lines), "lines": lines})
    return out


def get_order(b: Books, order_id):
    o = _order(b, order_id)
    d = next(x for x in list_orders(b, o["kind"]) if x["id"] == order_id)
    d["notes"] = notes_for(b, order_id)
    d["invoices"] = [{"id": r["voucher_id"], "kind": r["kind"], "date": r["date"], "number": r["number"], "ref": r["ref"],
                      "total": r["total"]} for r in b.conn.execute(
        "SELECT i.voucher_id, i.kind, i.total, v.date, v.number, v.ref FROM invoices i JOIN vouchers v ON v.id=i.voucher_id "
        "WHERE i.order_id=? ORDER BY v.date, v.id", (order_id,))]
    return d


# ---------------------------------------------------------------------------------------------- notes
def add_note(b: Books, order_id, vdate, lines, narration=""):
    """A Delivery Note (sales) or Receipt Note (purchase) for part or all of an order."""
    o = _order(b, order_id)
    iso = parse_date(vdate)
    kind = KINDS[o["kind"]][2]
    clean = _clean_lines(b, lines, priced=False)
    prog = {l["item_id"]: l for l in progress(b, order_id)}
    for l in clean:
        p = prog.get(l["item_id"])
        if p is None:
            raise ValueError("That item is not on this order")
        if p["service"]:
            raise ValueError(f"{p['item']} is a service; it is invoiced, not delivered")
        if l["qty"] > p["pending_deliver"] + 1e-9:
            raise ValueError(f"{p['item']}: only {p['pending_deliver']:g} {p['unit']} still to "
                             f"{'deliver' if kind == 'Delivery Note' else 'receive'} on this order")
    number = b.conn.execute("SELECT COALESCE(MAX(number),0)+1 FROM order_notes WHERE kind=?", (kind,)).fetchone()[0]
    try:
        cur = b.conn.execute("INSERT INTO order_notes(order_id, kind, number, date, narration) VALUES (?,?,?,?,?)",
                             (order_id, kind, number, iso, (narration or "").strip()))
        b.conn.executemany("INSERT INTO note_lines(note_id, item_id, qty) VALUES (?,?,?)",
                           [(cur.lastrowid, l["item_id"], l["qty"]) for l in clean])
        b.conn.commit()
    except Exception:
        b.conn.rollback()
        raise
    return cur.lastrowid


def notes_for(b: Books, order_id):
    out = []
    for n in b.conn.execute("SELECT * FROM order_notes WHERE order_id=? ORDER BY date, id", (order_id,)):
        lines = [f"{r['name']} {r['qty']:g}" for r in b.conn.execute(
            "SELECT i.name, nl.qty FROM note_lines nl JOIN stock_items i ON i.id=nl.item_id WHERE nl.note_id=?", (n["id"],))]
        out.append({"id": n["id"], "kind": n["kind"], "number": f"{NOTE_PREFIX[n['kind']]}-{n['number']:04d}",
                    "date": n["date"], "narration": n["narration"], "items": ", ".join(lines)})
    return out


def delete_note(b: Books, note_id):
    if not b.conn.execute("SELECT 1 FROM order_notes WHERE id=?", (note_id,)).fetchone():
        raise ValueError("Note not found")
    b.conn.execute("DELETE FROM order_notes WHERE id=?", (note_id,))
    b.conn.commit()


# ---------------------------------------------------------------------------------------------- to invoice
def invoice_draft(b: Books, order_id):
    """What an invoice raised from this order should start with: the party and the quantities still to bill."""
    o = _order(b, order_id)
    if o["closed"]:
        raise ValueError("This order is closed")
    lines = [{"item_id": l["item_id"], "qty": f"{l['pending_invoice']:g}", "rate": fmt(l["rate"]).replace(",", ""),
              "disc_pct": f"{l['disc_pct']:g}" if l["disc_pct"] else ""}
             for l in progress(b, order_id) if l["pending_invoice"] > 1e-9]
    if not lines:
        raise ValueError("Everything on this order has already been invoiced")
    return {"order_id": order_id, "kind": KINDS[o["kind"]][3], "party_id": o["party_id"],
            "number": order_no(o["kind"], o["number"]), "lines": lines}


# ---------------------------------------------------------------------------------------------- reports
def _qty(x):
    return f"{x:g}"


def order_register(b: Books, start, end) -> Report:
    r = Report(f"Order Register  {display_date(start)} to {display_date(end)}",
               ["Date", "Order", "Type", "Party", "Value", "Due", "Status"])
    for o in reversed(list_orders(b, start=start, end=end)):
        r.rows.append([display_date(o["date"]), o["number"], o["kind"], o["party"], fmt(o["value"]),
                       display_date(o["due_date"]) if o["due_date"] else "", o["status"]])
        r.link(3, "ledger", o["party_id"])
    return r


def pending_orders(b: Books, kind, as_on) -> Report:
    """Every open order line with its balance still to deliver/receive and to invoice, overdue ones in red."""
    sales = kind == "Sales Order"
    r = Report(f"Pending {kind}s as on {display_date(as_on)}",
               ["Date", "Order", "Party", "Item", "Ordered", "Delivered" if sales else "Received", "Invoiced",
                "Balance to bill", "Due"])
    for o in reversed(list_orders(b, kind, only_pending=True, end=as_on)):
        for l in o["lines"]:
            if l["pending_invoice"] <= 1e-9:
                continue
            r.rows.append([display_date(o["date"]), o["number"], o["party"], l["item"], _qty(l["qty"]),
                           "" if l["service"] else _qty(l["delivered"]), _qty(l["invoiced"]), _qty(l["pending_invoice"]),
                           display_date(o["due_date"]) if o["due_date"] else ""])
            r.link(2, "ledger", o["party_id"]); r.link(3, "item", l["item_id"])
            if o["due_date"] and o["due_date"] < as_on:
                r.mark_red([8])
    return r
