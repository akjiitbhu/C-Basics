"""Budgets: plan income and expense month by month, then compare with what actually happened.

A budget covers whole months (up to 36). Each line is an income or expense ledger, for the whole company or for one
cost centre (including its sub-centres), with an amount for every month. "Actual" is the posted movement of the
ledger (or the part tagged to the cost centre) in the same months, so the report always agrees with the books.
Variance is positive when things are going well: income above plan, expense below plan.
"""
import calendar
from datetime import date

from . import costcentres
from .accounting import Books, display_date, parse_date
from .money import fmt, to_paise
from .reports import Report

MAX_MONTHS = 36
PL = ("Income", "Expense")


def months_between(start, end):
    y, m = int(start[:4]), int(start[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= end[:7]:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def month_end(month):
    y, m = int(month[:4]), int(month[5:7])
    return date(y, m, calendar.monthrange(y, m)[1]).isoformat()


def _budget(b, budget_id):
    r = b.conn.execute("SELECT * FROM budgets WHERE id=?", (budget_id,)).fetchone()
    if not r:
        raise ValueError("Budget not found")
    return r


def create(b: Books, name, start, end) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the budget a name")
    if len(name) > 60:
        raise ValueError("Budget name is too long (60 characters at most)")
    s, e = parse_date(start), parse_date(end)
    s, e = s[:8] + "01", month_end(e[:7])                      # whole months
    if e < s:
        raise ValueError("The budget cannot end before it starts")
    if len(months_between(s, e)) > MAX_MONTHS:
        raise ValueError(f"A budget can cover at most {MAX_MONTHS} months")
    if b.conn.execute("SELECT 1 FROM budgets WHERE name=? COLLATE NOCASE", (name,)).fetchone():
        raise ValueError(f"A budget named '{name}' already exists")
    cur = b.conn.execute("INSERT INTO budgets(name, start, end) VALUES (?,?,?)", (name, s, e))
    b.conn.commit()
    return cur.lastrowid


def delete(b: Books, budget_id):
    _budget(b, budget_id)
    b.conn.execute("DELETE FROM budgets WHERE id=?", (budget_id,))
    b.conn.commit()


def listing(b: Books):
    out = []
    for r in b.conn.execute("SELECT * FROM budgets ORDER BY start DESC, name"):
        n = b.conn.execute("SELECT COUNT(DISTINCT ledger_id || '/' || cc_id) FROM budget_lines WHERE budget_id=?", (r["id"],)).fetchone()[0]
        out.append({**dict(r), "lines": n, "months": len(months_between(r["start"], r["end"]))})
    return out


def get(b: Books, budget_id):
    r = _budget(b, budget_id)
    months = months_between(r["start"], r["end"])
    rows = {}
    ccs = {c["id"]: c["path"] for c in costcentres.centres(b)}
    for x in b.conn.execute(
            "SELECT bl.*, l.name, g.nature FROM budget_lines bl JOIN ledgers l ON l.id=bl.ledger_id JOIN groups g ON g.id=l.group_id "
            "WHERE bl.budget_id=? ORDER BY g.nature DESC, l.name, bl.cc_id, bl.month", (budget_id,)):
        k = (x["ledger_id"], x["cc_id"])
        row = rows.setdefault(k, {"ledger_id": x["ledger_id"], "ledger": x["name"], "nature": x["nature"], "cc_id": x["cc_id"] or "",
                                  "cc": ccs.get(x["cc_id"], ""), "amounts": {}})
        row["amounts"][x["month"]] = x["amount"] / 100
    return {"id": r["id"], "name": r["name"], "start": r["start"], "end": r["end"], "months": months, "rows": list(rows.values())}


def set_lines(b: Books, budget_id, rows):
    """Replace every line of a budget. rows: [{ledger_id, cc_id (blank = whole company), amounts: {YYYY-MM: rupees}}]."""
    r = _budget(b, budget_id)
    months = set(months_between(r["start"], r["end"]))
    seen, out = set(), []
    for row in rows or []:
        lid = int(row.get("ledger_id") or 0)
        led = b.conn.execute("SELECT l.name, g.nature FROM ledgers l JOIN groups g ON g.id=l.group_id WHERE l.id=?", (lid,)).fetchone()
        if not led:
            raise ValueError("Choose a ledger for every budget line")
        if led["nature"] not in PL:
            raise ValueError(f"Budgets are for income and expense ledgers; '{led['name']}' is not one")
        cc = int(row.get("cc_id") or 0)
        if cc and not b.conn.execute("SELECT 1 FROM cost_centres WHERE id=?", (cc,)).fetchone():
            raise ValueError("Unknown cost centre")
        if (lid, cc) in seen:
            raise ValueError(f"'{led['name']}' appears twice for the same cost centre; combine the lines")
        seen.add((lid, cc))
        for m, amt in (row.get("amounts") or {}).items():
            if m not in months:
                raise ValueError(f"{m} is outside the budget's period")
            if amt in (None, "", 0, "0"):
                continue
            p = to_paise(amt)
            if p < 0:
                raise ValueError("Budget amounts cannot be negative")
            if p:
                out.append((budget_id, lid, cc, m, p))
    b.conn.execute("DELETE FROM budget_lines WHERE budget_id=?", (budget_id,))
    b.conn.executemany("INSERT INTO budget_lines(budget_id, ledger_id, cc_id, month, amount) VALUES (?,?,?,?,?)", out)
    b.conn.commit()


# ---------------------------------------------------------------------------------------------- actuals
def actual(b: Books, ledger_id, cc_id, start, end):
    """Posted income / expense (positive paise, in the ledger's natural direction) for a ledger, or its cost-centre part."""
    nature = b.conn.execute("SELECT g.nature FROM ledgers l JOIN groups g ON g.id=l.group_id WHERE l.id=?", (ledger_id,)).fetchone()["nature"]
    if cc_id:
        ids = costcentres.descendants(b, cc_id)
        v = b.conn.execute(
            f"SELECT COALESCE(SUM(a.amount),0) FROM cost_allocs a JOIN vouchers v ON v.id=a.voucher_id "
            f"WHERE a.ledger_id=? AND a.cc_id IN ({','.join('?' * len(ids))}) AND v.date>=? AND v.date<=?", [ledger_id, *ids, start, end]).fetchone()[0]
    else:
        v = b.conn.execute("SELECT COALESCE(SUM(e.amount),0) FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
                           "WHERE e.ledger_id=? AND v.date>=? AND v.date<=?", (ledger_id, start, end)).fetchone()[0]
    return v if nature == "Expense" else -v


def from_actuals(b: Books, budget_id, source_start, uplift_pct=0):
    """Fill the budget from a past period of the same length (e.g. last year), with an optional % increase. Replaces all lines."""
    r = _budget(b, budget_id)
    months = months_between(r["start"], r["end"])
    src = months_between(parse_date(source_start)[:8] + "01", "9999-12")[:len(months)]
    try:
        up = 1 + float(uplift_pct or 0) / 100
    except (TypeError, ValueError):
        raise ValueError("The increase must be a number (percent)")
    if up < 0:
        raise ValueError("The increase cannot take the budget below zero")
    rows = []
    for led in b.ledgers():
        if led["nature"] not in PL:
            continue
        amounts = {}
        for m, sm in zip(months, src):
            a = actual(b, led["id"], 0, sm + "-01", month_end(sm))
            if a > 0:
                amounts[m] = round(a / 100 * up)
        if amounts:
            rows.append({"ledger_id": led["id"], "cc_id": 0, "amounts": amounts})
    set_lines(b, budget_id, rows)
    return len(rows)


# ---------------------------------------------------------------------------------------------- report
def report(b: Books, budget_id, upto) -> Report:
    bud = get(b, budget_id)
    upm = max(bud["start"][:7], min(upto[:7], bud["end"][:7]))
    end = month_end(upm)
    r = Report(f"Budget vs Actual: {bud['name']}  {display_date(bud['start'])} to {display_date(end)}",
               ["Particulars", "Budget", "Actual", "Variance", "Variance %", "Budget for the whole period"])
    if not bud["rows"]:
        r.rows.append(["No budget lines yet: set them under the Budgets tab.", "", "", "", "", ""])
        return r
    tot = {n: [0, 0, 0] for n in PL}
    for nature in ("Income", "Expense"):
        mine = [x for x in bud["rows"] if x["nature"] == nature]
        if not mine:
            continue
        r.rows.append([nature, "", "", "", "", ""])
        for x in mine:
            full = sum(to_paise(a) for a in x["amounts"].values())
            plan = sum(to_paise(a) for m, a in x["amounts"].items() if m <= upm)
            act = actual(b, x["ledger_id"], x["cc_id"] or 0, bud["start"], end)
            var = act - plan if nature == "Income" else plan - act
            r.rows.append([f"    {x['ledger']}" + (f"  [{x['cc']}]" if x["cc"] else ""), fmt(plan), fmt(act), _signed(var),
                           f"{var / plan * 100:+.1f}%" if plan else "", fmt(full)])
            r.link(0, "ledger", x["ledger_id"])
            if var < 0:
                r.mark_red([0, 3, 4])
            for i, v in enumerate((plan, act, full)):
                tot[nature][i] += v
        p, a, f = tot[nature]
        var = a - p if nature == "Income" else p - a
        r.rows.append([f"Total {nature.lower()}", fmt(p), fmt(a), _signed(var), f"{var / p * 100:+.1f}%" if p else "", fmt(f)])
        if var < 0:
            r.mark_red([3, 4])
    ip, ia, ifull = tot["Income"]
    ep, ea, efull = tot["Expense"]
    sp, sa = ip - ep, ia - ea
    r.rows.append(["Surplus / (deficit)", _signed(sp), _signed(sa), _signed(sa - sp), "", _signed(ifull - efull)])
    if sa < sp:
        r.mark_red([3])
    return r


def _signed(p):
    return f"({fmt(-p)})" if p < 0 else fmt(p)
