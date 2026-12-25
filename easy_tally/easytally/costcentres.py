"""Cost centres: charge income and expense to a project, branch, department or vehicle, and report on each.

A cost centre can sit under another (Projects > Pune Site); a parent's figures include its children.
Only income and expense ledgers can be tagged (as in Tally's default). A voucher line may be split between
several centres; whatever is not tagged shows as "(Not allocated)" in the summary, so nothing silently goes missing.
"""
from .accounting import Books, display_date
from .money import fmt, to_paise
from .reports import Report

PL_NATURES = ("Income", "Expense")


# ---------------------------------------------------------------------------------------------- masters
def centres(b: Books):
    """All centres in tree order with their depth, e.g. [{'id':1,'name':'Projects','parent_id':None,'depth':0,'path':'Projects'}, ...]."""
    rows = [dict(r) for r in b.conn.execute("SELECT * FROM cost_centres ORDER BY name COLLATE NOCASE")]
    kids = {}
    for r in rows:
        kids.setdefault(r["parent_id"], []).append(r)
    out = []

    def walk(pid, depth, path):
        for r in kids.get(pid, []):
            p = f"{path} > {r['name']}" if path else r["name"]
            out.append({**r, "depth": depth, "path": p})
            walk(r["id"], depth + 1, p)
    walk(None, 0, "")
    return out


def descendants(b: Books, cc_id: int):
    """The centre and every centre below it."""
    found, todo = [], [cc_id]
    while todo:
        c = todo.pop()
        found.append(c)
        todo += [r["id"] for r in b.conn.execute("SELECT id FROM cost_centres WHERE parent_id=?", (c,))]
    return found


def _get(b, cc_id):
    r = b.conn.execute("SELECT * FROM cost_centres WHERE id=?", (cc_id,)).fetchone()
    if not r:
        raise ValueError("Cost centre not found")
    return r


def _clean_name(name):
    name = (name or "").strip()
    if not name:
        raise ValueError("Cost centre name cannot be empty")
    if len(name) > 60:
        raise ValueError("Cost centre name is too long (60 characters at most)")
    return name


def add(b: Books, name, parent_id=None) -> int:
    name = _clean_name(name)
    parent_id = int(parent_id) if parent_id not in (None, "") else None
    if parent_id is not None:
        _get(b, parent_id)
    if b.conn.execute("SELECT 1 FROM cost_centres WHERE name=? COLLATE NOCASE", (name,)).fetchone():
        raise ValueError(f"A cost centre named '{name}' already exists")
    cur = b.conn.execute("INSERT INTO cost_centres(name, parent_id) VALUES (?,?)", (name, parent_id))
    b.conn.commit()
    return cur.lastrowid


def update(b: Books, cc_id, name=None, parent_id="keep"):
    row = _get(b, cc_id)
    new_name = row["name"] if name is None else _clean_name(name)
    if b.conn.execute("SELECT 1 FROM cost_centres WHERE name=? COLLATE NOCASE AND id<>?", (new_name, cc_id)).fetchone():
        raise ValueError(f"A cost centre named '{new_name}' already exists")
    parent = row["parent_id"] if parent_id == "keep" else (int(parent_id) if parent_id not in (None, "") else None)
    if parent is not None:
        _get(b, parent)
        if parent in descendants(b, cc_id):
            raise ValueError("A cost centre cannot sit under itself or one of its own sub-centres")
    b.conn.execute("UPDATE cost_centres SET name=?, parent_id=? WHERE id=?", (new_name, parent, cc_id))
    b.conn.commit()


def delete(b: Books, cc_id):
    _get(b, cc_id)
    if b.conn.execute("SELECT 1 FROM cost_centres WHERE parent_id=?", (cc_id,)).fetchone():
        raise ValueError("This cost centre has sub-centres under it. Move or delete them first.")
    n = b.conn.execute("SELECT COUNT(DISTINCT voucher_id) FROM cost_allocs WHERE cc_id=?", (cc_id,)).fetchone()[0]
    if n:
        raise ValueError(f"This cost centre is used in {n} voucher(s) and cannot be deleted.")
    if b.conn.execute("SELECT 1 FROM budget_lines WHERE cc_id=?", (cc_id,)).fetchone():
        raise ValueError("This cost centre is used in a budget and cannot be deleted.")
    b.conn.execute("DELETE FROM cost_centres WHERE id=?", (cc_id,))
    b.conn.commit()


# ---------------------------------------------------------------------------------------------- allocation
def set_allocs(b: Books, voucher_id, allocs):
    """Replace a voucher's allocations. allocs: [(ledger_id, cc_id, amount_rupees)], amounts positive.

    The sign follows the ledger's entry (Dr positive / Cr negative). The tagged amount for a ledger may not exceed
    what the voucher posts to it on that side. Does not commit.
    """
    entries = {}
    for r in b.conn.execute("SELECT ledger_id, amount FROM entries WHERE voucher_id=?", (voucher_id,)):
        entries[r["ledger_id"]] = entries.get(r["ledger_id"], 0) + r["amount"]
    want, used = [], {}
    for ledger_id, cc_id, amount in allocs or []:
        p = to_paise(amount)
        if p <= 0:
            raise ValueError("A cost centre amount must be greater than zero")
        _get(b, int(cc_id))
        led = b.conn.execute("SELECT l.name, g.nature FROM ledgers l JOIN groups g ON g.id=l.group_id WHERE l.id=?", (ledger_id,)).fetchone()
        if not led or led["nature"] not in PL_NATURES:
            raise ValueError(f"Cost centres apply to income and expense ledgers only; '{led['name'] if led else ledger_id}' is not one")
        if ledger_id not in entries:
            raise ValueError(f"'{led['name']}' is not in this voucher")
        sign = 1 if entries[ledger_id] > 0 else -1
        used[ledger_id] = used.get(ledger_id, 0) + p
        if used[ledger_id] > abs(entries[ledger_id]):
            raise ValueError(f"The cost centre amounts for {led['name']} ({used[ledger_id] / 100:,.2f}) are more than the "
                             f"{abs(entries[ledger_id]) / 100:,.2f} posted to it")
        want.append((voucher_id, ledger_id, int(cc_id), sign * p))
    b.conn.execute("DELETE FROM cost_allocs WHERE voucher_id=?", (voucher_id,))
    b.conn.executemany("INSERT INTO cost_allocs(voucher_id, ledger_id, cc_id, amount) VALUES (?,?,?,?)", want)


def allocs_of(b: Books, voucher_id):
    return [{"ledger_id": r["ledger_id"], "ledger": r["name"], "cc_id": r["cc_id"], "cc": r["cc"], "amount": abs(r["amount"]) / 100}
            for r in b.conn.execute(
                "SELECT a.*, l.name, c.name AS cc FROM cost_allocs a JOIN ledgers l ON l.id=a.ledger_id "
                "JOIN cost_centres c ON c.id=a.cc_id WHERE a.voucher_id=? ORDER BY a.id", (voucher_id,))]


def revalidate(b: Books, voucher_id):
    """After a voucher's entries change with no new allocations given: keep the tags if they still fit, else refuse."""
    old = [(a["ledger_id"], a["cc_id"], a["amount"]) for a in allocs_of(b, voucher_id)]
    if old:
        set_allocs(b, voucher_id, old)


# ---------------------------------------------------------------------------------------------- reports
def _flows(b, start, end, ids=None):
    """{(cc_id, ledger_id): (dr, cr)} for allocations in vouchers dated in the period."""
    q = ("SELECT a.cc_id, a.ledger_id, SUM(CASE WHEN a.amount>0 THEN a.amount ELSE 0 END) dr, "
         "SUM(CASE WHEN a.amount<0 THEN -a.amount ELSE 0 END) cr FROM cost_allocs a JOIN vouchers v ON v.id=a.voucher_id "
         "WHERE v.date>=? AND v.date<=?")
    args = [start, end]
    if ids is not None:
        q += f" AND a.cc_id IN ({','.join('?' * len(ids))})"
        args += list(ids)
    return {(r["cc_id"], r["ledger_id"]): (r["dr"], r["cr"]) for r in b.conn.execute(q + " GROUP BY a.cc_id, a.ledger_id", args)}


def _net(dr, cr):
    """Profit view: income (Cr) minus expense (Dr)."""
    v = cr - dr
    return f"{fmt(abs(v))} {'profit' if v > 0 else 'loss'}" if v else ""


def summary(b: Books, start, end) -> Report:
    r = Report(f"Cost Centre Summary  {display_date(start)} to {display_date(end)}",
               ["Cost centre", "Expense (Dr)", "Income (Cr)", "Result"])
    tree = centres(b)
    flows = _flows(b, start, end)
    own = {}
    for (cc, _), (dr, cr) in flows.items():
        o = own.setdefault(cc, [0, 0])
        o[0] += dr
        o[1] += cr
    tdr = tcr = 0
    for c in tree:
        dr = cr = 0
        for d in descendants(b, c["id"]):
            dr += own.get(d, [0, 0])[0]
            cr += own.get(d, [0, 0])[1]
        if c["parent_id"] is None:
            tdr += dr
            tcr += cr
        r.rows.append(["    " * c["depth"] + c["name"], fmt(dr) if dr else "", fmt(cr) if cr else "", _net(dr, cr)])
        r.link(0, "cc", c["id"])
    # P&L postings in the period that carry no cost centre (net of what is allocated)
    q = ("SELECT SUM(CASE WHEN e.amount>0 THEN e.amount ELSE 0 END) dr, SUM(CASE WHEN e.amount<0 THEN -e.amount ELSE 0 END) cr "
         "FROM entries e JOIN vouchers v ON v.id=e.voucher_id JOIN ledgers l ON l.id=e.ledger_id JOIN groups g ON g.id=l.group_id "
         "WHERE g.nature IN ('Income','Expense') AND v.date>=? AND v.date<=?")
    row = b.conn.execute(q, (start, end)).fetchone()
    all_dr, all_cr = row["dr"] or 0, row["cr"] or 0
    a_dr = sum(v[0] for v in flows.values())
    a_cr = sum(v[1] for v in flows.values())
    u_dr, u_cr = all_dr - a_dr, all_cr - a_cr
    if not tree:
        r.rows.append(["No cost centres yet: add them under Masters > Cost centres, then tag voucher lines or invoices.", "", "", ""])
        return r
    r.rows.append(["(Not allocated)", fmt(u_dr) if u_dr else "", fmt(u_cr) if u_cr else "", _net(u_dr, u_cr)])
    if u_dr or u_cr:
        r.mark_red([0, 1, 2])
    r.rows.append(["Total", fmt(tdr + u_dr), fmt(tcr + u_cr), _net(tdr + u_dr, tcr + u_cr)])
    return r


def breakup(b: Books, cc_id, start, end) -> Report:
    c = _get(b, cc_id)
    ids = descendants(b, cc_id)
    r = Report(f"Cost Centre Breakup: {c['name']}  {display_date(start)} to {display_date(end)}",
               ["Ledger", "Expense (Dr)", "Income (Cr)"])
    names = {x["id"]: x["name"] for x in b.ledgers()}
    by = {}
    for (cc, led), (dr, cr) in _flows(b, start, end, ids).items():
        v = by.setdefault(led, [0, 0])
        v[0] += dr
        v[1] += cr
    tdr = tcr = 0
    for led, (dr, cr) in sorted(by.items(), key=lambda kv: names.get(kv[0], "")):
        r.rows.append([names.get(led, "?"), fmt(dr) if dr else "", fmt(cr) if cr else ""])
        r.link(0, "ledger", led)
        tdr += dr
        tcr += cr
    if by:
        r.rows.append(["Total", fmt(tdr), fmt(tcr)])
        r.rows.append(["Result", "", _net(tdr, tcr)])
    return r


def vouchers(b: Books, cc_id, start, end) -> Report:
    c = _get(b, cc_id)
    ids = descendants(b, cc_id)
    r = Report(f"Cost Centre Vouchers: {c['name']}  {display_date(start)} to {display_date(end)}",
               ["Date", "Voucher", "Cost centre", "Ledger", "Expense (Dr)", "Income (Cr)"])
    for x in b.conn.execute(
            f"""SELECT v.id, v.date, v.vtype, v.number, v.ref, a.amount, l.name AS ledger, a.ledger_id, cc.name AS cc
                FROM cost_allocs a JOIN vouchers v ON v.id=a.voucher_id JOIN ledgers l ON l.id=a.ledger_id
                JOIN cost_centres cc ON cc.id=a.cc_id
                WHERE a.cc_id IN ({','.join('?' * len(ids))}) AND v.date>=? AND v.date<=? ORDER BY v.date, v.id, a.id""",
            [*ids, start, end]):
        r.rows.append([display_date(x["date"]), f"{x['vtype']} {x['ref'] or x['number']}", x["cc"], x["ledger"],
                       fmt(x["amount"]) if x["amount"] > 0 else "", fmt(-x["amount"]) if x["amount"] < 0 else ""])
        r.link(1, "voucher", x["id"])
        r.link(3, "ledger", x["ledger_id"])
    return r
