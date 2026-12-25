"""Core double-entry bookkeeping engine: masters, vouchers, invoices, bank staging."""
import hashlib
from decimal import ROUND_HALF_UP, Decimal
import uuid
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db
from .gst import GST_RATES, RATE_ERROR, STATES, compute_gst, is_intra_state
from .money import fmt, to_paise

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

def check_gstin_state(gstin, state):
    """Validate a GSTIN and reconcile it with a state code. Returns (gstin, state).

    The first two digits of a GSTIN are the state code, so a blank state is filled in from it, and a state
    that disagrees with it is refused.
    """
    gstin = (gstin or "").strip().upper()
    state = (state or "").strip()
    if not gstin:
        return "", state
    if not GSTIN_RE.match(gstin):
        raise ValueError("GSTIN looks wrong: it should be 15 characters, e.g. 27ABCDE1234F1Z5")
    if not state:
        return gstin, gstin[:2]
    if state != gstin[:2]:
        raise ValueError(f"The first two digits of the GSTIN ({gstin[:2]}) are the state code and do not match "
                         f"the selected state ({state})")
    return gstin, state


DATE_FORMATS = ["%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y", "%d.%m.%y",
                "%Y-%m-%d", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y", "%d %b %y",
                "%d %B %Y", "%d-%B-%Y", "%b %d %Y"]


def parse_date(text: str) -> str:
    """Parse many human date formats (day-first) into ISO yyyy-mm-dd, or raise ValueError."""
    s = re.sub(r"[\s,]+", " ", str(text).strip())
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(s, f).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date: {text!r}")


def display_date(iso: str) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d-%m-%Y")


def fy_start(today: date = None) -> str:
    """ISO date of 1 April of the current Indian financial year."""
    today = today or date.today()
    year = today.year if today.month >= 4 else today.year - 1
    return date(year, 4, 1).isoformat()


VOUCHER_TYPES = ["Payment", "Receipt", "Journal", "Contra"]
INVOICE_KINDS = ["Sales", "Purchase", "Credit Note", "Debit Note"]
SETTING_KEYS = ["name", "address", "phone", "email", "state", "gstin", "pan", "bank_details", "terms",
                "cash_payment_limit", "cash_receipt_limit", "cash_limit_mode", "round_invoices", "invoice_prefix", "lock_date", "stock_check", "city", "pincode"]
# Cash limits (India): Sec 40A(3) disallows cash payments above Rs 10,000 per person per day; Sec 269ST bars
# receiving Rs 2,00,000 or more in cash per person per day. A limit is "exceeded" when the amount is GREATER
# than it, so the receipt default is one paisa below 2 lakh. Both are editable; mode: warn | block | off.
DEFAULT_CASH_PAYMENT_LIMIT = 10_000 * 100
DEFAULT_CASH_RECEIPT_LIMIT = 19_999_999
CASH_MODES = ("warn", "block", "off")
CASH_GROUP = "Cash-in-Hand"
OWN_ACCOUNT_GROUPS = ("Bank Accounts", CASH_GROUP)


class CashLimitError(ValueError):
    """A voucher breaks the cash limit. `blocked` is True when the company is set to refuse such entries;
    otherwise the caller may repeat the call with confirmation."""
    def __init__(self, warnings, blocked):
        super().__init__("; ".join(warnings))
        self.warnings = list(warnings)
        self.blocked = blocked


class Books:
    """All accounting operations for one company database."""

    def __init__(self, path):
        self.path = Path(path)
        self.conn = db.connect(self.path)
        db.migrate(self.conn)

    # ---- company lifecycle -------------------------------------------------
    @classmethod
    def create(cls, name: str, state: str = "", gstin: str = "") -> "Books":
        name = name.strip()
        if not name:
            raise ValueError("Company name is required")
        gstin, state = check_gstin_state(gstin, state)
        path = db.company_path(db.slugify(name))
        if path.exists():
            raise ValueError(f"A company named '{name}' already exists")
        conn = db.connect(path)
        try:
            db.init_company(conn, name, state, gstin)
        finally:
            conn.close()
        return cls(path)

    @staticmethod
    def list_companies():
        """[(slug, display name)] of every customer company on this machine."""
        out = []
        for p in sorted(db.companies_dir().glob("*.db")):
            try:
                conn = db.connect(p)
                row = conn.execute("SELECT value FROM settings WHERE key='name'").fetchone()
                conn.close()
                out.append((p.stem, row["value"] if row else p.stem))
            except sqlite3.Error:
                continue
        return out

    @classmethod
    def open(cls, slug: str) -> "Books":
        return cls(db.company_path(slug))

    def close(self):
        self.conn.close()

    def setting(self, key: str) -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else ""

    @property
    def company_name(self) -> str:
        return self.setting("name")

    def settings(self) -> dict:
        return {k: self.setting(k) for k in SETTING_KEYS}

    def set_settings(self, values: dict):
        """Update company details (printed on invoices and used for GST returns)."""
        clean = {}
        for k in SETTING_KEYS:
            if k in values:
                clean[k] = str(values[k]).strip()
        if "name" in clean and not clean["name"]:
            raise ValueError("Company name cannot be empty")
        if "gstin" in clean or "state" in clean:
            gstin_new, state_new = check_gstin_state(clean.get("gstin", self.setting("gstin")),
                                                     clean.get("state", self.setting("state")))
            clean["gstin"] = gstin_new
            if gstin_new and not clean.get("state"):
                clean["state"] = state_new
        for k in ("cash_payment_limit", "cash_receipt_limit"):
            if clean.get(k):
                if to_paise(clean[k]) < 0:
                    raise ValueError("Cash limits cannot be negative")
        if clean.get("cash_limit_mode") and clean["cash_limit_mode"] not in CASH_MODES:
            raise ValueError("Cash limit mode must be warn, block or off")
        if clean.get("pincode") and not re.fullmatch(r"[1-9][0-9]{5}", clean["pincode"]):
            raise ValueError("PIN code must be 6 digits")
        if clean.get("stock_check") not in (None, "", "off", "block"):
            raise ValueError("stock_check must be off or block")
        if clean.get("lock_date"):
            clean["lock_date"] = parse_date(clean["lock_date"])
        if clean.get("round_invoices") not in (None, "", "0", "1"):
            raise ValueError("round_invoices must be 0 or 1")
        if clean.get("invoice_prefix") and not re.fullmatch(r"[A-Za-z0-9/\-]{1,10}", clean["invoice_prefix"]):
            raise ValueError("Invoice number prefix: up to 10 letters, digits, / or -")
        for k, v in clean.items():
            self.conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (k, v))
        self.conn.commit()

    def audit(self, user: str, action: str, detail: str = ""):
        self.conn.execute("INSERT INTO audit_log(user, action, detail) VALUES (?,?,?)",
                          (user or "", action, detail[:500]))
        self.conn.commit()

    def audit_log(self, limit: int = 300):
        return self.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    # ---- cash limits ---------------------------------------------------------
    def cash_limits(self):
        """(payment limit, receipt limit, mode); amounts in paise. Missing settings use the legal defaults."""
        cfg = self.settings()

        def amt(key, default):
            v = (cfg.get(key) or "").strip()
            return to_paise(v) if v else default
        mode = cfg.get("cash_limit_mode") or "warn"
        return (amt("cash_payment_limit", DEFAULT_CASH_PAYMENT_LIMIT),
                amt("cash_receipt_limit", DEFAULT_CASH_RECEIPT_LIMIT), mode if mode in CASH_MODES else "warn")

    def _ledger_groups(self):
        return {r["id"]: (r["name"], r["gname"]) for r in self.conn.execute(
            "SELECT l.id, l.name, g.name gname FROM ledgers l JOIN groups g ON g.id=l.group_id")}

    def _cash_split(self, signed):
        """Split [(ledger_id, paise)] into (cash lines, other lines, group map), or None when the voucher is
        a plain transfer between the company's own cash/bank accounts (not a payment or receipt to a person)."""
        info = self._ledger_groups()
        cash = [(l, a) for l, a in signed if info[l][1] == CASH_GROUP]
        others = [(l, a) for l, a in signed if info[l][1] != CASH_GROUP]
        if not cash or all(info[l][1] in OWN_ACCOUNT_GROUPS for l, _ in others):
            return None
        return cash, others, info

    def cash_single_excess(self, signed):
        """[(ledger_id, paise, kind, limit)] for each cash line above its limit. kind: 'payment' or 'receipt'."""
        pay, recv, mode = self.cash_limits()
        split = self._cash_split(signed)
        if mode == "off" or not split:
            return []
        out = []
        for lid, a in split[0]:
            kind, limit = ("receipt", recv) if a > 0 else ("payment", pay)
            if limit > 0 and abs(a) > limit:
                out.append((lid, abs(a), kind, limit))
        return out

    def cash_warnings(self, signed, iso_date, exclude_voucher=None):
        """Human-readable cash-limit problems for a voucher about to be saved (or already saved)."""
        pay, recv, mode = self.cash_limits()
        split = self._cash_split(signed)
        if mode == "off" or not split:
            return []
        cash, others, info = split
        who = ", ".join(info[l][0] for l, _ in others)
        warnings = [f"Cash {kind} of {fmt(amt)} {'from' if kind == 'receipt' else 'to'} {who} is above the limit of "
                    f"{fmt(limit)}" for _, amt, kind, limit in self.cash_single_excess(signed)]
        # Day total with the same person (splitting one payment into several does not avoid the limit).
        if len(others) == 1:
            party = others[0][0]
            for sign, kind, limit in ((-1, "payment", pay), (1, "receipt", recv)):
                mine = sum(abs(a) for _, a in cash if (a > 0) == (sign > 0))
                if not mine or limit <= 0 or mine > limit:
                    continue                                  # nothing to add up, or already reported above
                other_day = self.conn.execute(
                    """SELECT COALESCE(SUM(ABS(c.amount)), 0) FROM entries c
                       JOIN vouchers v ON v.id = c.voucher_id
                       JOIN ledgers cl ON cl.id = c.ledger_id JOIN groups cg ON cg.id = cl.group_id
                       WHERE cg.name = ? AND v.date = ? AND v.id != ? AND (c.amount > 0) = ?
                         AND EXISTS (SELECT 1 FROM entries p WHERE p.voucher_id = v.id AND p.ledger_id = ?)""",
                    (CASH_GROUP, iso_date, exclude_voucher or -1, sign > 0, party)).fetchone()[0]
                if other_day and mine + other_day > limit:
                    warnings.append(f"Cash {kind}s {'from' if kind == 'receipt' else 'to'} {info[party][0]} on "
                                    f"{display_date(iso_date)} total {fmt(mine + other_day)}, above the limit of {fmt(limit)}")
        return warnings

    def _check_cash(self, signed, iso_date, mode, exclude_voucher=None):
        """mode: 'ask' (default), 'confirmed' (user already agreed) or 'skip' (historic imports)."""
        if mode == "skip":
            return
        warnings = self.cash_warnings(signed, iso_date, exclude_voucher)
        if not warnings:
            return
        blocked = self.cash_limits()[2] == "block"
        if blocked or mode != "confirmed":
            raise CashLimitError(warnings, blocked)

    def voucher_cash_warnings(self, voucher_id: int):
        """Cash-limit problems of a saved voucher (used to colour lists red and explain why)."""
        v = self.conn.execute("SELECT date FROM vouchers WHERE id=?", (voucher_id,)).fetchone()
        if not v:
            return []
        signed = [(r["ledger_id"], r["amount"]) for r in
                  self.conn.execute("SELECT ledger_id, amount FROM entries WHERE voucher_id=?", (voucher_id,))]
        return self.cash_warnings(signed, v["date"], exclude_voucher=voucher_id)

    def voucher_cash_over(self, voucher_id: int) -> bool:
        return bool(self.voucher_cash_warnings(voucher_id))

    # ---- masters -----------------------------------------------------------
    def groups(self):
        return self.conn.execute("SELECT * FROM groups ORDER BY name").fetchall()

    def group_id(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM groups WHERE name=?", (name,)).fetchone()
        if not row:
            raise ValueError(f"Unknown group: {name}")
        return row["id"]

    @staticmethod
    def _credit_days(value) -> int:
        try:
            days = int(value or 0)
        except (TypeError, ValueError):
            raise ValueError("Credit days must be a whole number")
        if not 0 <= days <= 365:
            raise ValueError("Credit days must be between 0 and 365")
        return days

    @staticmethod
    def _pincode(value) -> str:
        pin = str(value or "").strip()
        if pin and not re.fullmatch(r"[1-9][0-9]{5}", pin):
            raise ValueError("PIN code must be 6 digits")
        return pin

    def add_ledger(self, name, group, opening="0", side="Dr", gstin="", state="", credit_days=0, pan="",
                   tax_section_id=None, address="", city="", pincode="") -> int:
        name = name.strip()
        if not name:
            raise ValueError("Ledger name is required")
        amount = to_paise(opening)
        if amount < 0:
            raise ValueError("Opening balance must not be negative; choose Dr or Cr")
        signed = amount if side == "Dr" else -amount
        gstin, state = check_gstin_state(gstin, state)
        from . import tds
        pan, section = tds.clean_pan(pan), self._party_section(tax_section_id)
        try:
            cur = self.conn.execute(
                "INSERT INTO ledgers(name, group_id, opening, gstin, state, credit_days, pan, tax_section_id, address, city, pincode)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (name, self.group_id(group), signed, gstin, state, self._credit_days(credit_days), pan, section,
                 (address or "").strip()[:200], (city or "").strip()[:60], self._pincode(pincode)))
        except sqlite3.IntegrityError:
            raise ValueError(f"Ledger '{name}' already exists")
        self.conn.commit()
        return cur.lastrowid

    def _party_section(self, section_id):
        if section_id in (None, "", 0, "0"):
            return None
        if not self.conn.execute("SELECT 1 FROM tax_sections WHERE id=?", (section_id,)).fetchone():
            raise ValueError("Unknown TDS / TCS section")
        return int(section_id)

    def update_ledger(self, ledger_id, name=None, gstin=None, state=None, credit_days=None, pan=None,
                      tax_section_id="keep", address=None, city=None, pincode=None):
        """Change a ledger's name, GSTIN, state or credit days. (Group and opening balance are left alone.)"""
        row = self.get_ledger(ledger_id)
        if not row:
            raise ValueError("Ledger not found")
        new_name = (row["name"] if name is None else name).strip()
        if not new_name:
            raise ValueError("Ledger name is required")
        gstin_new, state_new = check_gstin_state(row["gstin"] if gstin is None else gstin,
                                                 row["state"] if state is None else state)
        days = row["credit_days"] if credit_days is None else self._credit_days(credit_days)
        from . import tds
        pan_new = row["pan"] if pan is None else tds.clean_pan(pan)
        section = row["tax_section_id"] if tax_section_id == "keep" else self._party_section(tax_section_id)
        try:
            self.conn.execute(
                "UPDATE ledgers SET name=?, gstin=?, state=?, credit_days=?, pan=?, tax_section_id=?, address=?, city=?, pincode=? WHERE id=?",
                (new_name, gstin_new, state_new, days, pan_new, section,
                 row["address"] if address is None else address.strip()[:200],
                 row["city"] if city is None else city.strip()[:60],
                 row["pincode"] if pincode is None else self._pincode(pincode), ledger_id))
        except sqlite3.IntegrityError:
            raise ValueError(f"Ledger '{new_name}' already exists")
        self.conn.commit()

    def ledgers(self, group: str = None):
        q = ("SELECT l.*, g.name AS group_name, g.nature FROM ledgers l "
             "JOIN groups g ON g.id = l.group_id")
        args = ()
        if group:
            q += " WHERE g.name = ?"
            args = (group,)
        return self.conn.execute(q + " ORDER BY l.name", args).fetchall()

    def ledger_id(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM ledgers WHERE name=?", (name,)).fetchone()
        if not row:
            raise ValueError(f"Unknown ledger: {name}")
        return row["id"]

    def get_ledger(self, ledger_id: int):
        return self.conn.execute(
            "SELECT l.*, g.name AS group_name FROM ledgers l JOIN groups g ON g.id=l.group_id "
            "WHERE l.id=?", (ledger_id,)).fetchone()

    def delete_ledger(self, ledger_id: int):
        used = self.conn.execute("SELECT 1 FROM entries WHERE ledger_id=? LIMIT 1", (ledger_id,)).fetchone()
        if used:
            raise ValueError("This ledger has transactions and cannot be deleted")
        self.conn.execute("DELETE FROM ledgers WHERE id=?", (ledger_id,))
        self.conn.commit()

    def add_stock_item(self, name, unit="Nos", hsn="", gst_rate=18, opening_qty=0, opening_value="0",
                       is_service=False, reorder_level=0) -> int:
        name = name.strip()
        if not name:
            raise ValueError("Item name is required")
        rate = self._check_rate(gst_rate)
        try:
            cur = self.conn.execute(
                "INSERT INTO stock_items(name, unit, hsn, gst_rate, opening_qty, opening_value, is_service, reorder_level) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (name, unit.strip() or "Nos", hsn.strip(), rate, 0.0 if is_service else float(opening_qty),
                 0 if is_service else to_paise(opening_value), int(bool(is_service)), self._reorder(reorder_level)))
        except sqlite3.IntegrityError:
            raise ValueError(f"Item '{name}' already exists")
        self.conn.commit()
        return cur.lastrowid

    @staticmethod
    def _reorder(value) -> float:
        try:
            level = float(value or 0)
        except (TypeError, ValueError):
            raise ValueError("Reorder level must be a number")
        if level < 0:
            raise ValueError("Reorder level cannot be negative")
        return level

    @staticmethod
    def _check_rate(value) -> int:
        try:
            rate = int(value)
        except (TypeError, ValueError):
            raise ValueError(RATE_ERROR)
        if rate not in GST_RATES:
            raise ValueError(RATE_ERROR + " (the 12% and 28% slabs were withdrawn from 22 Sep 2025)")
        return rate

    def update_stock_item(self, item_id, name=None, unit=None, hsn=None, gst_rate=None, is_service=None,
                          reorder_level=None):
        """Change an item's details. A new GST rate applies to future invoices only; saved invoices keep theirs."""
        row = self.conn.execute("SELECT * FROM stock_items WHERE id=?", (item_id,)).fetchone()
        if not row:
            raise ValueError("Item not found")
        new = {"name": (name if name is not None else row["name"]).strip(),
               "unit": ((unit if unit is not None else row["unit"]).strip() or "Nos"),
               "hsn": (hsn if hsn is not None else row["hsn"]).strip(),
               "gst_rate": row["gst_rate"] if gst_rate in (None, "") else self._check_rate(gst_rate),
               "is_service": row["is_service"] if is_service is None else int(bool(is_service)),
               "reorder_level": row["reorder_level"] if reorder_level is None else self._reorder(reorder_level)}
        if not new["name"]:
            raise ValueError("Item name is required")
        try:
            self.conn.execute("UPDATE stock_items SET name=?, unit=?, hsn=?, gst_rate=?, is_service=?, reorder_level=? WHERE id=?",
                              (new["name"], new["unit"], new["hsn"], new["gst_rate"], new["is_service"],
                               new["reorder_level"], item_id))
        except sqlite3.IntegrityError:
            raise ValueError(f"Item '{new['name']}' already exists")
        self.conn.commit()

    def stock_items(self):
        return self.conn.execute("SELECT * FROM stock_items ORDER BY name").fetchall()

    def delete_stock_item(self, item_id: int):
        used = self.conn.execute("SELECT 1 FROM invoice_lines WHERE item_id=? LIMIT 1", (item_id,)).fetchone()
        if used:
            raise ValueError("This item is used in invoices and cannot be deleted")
        self.conn.execute("DELETE FROM stock_items WHERE id=?", (item_id,))
        self.conn.commit()

    # ---- vouchers ----------------------------------------------------------
    def _next_number(self, vtype: str) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(number),0)+1 AS n FROM vouchers WHERE vtype=?",
                                (vtype,)).fetchone()
        return row["n"]

    def _signed_entries(self, entries):
        signed = []
        for ledger_id, side, amount in entries:
            p = to_paise(amount)
            if p <= 0:
                raise ValueError("Every amount must be greater than zero")
            if side not in ("Dr", "Cr"):
                raise ValueError("Side must be Dr or Cr")
            if not self.get_ledger(ledger_id):
                raise ValueError(f"Unknown ledger id {ledger_id}")
            signed.append((ledger_id, p if side == "Dr" else -p))
        if len(signed) < 2:
            raise ValueError("A voucher needs at least two entries")
        diff = sum(a for _, a in signed)
        if diff != 0:
            raise ValueError(f"Voucher does not balance (difference {abs(diff) / 100:.2f})")
        return signed

    def _check_lock(self, *iso_dates):
        """Books locked up to a date (a closed financial year) cannot be added to, edited or deleted."""
        lock = self.setting("lock_date")
        if lock and any(d and d <= lock for d in iso_dates):
            raise ValueError(f"The books are locked up to {display_date(lock)} (year closed). "
                             "An administrator can change the lock date in Admin > Financial year.")

    def add_voucher(self, vtype, vdate, entries, narration="", ref="", _commit=True, cash_check="ask", allocs=None) -> int:
        """entries: [(ledger_id, 'Dr'|'Cr', amount_in_rupees), ...]. Dr total must equal Cr total.

        cash_check: 'ask' raises CashLimitError when a cash limit is broken (the caller can confirm and retry),
        'confirmed' accepts warnings unless the company blocks them, 'skip' ignores limits (historic imports).
        allocs: [(ledger_id, cost_centre_id, amount)] tags part of an income / expense line to cost centres.
        """
        iso = parse_date(vdate)
        self._check_lock(iso)
        signed = self._signed_entries(entries)
        self._check_cash(signed, iso, cash_check)
        number = self._next_number(vtype)
        cur = self.conn.execute(
            "INSERT INTO vouchers(vtype, number, date, narration, ref) VALUES (?,?,?,?,?)",
            (vtype, number, iso, narration.strip(), ref.strip()))
        vid = cur.lastrowid
        self.conn.executemany("INSERT INTO entries(voucher_id, ledger_id, amount) VALUES (?,?,?)",
                              [(vid, lid, a) for lid, a in signed])
        if allocs:
            try:
                from . import costcentres
                costcentres.set_allocs(self, vid, allocs)
            except Exception:
                if _commit:
                    self.conn.rollback()
                raise
        if _commit:
            self.conn.commit()
        return vid

    def _is_invoice(self, voucher_id: int) -> bool:
        return bool(self.conn.execute("SELECT 1 FROM invoices WHERE voucher_id=?", (voucher_id,)).fetchone())

    def update_voucher(self, voucher_id, vdate, entries, narration="", ref="", cash_check="ask", allocs=None):
        """Edit a plain voucher in place (type and number are kept). Invoices use update_invoice."""
        v = self.conn.execute("SELECT * FROM vouchers WHERE id=?", (voucher_id,)).fetchone()
        if not v:
            raise ValueError("Voucher not found")
        if self._is_invoice(voucher_id):
            raise ValueError("This is an invoice; edit it from the Invoices screen")
        iso = parse_date(vdate)
        self._check_lock(iso, v["date"])
        signed = self._signed_entries(entries)
        self._check_cash(signed, iso, cash_check, exclude_voucher=voucher_id)
        try:
            cleared = {(r["ledger_id"], r["amount"]): r["bank_date"] for r in self.conn.execute(
                "SELECT ledger_id, amount, bank_date FROM entries WHERE voucher_id=? AND bank_date IS NOT NULL", (voucher_id,))}
            self.conn.execute("UPDATE vouchers SET date=?, narration=?, ref=? WHERE id=?",
                              (iso, narration.strip(), ref.strip(), voucher_id))
            self.conn.execute("DELETE FROM entries WHERE voucher_id=?", (voucher_id,))
            self.conn.executemany("INSERT INTO entries(voucher_id, ledger_id, amount, bank_date) VALUES (?,?,?,?)",
                                  [(voucher_id, lid, a, cleared.pop((lid, a), None)) for lid, a in signed])
            from . import costcentres
            if allocs is None:                          # not given: keep the tags if they still fit the new amounts
                costcentres.revalidate(self, voucher_id)
            else:
                costcentres.set_allocs(self, voucher_id, allocs)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def get_voucher(self, voucher_id: int):
        """Everything needed to show an edit form. Invoices include their item lines."""
        v = self.conn.execute("SELECT * FROM vouchers WHERE id=?", (voucher_id,)).fetchone()
        if not v:
            raise ValueError("Voucher not found")
        out = {"id": v["id"], "vtype": v["vtype"], "number": v["number"], "date": v["date"],
               "narration": v["narration"], "ref": v["ref"], "invoice": None,
               "entries": [{"ledger_id": e["ledger_id"], "name": e["name"],
                            "side": "Dr" if e["amount"] > 0 else "Cr", "amount": abs(e["amount"]) / 100}
                           for e in self.conn.execute(
                               "SELECT e.ledger_id, e.amount, l.name FROM entries e JOIN ledgers l "
                               "ON l.id=e.ledger_id WHERE e.voucher_id=? ORDER BY e.id", (voucher_id,))]}
        from . import costcentres
        out["allocs"] = costcentres.allocs_of(self, voucher_id)
        inv = self.conn.execute("SELECT * FROM invoices WHERE voucher_id=?", (voucher_id,)).fetchone()
        if inv:
            out["invoice"] = {"kind": inv["kind"], "party_id": inv["party_id"], "pos": inv["pos"],
                              "round_off": inv["round_off"] / 100, "due_date": inv["due_date"],
                              "credit_days": inv["credit_days"], "order_id": inv["order_id"],
                              "trans_id": inv["trans_id"], "trans_mode": inv["trans_mode"], "distance": inv["distance"],
                              "veh_type": inv["veh_type"], "einv": self._einv_log(voucher_id), "tds": self._voucher_tds(voucher_id), "ship_to": inv["ship_to"],
                              "vehicle_no": inv["vehicle_no"], "transporter": inv["transporter"], "lr_no": inv["lr_no"],
                              "total": inv["total"] / 100,
                              "lines": [{"item_id": l["item_id"], "name": l["name"], "qty": l["qty"], "rate": l["rate"] / 100,
                                        "gst_rate": l["gst_rate"], "disc_pct": l["disc_pct"],
                                        "godown_id": l["godown_id"], "batch_no": l["batch_no"], "expiry": l["expiry"],
                                        "disc_amt": (l["discount"] / 100) if (l["disc_pct"] is None and l["discount"]) else None}
                                        for l in self.conn.execute(
                                            "SELECT l.*, i.name FROM invoice_lines l JOIN stock_items i ON i.id = l.item_id "
                                            "WHERE l.voucher_id=? ORDER BY l.id", (voucher_id,))]}
        return out

    def delete_voucher(self, voucher_id: int):
        row = self.conn.execute("SELECT date FROM vouchers WHERE id=?", (voucher_id,)).fetchone()
        if row:
            self._check_lock(row["date"])
            self._check_no_irn(voucher_id, "deleted")
        # Any staged bank row pointing at this voucher is released (ON DELETE SET NULL).
        self.conn.execute("DELETE FROM vouchers WHERE id=?", (voucher_id,))
        self.conn.commit()

    def vouchers(self, start=None, end=None, vtype=None):
        q = "SELECT * FROM vouchers WHERE 1=1"
        args = []
        if start:
            q += " AND date >= ?"; args.append(start)
        if end:
            q += " AND date <= ?"; args.append(end)
        if vtype:
            q += " AND vtype = ?"; args.append(vtype)
        return self.conn.execute(q + " ORDER BY date, id", args).fetchall()

    def voucher_entries(self, voucher_id: int):
        return self.conn.execute(
            "SELECT e.amount, l.name FROM entries e JOIN ledgers l ON l.id=e.ledger_id "
            "WHERE e.voucher_id=? ORDER BY e.amount DESC, e.id", (voucher_id,)).fetchall()

    # ---- balances ----------------------------------------------------------
    def balances(self, upto=None, start=None, with_opening=True):
        """{ledger_id: signed paise}. Dr positive. `start`/`upto` are inclusive ISO dates."""
        rows = self.conn.execute(
            """SELECT l.id, l.opening, COALESCE(SUM(x.amount), 0) AS movement
               FROM ledgers l LEFT JOIN (
                   SELECT e.ledger_id, e.amount FROM entries e JOIN vouchers v ON v.id = e.voucher_id
                   WHERE (:start IS NULL OR v.date >= :start) AND (:upto IS NULL OR v.date <= :upto)
               ) x ON x.ledger_id = l.id GROUP BY l.id""",
            {"start": start, "upto": upto}).fetchall()
        return {r["id"]: (r["opening"] if with_opening else 0) + r["movement"] for r in rows}

    # ---- invoices (GST) ----------------------------------------------------
    @staticmethod
    def _invoice_plan(kind):
        """(main ledger, tax ledger prefix, party side, other side) for each document kind."""
        plans = {"Sales": ("Sales", "Output", "Dr", "Cr"),
                 "Purchase": ("Purchase", "Input", "Cr", "Dr"),
                 "Credit Note": ("Sales", "Output", "Cr", "Dr"),      # sales return
                 "Debit Note": ("Purchase", "Input", "Dr", "Cr")}     # purchase return
        if kind not in plans:
            raise ValueError("Invoice kind must be one of: " + ", ".join(INVOICE_KINDS))
        return plans[kind]

    @staticmethod
    def _norm_line(line):
        """(item_id, qty, rate[, gst_rate]) or a dict -> (item_id, qty, rate, gst_rate, disc_pct, disc_amt)."""
        if isinstance(line, dict):
            return (line.get("item_id"), line.get("qty"), line.get("rate"), line.get("gst_rate"),
                    line.get("disc_pct"), line.get("disc_amt"), line.get("godown_id"), line.get("batch_no"),
                    line.get("expiry"))
        t = tuple(line) + (None,) * (9 - len(line))
        return t[:9]

    def preview_invoice_tds(self, kind, party_id, inv, tax_section, vdate=None, exclude_voucher=None):
        """Add the TDS / TCS worked out for a section to a previewed invoice (in place) and return it."""
        if tax_section in (None, "", 0, "0"):
            return inv
        from . import tds
        iso = parse_date(vdate) if vdate else date.today().isoformat()
        inv["tds"] = tds.compute(self, kind, party_id, int(tax_section), inv["taxable"], inv["total"], iso, exclude_voucher)
        return inv

    def preview_invoice(self, kind, party_id, lines, pos=None, round_off=None):
        """Work out an invoice without saving it.

        lines: [(item_id, qty, rate_rupees[, gst_rate])] or dicts that may also carry disc_pct / disc_amt.
        pos: place of supply (state code) when it differs from the party's state.
        round_off: True/False to force whole-rupee rounding on or off; None follows the company setting.
        """
        self._invoice_plan(kind)
        if not lines:
            raise ValueError("Add at least one item")
        party = self.get_ledger(party_id)
        if not party:
            raise ValueError("Select a party")
        place = (pos or "").strip()
        if place and place not in STATES:
            raise ValueError("Unknown place of supply")
        place = place or party["state"]
        intra = is_intra_state(self.setting("state"), place)
        out_lines, totals = [], dict(taxable=0, cgst=0, sgst=0, igst=0)
        for raw in lines:
            item_id, qty, rate, chosen, dpct, damt, godown, batch, expiry = self._norm_line(raw)
            item = self.conn.execute("SELECT * FROM stock_items WHERE id=?", (item_id,)).fetchone()
            if not item:
                raise ValueError("Unknown stock item")
            gst_rate = item["gst_rate"] if chosen in (None, "") else int(chosen)
            if gst_rate not in GST_RATES and gst_rate != item["gst_rate"]:
                raise ValueError(RATE_ERROR)
            qty = float(qty)
            if qty <= 0:
                raise ValueError("Quantity must be greater than zero")
            rate_p = to_paise(rate)
            if rate_p < 0:
                raise ValueError("Rate cannot be negative")
            gross = int(round(qty * rate_p))
            discount, pct_val = 0, None
            has_pct, has_amt = dpct not in (None, "", 0, "0"), damt not in (None, "", 0, "0", "0.00")
            if has_pct and has_amt:
                raise ValueError("Give a discount as a percentage or as an amount, not both")
            if has_pct:
                try:
                    pct = Decimal(str(dpct))
                except Exception:
                    raise ValueError("Discount % must be a number")
                if not 0 <= pct <= 100:
                    raise ValueError("Discount % must be between 0 and 100")
                pct_val = float(pct)
                discount = int((Decimal(gross) * pct / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            elif has_amt:
                discount = to_paise(damt)
                if not 0 <= discount <= gross:
                    raise ValueError("Discount cannot be more than the value of the line")
            taxable = gross - discount
            cg, sg, ig = compute_gst(taxable, gst_rate, intra)
            godown = int(godown) if godown not in (None, "", 0, "0") else None
            if godown is not None and not self.conn.execute("SELECT 1 FROM godowns WHERE id=?", (godown,)).fetchone():
                raise ValueError("Unknown godown")
            batch = str(batch or "").strip()[:40]
            expiry = parse_date(expiry) if expiry not in (None, "") else ""
            out_lines.append(dict(item_id=item_id, qty=qty, rate=rate_p, gst_rate=gst_rate, gross=gross,
                                  discount=discount, disc_pct=pct_val, taxable=taxable, cgst=cg, sgst=sg, igst=ig,
                                  godown_id=godown, batch_no=batch, expiry=expiry, service=bool(item["is_service"])))
            totals["taxable"] += taxable; totals["cgst"] += cg
            totals["sgst"] += sg; totals["igst"] += ig
        raw_total = sum(totals[k] for k in ("taxable", "cgst", "sgst", "igst"))
        do_round = (self.setting("round_invoices") == "1") if round_off is None else bool(round_off)
        rounding = 0
        if do_round:
            rounding = int((Decimal(raw_total) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)) * 100 - raw_total
        totals["round_off"] = rounding
        totals["total"] = raw_total + rounding
        return dict(intra_state=intra, pos=place, lines=out_lines, **totals)

    def _tax_ledger(self, prefix, tax, slab) -> int:
        """The ledger for one tax at one rate ('Output CGST 9%' for an 18% line), created under Duties & Taxes on first use.

        Companies that started before rate-wise ledgers keep their old 'Output CGST' style ledgers and history; new
        and edited invoices post to the rate-wise ones.
        """
        rate = slab / 2 if tax in ("cgst", "sgst") else slab
        name = f"{prefix} {tax.upper()} {rate:g}%"
        row = self.conn.execute("SELECT id FROM ledgers WHERE name=?", (name,)).fetchone()
        if row:
            return row["id"]
        return self.conn.execute("INSERT INTO ledgers(name, group_id) VALUES (?,?)",
                                 (name, self.group_id("Duties & Taxes"))).lastrowid

    def _invoice_entries(self, kind, party_id, inv):
        main_name, prefix, party_side, other_side = self._invoice_plan(kind)
        entries = [(party_id, party_side, inv["total"] / 100),
                   (self.ledger_id(main_name), other_side, inv["taxable"] / 100)]
        by_rate = {}                                    # tax goes to a ledger for its own rate, e.g. "Output CGST 9%"
        for l in inv["lines"]:
            for tax in ("cgst", "sgst", "igst"):
                if l[tax]:
                    key = (tax, l["gst_rate"])
                    by_rate[key] = by_rate.get(key, 0) + l[tax]
        for (tax, slab), amount in sorted(by_rate.items(), key=lambda kv: (("cgst", "sgst", "igst").index(kv[0][0]), kv[0][1])):
            entries.append((self._tax_ledger(prefix, tax, slab), other_side, amount / 100))
        t = inv.get("tds")
        if t and t["amount"]:
            from . import tds
            sec = self.conn.execute("SELECT * FROM tax_sections WHERE id=?", (t["section_id"],)).fetchone()
            led = tds.payable_ledger(self, sec)
            if t["kind"] == "TDS":                      # we owe the supplier less; the difference is owed to the government
                entries[0] = (party_id, party_side, (inv["total"] - t["amount"]) / 100)
                entries.append((led, party_side, t["amount"] / 100))
            else:                                       # the customer owes more; the extra is owed to the government
                entries[0] = (party_id, party_side, (inv["total"] + t["amount"]) / 100)
                entries.append((led, other_side, t["amount"] / 100))
        d = inv.get("round_off", 0)
        if d:       # a positive round-off raises what the party owes, so it sits with the other side; a negative one opposes it
            entries.append((self.ledger_id("Round Off"), other_side if d > 0 else party_side, abs(d) / 100))
        return entries

    def _einv_log(self, voucher_id):
        r = self.conn.execute("SELECT * FROM einvoice_log WHERE voucher_id=?", (voucher_id,)).fetchone()
        return dict(r) if r else None

    def _check_no_irn(self, voucher_id, what="changed"):
        """A document that has an IRN is locked: the portal holds it, so it must be cancelled there first."""
        r = self.conn.execute("SELECT irn FROM einvoice_log WHERE voucher_id=? AND irn<>''", (voucher_id,)).fetchone()
        if r:
            raise ValueError(f"This document has an e-invoice IRN ({r['irn'][:12]}...) and cannot be {what}. Cancel the IRN on the "
                             "e-invoice portal (allowed within 24 hours of generating it), then clear it under E-Invoice / E-Way.")

    def _voucher_tds(self, voucher_id):
        t = self.conn.execute("SELECT t.*, s.code, s.kind FROM invoice_tds t JOIN tax_sections s ON s.id=t.section_id "
                              "WHERE t.voucher_id=?", (voucher_id,)).fetchone()
        return dict(t) if t else None

    def _invoice_order(self, kind, party_id, order_id):
        """Check an invoice may be linked to this order (same side, same party) and return its id."""
        if order_id in (None, "", 0):
            return None
        o = self.conn.execute("SELECT kind, party_id, closed FROM orders WHERE id=?", (order_id,)).fetchone()
        if not o:
            raise ValueError("Order not found")
        if {"Sales Order": "Sales", "Purchase Order": "Purchase"}[o["kind"]] != kind:
            raise ValueError(f"A {kind} invoice cannot be raised against a {o['kind']}")
        if o["party_id"] != party_id:
            raise ValueError("The party must be the same as on the order")
        return int(order_id)

    @staticmethod
    def _transport(opts):
        """E-way bill transport details stored with an invoice."""
        tid = str(opts.get("trans_id") or "").strip().upper()
        if tid and not re.fullmatch(r"[0-9A-Z]{15}", tid):
            raise ValueError("Transporter ID must be the transporter's 15-character GSTIN")
        mode = str(opts.get("trans_mode") or "1")
        if mode not in ("1", "2", "3", "4"):
            raise ValueError("Mode of transport must be road, rail, air or ship")
        try:
            dist = int(opts.get("distance") or 0)
        except (TypeError, ValueError):
            raise ValueError("Distance must be a whole number of km")
        if not 0 <= dist <= 4000:
            raise ValueError("Distance must be between 0 and 4000 km")
        vt = str(opts.get("veh_type") or "R").upper()
        if vt not in ("R", "O"):
            raise ValueError("Vehicle type must be R (regular) or O (over-dimensional cargo)")
        return {"trans_id": tid, "trans_mode": mode, "distance": dist, "veh_type": vt}

    def _invoice_terms(self, party_id, iso_date, opts, kind=None):
        """Due date and shipping details to store with an invoice."""
        party = self.get_ledger(party_id)
        days = party["credit_days"] if opts.get("credit_days") in (None, "") else self._credit_days(opts["credit_days"])
        due = (date.fromisoformat(iso_date) + timedelta(days=days)).isoformat() if days else ""
        text = lambda k: str(opts.get(k) or "").strip()[:300]
        return {"credit_days": days, "due_date": due, "pos": (opts.get("pos") or "").strip(),
                "ship_to": text("ship_to"), "vehicle_no": text("vehicle_no"),
                "transporter": text("transporter"), "lr_no": text("lr_no"), **self._transport(opts),
                "order_id": self._invoice_order(kind, party_id, opts.get("order_id"))}

    def _write_invoice_rows(self, vid, kind, party_id, inv, terms):
        self.conn.execute(
            "INSERT INTO invoices(voucher_id, kind, party_id, intra_state, taxable, cgst, sgst, igst, total, round_off,"
            " due_date, credit_days, pos, ship_to, vehicle_no, transporter, lr_no, order_id, trans_id, trans_mode, distance, veh_type)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (vid, kind, party_id, int(inv["intra_state"]), inv["taxable"], inv["cgst"], inv["sgst"], inv["igst"],
             inv["total"], inv["round_off"], terms["due_date"], terms["credit_days"], terms["pos"], terms["ship_to"],
             terms["vehicle_no"], terms["transporter"], terms["lr_no"], terms["order_id"], terms["trans_id"],
             terms["trans_mode"], terms["distance"], terms["veh_type"]))
        t = inv.get("tds")
        if t:
            self.conn.execute("INSERT INTO invoice_tds(voucher_id, section_id, gross, base, rate, amount) VALUES (?,?,?,?,?,?)",
                              (vid, t["section_id"], t["gross"], t["base"], t["rate"], t["amount"]))
        self.conn.executemany(
            "INSERT INTO invoice_lines(voucher_id, item_id, qty, rate, gst_rate, taxable, cgst, sgst, igst, discount, disc_pct,"
            " godown_id, batch_no, expiry) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(vid, l["item_id"], l["qty"], l["rate"], l["gst_rate"], l["taxable"], l["cgst"], l["sgst"], l["igst"],
              l["discount"], l["disc_pct"], l["godown_id"], "" if l["service"] else l["batch_no"],
              "" if l["service"] else l["expiry"]) for l in inv["lines"]])

    def _check_stock_for(self, kind, inv, iso, exclude_voucher=None):
        """With the 'block' stock check on, sales and debit notes cannot take a godown or batch below zero."""
        if kind not in ("Sales", "Debit Note"):
            return
        from . import inventory
        main = inventory.main_godown(self)
        inventory.check_outflow(self, [(l["item_id"], l["godown_id"] or main, l["batch_no"], l["qty"])
                                       for l in inv["lines"] if not l["service"]], iso, exclude_voucher)

    def add_invoice(self, kind, vdate, party_id, lines, narration="", ref="", **opts) -> int:
        """Post a Sales / Purchase invoice or a Credit / Debit Note as a balanced voucher + stock lines.

        Options: pos, round_off, credit_days, ship_to, vehicle_no, transporter, lr_no, order_id (the order it bills),
        cost_centre (id: the sales / purchase value is charged to it),
        tax_section (id of the TDS section on a purchase / TCS section on a sale).
        A sale saved without a number gets the next one from the company's invoice prefix (if one is set).
        """
        inv = self.preview_invoice(kind, party_id, lines, pos=opts.get("pos"), round_off=opts.get("round_off"))
        self.preview_invoice_tds(kind, party_id, inv, opts.get("tax_section"), vdate)
        terms = self._invoice_terms(party_id, parse_date(vdate), opts, kind)
        self._check_lock(parse_date(vdate))
        self._check_stock_for(kind, inv, parse_date(vdate))
        try:
            vid = self.add_voucher(kind, vdate, self._invoice_entries(kind, party_id, inv),
                                   narration, ref, _commit=False, cash_check="skip")
            prefix = self.setting("invoice_prefix")
            if kind == "Sales" and prefix and not ref.strip():
                number = self.conn.execute("SELECT number FROM vouchers WHERE id=?", (vid,)).fetchone()["number"]
                self.conn.execute("UPDATE vouchers SET ref=? WHERE id=?", (f"{prefix}{number:04d}", vid))
            self._write_invoice_rows(vid, kind, party_id, inv, terms)
            self._invoice_cost_centre(vid, kind, inv, opts.get("cost_centre"))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return vid

    def _invoice_cost_centre(self, vid, kind, inv, cc_id):
        """Charge the invoice's sales / purchase value (before tax) to one cost centre. None / '' = no centre."""
        from . import costcentres
        if cc_id in (None, "", 0, "0"):
            costcentres.set_allocs(self, vid, [])
            return
        costcentres.set_allocs(self, vid, [(self.ledger_id(self._invoice_plan(kind)[0]), int(cc_id), inv["taxable"] / 100)])

    def update_invoice(self, voucher_id, vdate, party_id, lines, narration="", ref="", **opts):
        """Replace an invoice's party, items, date, reference and options. Type and number are kept."""
        row = self.conn.execute("SELECT kind FROM invoices WHERE voucher_id=?", (voucher_id,)).fetchone()
        if not row:
            raise ValueError("Invoice not found")
        self._check_no_irn(voucher_id, "edited")
        kind = row["kind"]
        inv = self.preview_invoice(kind, party_id, lines, pos=opts.get("pos"), round_off=opts.get("round_off"))
        iso = parse_date(vdate)
        if "tax_section" not in opts:                    # editing keeps the section unless told otherwise
            cur = self.conn.execute("SELECT section_id FROM invoice_tds WHERE voucher_id=?", (voucher_id,)).fetchone()
            opts["tax_section"] = cur["section_id"] if cur else None
        self.preview_invoice_tds(kind, party_id, inv, opts.get("tax_section"), iso, exclude_voucher=voucher_id)
        self._check_lock(iso, self.conn.execute("SELECT date FROM vouchers WHERE id=?", (voucher_id,)).fetchone()["date"])
        if "order_id" not in opts:                       # editing keeps the order link unless told otherwise
            opts["order_id"] = self.conn.execute("SELECT order_id FROM invoices WHERE voucher_id=?", (voucher_id,)).fetchone()[0]
        if "cost_centre" not in opts:                    # editing keeps the cost centre unless told otherwise
            cur = self.conn.execute("SELECT cc_id FROM cost_allocs WHERE voucher_id=? ORDER BY id LIMIT 1", (voucher_id,)).fetchone()
            opts["cost_centre"] = cur["cc_id"] if cur else None
        terms = self._invoice_terms(party_id, iso, opts, kind)
        self._check_stock_for(kind, inv, iso, exclude_voucher=voucher_id)
        signed = self._signed_entries(self._invoice_entries(kind, party_id, inv))
        try:
            self.conn.execute("UPDATE vouchers SET date=?, narration=?, ref=? WHERE id=?",
                              (iso, narration.strip(), ref.strip(), voucher_id))
            self.conn.execute("DELETE FROM entries WHERE voucher_id=?", (voucher_id,))
            self.conn.executemany("INSERT INTO entries(voucher_id, ledger_id, amount) VALUES (?,?,?)",
                                  [(voucher_id, lid, a) for lid, a in signed])
            self.conn.execute("DELETE FROM invoice_lines WHERE voucher_id=?", (voucher_id,))
            self.conn.execute("DELETE FROM invoice_tds WHERE voucher_id=?", (voucher_id,))
            keep_log = self._einv_log(voucher_id)           # e-way bill details survive an edit (the IRN case is refused above)
            self.conn.execute("DELETE FROM invoices WHERE voucher_id=?", (voucher_id,))
            self._write_invoice_rows(voucher_id, kind, party_id, inv, terms)
            self._invoice_cost_centre(voucher_id, kind, inv, opts["cost_centre"])
            if keep_log:
                self.conn.execute("INSERT INTO einvoice_log(voucher_id, irn, ack_no, ack_date, ewb_no, ewb_date, ewb_valid) "
                                  "VALUES (:voucher_id,:irn,:ack_no,:ack_date,:ewb_no,:ewb_date,:ewb_valid)", keep_log)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ---- bank statement staging -------------------------------------------
    def suggest_ledger(self, narration: str):
        """Return ledger id of the first matching keyword rule (longest keyword wins), else None."""
        text = narration.upper()
        best = None
        for r in self.conn.execute("SELECT keyword, ledger_id FROM bank_rules"):
            kw = r["keyword"].upper()
            if kw in text and (best is None or len(kw) > len(best[0])):
                best = (kw, r["ledger_id"])
        return best[1] if best else None

    def add_rule(self, keyword: str, ledger_id: int):
        keyword = keyword.strip()
        if not keyword:
            raise ValueError("Keyword is required")
        self.conn.execute("INSERT OR REPLACE INTO bank_rules(keyword, ledger_id) VALUES (?,?)",
                          (keyword, ledger_id))
        self.conn.commit()

    def stage_bank_transactions(self, bank_ledger_id: int, filename: str, txns, pages=None, engine: str = "",
                                opening=None):
        """Store parsed statement rows. Returns (new_count, duplicate_count).

        A fingerprint of (bank, date, narration, debit, credit, balance, occurrence-in-file)
        makes re-importing the same statement (or an overlapping one) safe.
        Rows read by OCR are stored *unverified*: they cannot be posted until a person has checked them.
        `pages` are JPEG images of the scanned pages, kept so rows can be checked against them.
        """
        source = "ocr" if any(t.source == "ocr" for t in txns) else "pdf"
        cur = self.conn.execute(
            "INSERT INTO bank_imports(bank_ledger_id, filename, source, pages, engine, opening_balance) VALUES (?,?,?,?,?,?)",
            (bank_ledger_id, Path(filename).name, source, len(pages or []), engine, opening))
        import_id = cur.lastrowid
        seen, new, dup = {}, 0, 0
        for t in txns:
            key = (bank_ledger_id, t.date, t.narration, t.debit, t.credit, t.balance)
            seen[key] = seen.get(key, 0) + 1
            fp = hashlib.sha1((repr(key) + str(seen[key])).encode()).hexdigest()
            counter = self.suggest_ledger(t.narration)
            try:
                c = self.conn.execute(
                    "INSERT INTO bank_txns(import_id, bank_ledger_id, date, narration, ref, debit, credit,"
                    " balance, uncertain, counter_ledger_id, fingerprint, source, verified, confidence, page,"
                    " y0, y1, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (import_id, bank_ledger_id, t.date, t.narration, t.ref, t.debit, t.credit,
                     t.balance, int(t.uncertain), counter, fp, t.source, 0 if t.source == "ocr" else 1,
                     t.confidence, t.page, t.y0, t.y1, t.note))
                self.conn.execute("UPDATE bank_txns SET ord = id WHERE id = ?", (c.lastrowid,))
                new += 1
            except sqlite3.IntegrityError:
                dup += 1
        if new == 0:
            self.conn.execute("DELETE FROM bank_imports WHERE id=?", (import_id,))
        else:
            for n, image in enumerate(pages or [], 1):
                self.conn.execute("INSERT INTO bank_pages(import_id, page, image) VALUES (?,?,?)", (import_id, n, image))
        self.conn.commit()
        return new, dup

    def bank_txns(self, bank_ledger_id=None, pending_only=False, import_id=None):
        q = ("SELECT t.*, l.name AS counter_name FROM bank_txns t "
             "LEFT JOIN ledgers l ON l.id = t.counter_ledger_id WHERE 1=1")
        args = []
        if bank_ledger_id:
            q += " AND t.bank_ledger_id = ?"; args.append(bank_ledger_id)
        if import_id:
            q += " AND t.import_id = ?"; args.append(import_id)
        if pending_only:
            q += " AND t.voucher_id IS NULL"
        return self.conn.execute(q + (" ORDER BY t.ord, t.id" if import_id else " ORDER BY t.date, t.id"), args).fetchall()

    # ---- verifying scanned statements --------------------------------------
    def bank_imports(self, bank_ledger_id: int):
        """One row per imported statement, newest first, with counts for the review list."""
        return self.conn.execute(
            """SELECT i.id, i.filename, i.source, i.pages, i.engine, i.imported_at,
                      i.opening_balance, i.closing_balance,
                      COUNT(t.id) AS rows,
                      SUM(CASE WHEN t.verified = 0 AND t.voucher_id IS NULL THEN 1 ELSE 0 END) AS unverified,
                      SUM(CASE WHEN t.voucher_id IS NOT NULL THEN 1 ELSE 0 END) AS posted
               FROM bank_imports i LEFT JOIN bank_txns t ON t.import_id = i.id
               WHERE i.bank_ledger_id = ? GROUP BY i.id ORDER BY i.id DESC""", (bank_ledger_id,)).fetchall()

    def bank_page(self, import_id: int, page: int):
        r = self.conn.execute("SELECT mime, image FROM bank_pages WHERE import_id=? AND page=?",
                              (import_id, page)).fetchone()
        return (r["mime"], bytes(r["image"])) if r else None

    def _editable_txn(self, txn_id: int):
        r = self.conn.execute("SELECT * FROM bank_txns WHERE id=?", (txn_id,)).fetchone()
        if not r:
            raise ValueError("Bank row not found")
        if r["voucher_id"]:
            raise ValueError("This row is already posted. Delete its voucher first if it must change.")
        return r

    @staticmethod
    def _txn_amounts(debit, credit, balance):
        d, c = to_paise(debit or "0"), to_paise(credit or "0")
        if d < 0 or c < 0:
            raise ValueError("Amounts cannot be negative")
        if (d > 0) == (c > 0):
            raise ValueError("Enter either a debit or a credit amount (not both, not neither)")
        bal = None if balance in (None, "") else to_paise(balance)
        return d, c, bal

    def update_bank_txn(self, txn_id, date, narration, debit, credit, balance=None, verify=True):
        """Correct a staged row after looking at the scan. Saving marks it verified unless verify=False."""
        self._editable_txn(txn_id)
        iso = parse_date(date)
        narration = (narration or "").strip()
        if not narration:
            raise ValueError("Narration is required")
        d, c, bal = self._txn_amounts(debit, credit, balance)
        self.conn.execute(
            "UPDATE bank_txns SET date=?, narration=?, debit=?, credit=?, balance=?, verified=?, uncertain=0 WHERE id=?",
            (iso, narration, d, c, bal, int(bool(verify)), txn_id))
        self.conn.commit()

    def add_bank_txn(self, import_id, after_txn_id, date, narration, debit, credit, balance=None, verify=True):
        """Add a row the OCR missed. It is placed right after `after_txn_id` (or first if None).
        verify=False leaves it for a person to fill in and check (used for placeholder rows)."""
        imp = self.conn.execute("SELECT * FROM bank_imports WHERE id=?", (import_id,)).fetchone()
        if not imp:
            raise ValueError("Statement not found")
        iso = parse_date(date)
        narration = (narration or "").strip()
        if not narration:
            raise ValueError("Narration is required")
        d, c, bal = self._txn_amounts(debit, credit, balance)
        page, y = 1, 0.0
        if after_txn_id:
            a = self.conn.execute("SELECT * FROM bank_txns WHERE id=? AND import_id=?", (after_txn_id, import_id)).fetchone()
            if not a:
                raise ValueError("The row to insert after was not found")
            nxt = self.conn.execute("SELECT MIN(ord) FROM bank_txns WHERE import_id=? AND ord > ?",
                                    (import_id, a["ord"])).fetchone()[0]
            order = (a["ord"] + nxt) / 2 if nxt is not None else a["ord"] + 1
            page, y = a["page"], a["y1"]
        else:
            first = self.conn.execute("SELECT MIN(ord) FROM bank_txns WHERE import_id=?", (import_id,)).fetchone()[0]
            order = (first - 1) if first is not None else 1
        fp = hashlib.sha1(f"manual|{uuid.uuid4()}".encode()).hexdigest()
        cur = self.conn.execute(
            "INSERT INTO bank_txns(import_id, bank_ledger_id, date, narration, debit, credit, balance, counter_ledger_id,"
            " fingerprint, source, verified, page, y0, y1, ord, note) VALUES (?,?,?,?,?,?,?,?,?,'manual',?,?,?,?,?,?)",
            (import_id, imp["bank_ledger_id"], iso, narration, d, c, bal, self.suggest_ledger(narration), fp,
             int(bool(verify)), page, y, y, order, "added by hand"))
        self.conn.commit()
        return cur.lastrowid

    def delete_bank_txns(self, txn_ids):
        for t in txn_ids:
            self._editable_txn(t)
        self.conn.executemany("DELETE FROM bank_txns WHERE id=?", [(t,) for t in txn_ids])
        self.conn.commit()

    def verify_bank_txns(self, txn_ids, verified=True):
        """Mark staged rows as checked by a person (or un-check them). Posted rows are left alone."""
        self.conn.executemany("UPDATE bank_txns SET verified=? WHERE id=? AND voucher_id IS NULL",
                              [(int(bool(verified)), t) for t in txn_ids])
        self.conn.commit()

    def set_import_balances(self, import_id, opening, closing):
        """Opening / closing balance as printed on the statement (blank clears)."""
        o = None if opening in (None, "") else to_paise(opening)
        c = None if closing in (None, "") else to_paise(closing)
        self.conn.execute("UPDATE bank_imports SET opening_balance=?, closing_balance=? WHERE id=?", (o, c, import_id))
        self.conn.commit()

    def reconcile(self, import_id: int):
        """Check a statement's running balance row by row, in statement order.

        A row is OK when previous balance + credit - debit equals its printed balance. For a row that is not
        OK we say what would fix it: its balance, its amount, or a missing row before it.
        """
        imp = self.conn.execute("SELECT * FROM bank_imports WHERE id=?", (import_id,)).fetchone()
        if not imp:
            raise ValueError("Statement not found")
        rows = self.conn.execute("SELECT * FROM bank_txns WHERE import_id=? ORDER BY ord, id", (import_id,)).fetchall()
        opening, inferred = imp["opening_balance"], False
        prev = opening
        out, ok_n, bad_n, unchecked, debits, credits = [], 0, 0, 0, 0, 0
        for r in rows:
            net = r["credit"] - r["debit"]
            debits += r["debit"]
            credits += r["credit"]
            item = {"id": r["id"], "ok": None}
            if r["balance"] is None:
                prev = None if prev is None else prev + net
                unchecked += 1
            elif prev is None:                       # first row and no opening balance: it becomes the anchor
                if opening is None:
                    opening, inferred = r["balance"] - net, True
                prev = r["balance"]
                unchecked += 1
            else:
                expected = prev + net
                if expected == r["balance"]:
                    item["ok"] = True
                    ok_n += 1
                else:
                    bad_n += 1
                    delta = r["balance"] - prev
                    missing = delta - net
                    item.update(ok=False, expected=expected,
                                fix_amount=({"side": "credit" if delta > 0 else "debit", "amount": abs(delta)}
                                            if delta else None),
                                missing_row=({"side": "credit" if missing > 0 else "debit", "amount": abs(missing)}
                                             if missing else None))
                prev = r["balance"]
            out.append(item)
        computed = None if opening is None else opening + credits - debits
        stated = imp["closing_balance"]
        return {"rows": out, "ok": ok_n, "bad": bad_n, "unchecked": unchecked, "debit_total": debits,
                "credit_total": credits, "opening": opening, "opening_inferred": inferred,
                "closing_computed": computed, "closing_stated": stated,
                "closing_diff": None if stated is None or computed is None else stated - computed}

    def verify_reconciled(self, import_id: int) -> int:
        """Mark every unverified row whose running balance adds up as verified. Returns how many."""
        rec = self.reconcile(import_id)
        ok_ids = {x["id"] for x in rec["rows"] if x["ok"] is True}
        todo = [r["id"] for r in self.conn.execute(
            "SELECT id FROM bank_txns WHERE import_id=? AND verified=0 AND voucher_id IS NULL", (import_id,))
            if r["id"] in ok_ids]
        self.verify_bank_txns(todo, True)
        return len(todo)

    def set_txn_ledger(self, txn_id: int, ledger_id, learn_keyword: str = ""):
        """Assign a counter ledger to a staged row. Optionally learn a keyword rule and apply it
        to other pending rows that have no ledger yet."""
        self.conn.execute("UPDATE bank_txns SET counter_ledger_id=? WHERE id=? AND voucher_id IS NULL",
                          (ledger_id, txn_id))
        if learn_keyword.strip() and ledger_id:
            self.add_rule(learn_keyword, ledger_id)
            self.conn.execute(
                "UPDATE bank_txns SET counter_ledger_id=? WHERE voucher_id IS NULL "
                "AND counter_ledger_id IS NULL AND UPPER(narration) LIKE ?",
                (ledger_id, f"%{learn_keyword.strip().upper()}%"))
        self.conn.commit()

    # ---- godowns and the stock journal -----------------------------------------
    def godowns(self):
        return self.conn.execute("SELECT * FROM godowns ORDER BY (name <> 'Main Location'), name").fetchall()

    def add_godown(self, name) -> int:
        name = (name or "").strip()
        if not name:
            raise ValueError("Godown name is required")
        try:
            cur = self.conn.execute("INSERT INTO godowns(name) VALUES (?)", (name,))
        except sqlite3.IntegrityError:
            raise ValueError(f"Godown '{name}' already exists")
        self.conn.commit()
        return cur.lastrowid

    def delete_godown(self, godown_id):
        row = self.conn.execute("SELECT name FROM godowns WHERE id=?", (godown_id,)).fetchone()
        if not row:
            raise ValueError("Godown not found")
        if row["name"] == "Main Location":
            raise ValueError("The Main Location cannot be deleted")
        used = self.conn.execute(
            """SELECT 1 FROM invoice_lines WHERE godown_id=:g UNION SELECT 1 FROM stock_moves WHERE godown_id=:g OR to_godown_id=:g
               UNION SELECT 1 FROM opening_godown WHERE godown_id=:g""", {"g": godown_id}).fetchone()
        if used:
            raise ValueError("This godown has stock movements and cannot be deleted")
        self.conn.execute("DELETE FROM godowns WHERE id=?", (godown_id,))
        self.conn.commit()

    def _move_number(self, kind):
        return (self.conn.execute("SELECT COALESCE(MAX(number), 0) FROM stock_moves WHERE kind=?", (kind,)).fetchone()[0]) + 1

    def _stock_item_for_move(self, item_id):
        it = self.conn.execute("SELECT * FROM stock_items WHERE id=?", (item_id,)).fetchone()
        if not it:
            raise ValueError("Unknown stock item")
        if it["is_service"]:
            raise ValueError("Services are not held in stock")
        return it

    def _godown_for_move(self, godown_id, what="godown"):
        if not self.conn.execute("SELECT 1 FROM godowns WHERE id=?", (godown_id,)).fetchone():
            raise ValueError(f"Choose the {what}")
        return int(godown_id)

    @staticmethod
    def _move_qty(qty, signed=False):
        try:
            q = float(qty)
        except (TypeError, ValueError):
            raise ValueError("Enter a quantity")
        if q == 0 or (q < 0 and not signed):
            raise ValueError("Quantity must be greater than zero")
        return q

    def add_stock_transfer(self, vdate, item_id, qty, from_godown, to_godown, narration="") -> int:
        """Move quantity from one godown to another. No accounting entry and no change in value."""
        from . import inventory
        iso = parse_date(vdate)
        self._check_lock(iso)
        self._stock_item_for_move(item_id)
        src, dst = self._godown_for_move(from_godown, "godown to move from"), self._godown_for_move(to_godown, "godown to move to")
        if src == dst:
            raise ValueError("Choose two different godowns")
        q = self._move_qty(qty)
        inventory.check_outflow(self, [(item_id, src, "", q)], iso)
        cur = self.conn.execute(
            "INSERT INTO stock_moves(kind, number, date, item_id, qty, godown_id, to_godown_id, narration) VALUES (?,?,?,?,?,?,?,?)",
            ("Transfer", self._move_number("Transfer"), iso, item_id, q, src, dst, (narration or "").strip()))
        self.conn.commit()
        return cur.lastrowid

    def add_stock_adjustment(self, vdate, item_id, qty, godown, batch_no="", narration="") -> int:
        """Add (positive) or remove (negative) quantity: damage, theft, found stock, a physical count correction.

        It is valued at the item's average cost, so a loss lowers closing stock and therefore profit.
        """
        from . import inventory
        iso = parse_date(vdate)
        self._check_lock(iso)
        self._stock_item_for_move(item_id)
        g = self._godown_for_move(godown)
        q = self._move_qty(qty, signed=True)
        batch = (batch_no or "").strip()[:40]
        if q < 0:
            inventory.check_outflow(self, [(item_id, g, batch, -q)], iso)
        cur = self.conn.execute(
            "INSERT INTO stock_moves(kind, number, date, item_id, qty, godown_id, batch_no, narration) VALUES (?,?,?,?,?,?,?,?)",
            ("Adjustment", self._move_number("Adjustment"), iso, item_id, q, g, batch, (narration or "").strip()))
        self.conn.commit()
        return cur.lastrowid

    def stock_moves(self):
        return self.conn.execute(
            """SELECT m.*, i.name AS item, i.unit, g.name AS godown, t.name AS to_godown FROM stock_moves m
               JOIN stock_items i ON i.id=m.item_id JOIN godowns g ON g.id=m.godown_id LEFT JOIN godowns t ON t.id=m.to_godown_id
               ORDER BY m.date DESC, m.id DESC""").fetchall()

    def delete_stock_move(self, move_id):
        row = self.conn.execute("SELECT * FROM stock_moves WHERE id=?", (move_id,)).fetchone()
        if not row:
            raise ValueError("Stock journal entry not found")
        self._check_lock(row["date"])
        self.conn.execute("DELETE FROM stock_moves WHERE id=?", (move_id,))
        self.conn.commit()

    def add_opening_batch(self, item_id, batch_no, qty, expiry=""):
        """Batch balance brought forward. The item's opening quantity is not changed; this only labels part of it."""
        self._stock_item_for_move(item_id)
        batch = (batch_no or "").strip()[:40]
        if not batch:
            raise ValueError("Batch number is required")
        q = self._move_qty(qty)
        try:
            self.conn.execute("INSERT INTO batch_opening(item_id, batch_no, expiry, qty) VALUES (?,?,?,?)",
                              (item_id, batch, parse_date(expiry) if expiry else "", q))
        except sqlite3.IntegrityError:
            raise ValueError(f"Opening batch {batch} already exists for this item")
        self.conn.commit()

    # ---- financial year close ------------------------------------------------
    def year_close_plan(self, end):
        """What a year-end close would carry into the next year's company file. Changes nothing."""
        import re
        from . import reports
        iso = parse_date(end)
        bal = self.balances(upto=iso)
        leds = self.ledgers()
        nominal = sum(bal.get(l["id"], 0) for l in leds if l["nature"] in ("Income", "Expense"))
        closing = reports.stock_value(self, iso)
        profit = -nominal + closing - reports.stock_value(self, "1900-01-01")
        carried = {l["id"]: bal.get(l["id"], 0) for l in leds if l["nature"] in ("Asset", "Liability")}
        # Everything the old year earned moves into one retained-earnings ledger so the new books start balanced.
        residual = sum(carried.values()) - profit + closing
        warnings = []
        if residual:
            warnings.append(f"The old year's opening balances were out of balance by {fmt(abs(residual))}; "
                            "this difference is carried over as it is. Check the Balance Sheet.")
        for l in leds:
            if l["group_name"] == "Suspense A/c" or l["name"] == "Suspense A/c":
                if carried.get(l["id"]):
                    warnings.append("Suspense A/c still has a balance; clear it before closing if you can.")
        open_bank = self.conn.execute(
            """SELECT COUNT(*) FROM entries e JOIN vouchers v ON v.id=e.voucher_id JOIN ledgers l ON l.id=e.ledger_id
               JOIN groups g ON g.id=l.group_id WHERE g.name='Bank Accounts' AND v.date<=? AND (e.bank_date IS NULL OR e.bank_date>?)""",
            (iso, iso)).fetchone()[0]
        if open_bank:
            warnings.append(f"{open_bank} bank entr{'y is' if open_bank == 1 else 'ies are'} not reconciled. The new year opens with the "
                            "books balance, so reconcile first if the bank balance should match.")
        pending = self.conn.execute("SELECT COUNT(*) FROM bank_txns WHERE voucher_id IS NULL AND date<=?", (iso,)).fetchone()[0]
        if pending:
            warnings.append(f"{pending} imported bank statement row(s) are not posted yet.")
        name = self.setting("name")
        y = date.fromisoformat(iso).year
        label = f"{y}-{(y + 1) % 100:02d}"
        base = re.sub(r"\s*\b\d{4}-\d{2}\b\s*$", "", name)
        return {"end": iso, "profit": profit, "stock_value": closing, "retained": profit, "warnings": warnings,
                "ledgers": len(leds), "balance_ledgers": len(carried),
                "items": len(self.stock_items()), "suggested_name": f"{base} {label}".strip()}

    def close_year(self, end, new_name, lock=True):
        """Create next year's company file: balance-sheet ledgers and stock carried forward at their closing figures.

        Income and expense ledgers open at nil; the year's profit goes to the 'Profit & Loss A/c (b/f)' ledger under
        Reserves & Surplus. Masters, settings and bank rules are copied. This company is not changed, except that the
        books are locked up to the year end (so nothing slips in behind the closing figures) unless lock is False.
        """
        from . import reports
        plan = self.year_close_plan(end)
        iso = plan["end"]
        bal = self.balances(upto=iso)
        new = Books.create(new_name, self.setting("state"), self.setting("gstin"))
        try:
            nc = new.conn
            values = {k: v for k, v in self.settings().items() if k not in ("name", "lock_date") and v}
            if values:
                new.set_settings(values)
            retained = "Profit & Loss A/c (b/f)"
            ids = {}
            for l in self.ledgers():
                opening = bal.get(l["id"], 0) if l["nature"] in ("Asset", "Liability") else 0
                if l["name"] == retained:
                    opening -= plan["profit"]
                row = nc.execute("SELECT id FROM ledgers WHERE name=?", (l["name"],)).fetchone()
                if row:
                    nc.execute("UPDATE ledgers SET opening=?, gstin=?, state=?, credit_days=?, pan=?, address=?, city=?, pincode=? WHERE id=?",
                               (opening, l["gstin"], l["state"], l["credit_days"], l["pan"], l["address"], l["city"], l["pincode"],
                                row["id"]))
                    ids[l["id"]] = row["id"]
                else:
                    ids[l["id"]] = nc.execute(
                        "INSERT INTO ledgers(name, group_id, opening, gstin, state, credit_days, pan, address, city, pincode)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (l["name"], new.group_id(l["group_name"]), opening, l["gstin"], l["state"], l["credit_days"],
                         l["pan"], l["address"], l["city"], l["pincode"])).lastrowid
            row = nc.execute("SELECT id, opening FROM ledgers WHERE name=?", (retained,)).fetchone()
            if row:
                if not any(l["name"] == retained for l in self.ledgers()):
                    nc.execute("UPDATE ledgers SET opening=? WHERE id=?", (row["opening"] - plan["profit"], row["id"]))
            else:
                nc.execute("INSERT INTO ledgers(name, group_id, opening) VALUES (?,?,?)",
                           (retained, new.group_id("Reserves & Surplus"), -plan["profit"]))
            # TDS / TCS sections (as edited) and each party's default section carry over by code
            for s in self.conn.execute("SELECT * FROM tax_sections"):
                nc.execute("DELETE FROM tax_sections WHERE code=?", (s["code"],))
                nc.execute("INSERT INTO tax_sections(kind, code, name, rate, rate_nopan, th_single, th_annual, on_total, on_excess, active)"
                           " VALUES (?,?,?,?,?,?,?,?,?,?)", (s["kind"], s["code"], s["name"], s["rate"], s["rate_nopan"],
                                                             s["th_single"], s["th_annual"], s["on_total"], s["on_excess"], s["active"]))
            for l in self.conn.execute("SELECT l.name, s.code FROM ledgers l JOIN tax_sections s ON s.id=l.tax_section_id"):
                nc.execute("UPDATE ledgers SET tax_section_id=(SELECT id FROM tax_sections WHERE code=?) WHERE name=?",
                           (l["code"], l["name"]))
            positions = {p[0]["id"]: p for p in reports.stock_positions(self, iso)}
            item_map = {}
            for it in self.stock_items():
                p = positions.get(it["id"])
                qty, val = (p[3], p[5]) if p else (0, 0)
                new_item = nc.execute(
                    "INSERT INTO stock_items(name, unit, hsn, gst_rate, opening_qty, opening_value, is_service, reorder_level) "
                    "VALUES (?,?,?,?,?,?,?,?)", (it["name"], it["unit"], it["hsn"], it["gst_rate"], qty, val, it["is_service"],
                                                 it["reorder_level"])).lastrowid
                item_map[it["id"]] = new_item
            from . import inventory
            for c in self.conn.execute("SELECT * FROM cost_centres ORDER BY id"):       # parents were made before their children
                nc.execute("INSERT INTO cost_centres(id, name, parent_id) VALUES (?,?,?)", (c["id"], c["name"], c["parent_id"]))
            for g in self.godowns():
                nc.execute("INSERT OR IGNORE INTO godowns(name) VALUES (?)", (g["name"],))
            new_gods = {r["name"]: r["id"] for r in nc.execute("SELECT id, name FROM godowns")}
            old_gods = {g["id"]: g["name"] for g in self.godowns()}
            main = inventory.main_godown(self)
            for (old_item, gid), q in inventory.godown_balances(self, iso).items():
                if gid != main and abs(q) > 1e-9 and old_item in item_map:      # the Main Location is the remainder
                    nc.execute("INSERT INTO opening_godown(item_id, godown_id, qty) VALUES (?,?,?)",
                               (item_map[old_item], new_gods[old_gods[gid]], q))
            for (old_item, batch), (q, exp) in inventory.batch_balances(self, iso).items():
                if q > 1e-9 and old_item in item_map:
                    nc.execute("INSERT INTO batch_opening(item_id, batch_no, expiry, qty) VALUES (?,?,?,?)",
                               (item_map[old_item], batch, exp, q))
            for r in self.conn.execute("SELECT keyword, ledger_id FROM bank_rules"):
                if r["ledger_id"] in ids:
                    nc.execute("INSERT OR IGNORE INTO bank_rules(keyword, ledger_id) VALUES (?,?)", (r["keyword"], ids[r["ledger_id"]]))
            nc.commit()
            slug = new.path.stem
        finally:
            new.close()
        if lock:
            self.set_settings({"lock_date": iso})
        return {**plan, "slug": slug, "name": new_name, "locked": bool(lock)}

    # ---- bank reconciliation (BRS) ------------------------------------------
    def _bank_ledger(self, ledger_id):
        led = self.get_ledger(ledger_id) if ledger_id else None
        if not led or led["group_name"] != "Bank Accounts":
            raise ValueError("Choose a bank account ledger")
        return led

    def recon_items(self, ledger_id, as_on):
        """Every entry on a bank ledger up to a date, with the date the bank cleared it (None = still uncleared)."""
        self._bank_ledger(ledger_id)
        rows = self.conn.execute(
            """SELECT e.id AS entry_id, e.amount, e.bank_date, v.id AS voucher_id, v.date, v.vtype, v.number, v.ref,
                      (SELECT group_concat(l2.name, ', ') FROM entries e2 JOIN ledgers l2 ON l2.id = e2.ledger_id
                        WHERE e2.voucher_id = v.id AND e2.id <> e.id) AS particulars
               FROM entries e JOIN vouchers v ON v.id = e.voucher_id
               WHERE e.ledger_id = ? AND v.date <= ? ORDER BY v.date, v.id, e.id""",
            (ledger_id, parse_date(as_on))).fetchall()
        return [dict(r) for r in rows]

    def recon_summary(self, ledger_id, as_on):
        """Balance as per books, the entries the bank has not cleared by that date, and the balance as per bank.

        The opening balance is taken as agreed with the bank. Dr = money in the books but not yet credited by
        the bank (deposits in transit); Cr = payments in the books the bank has not yet paid (cheques issued).
        """
        iso = parse_date(as_on)
        led = self._bank_ledger(ledger_id)
        items = self.recon_items(ledger_id, iso)
        books = led["opening"] + sum(i["amount"] for i in items)
        pending = [i for i in items if not i["bank_date"] or i["bank_date"] > iso]
        deposits = sum(i["amount"] for i in pending if i["amount"] > 0)
        issued = -sum(i["amount"] for i in pending if i["amount"] < 0)
        return {"ledger": led["name"], "books": books, "deposits_in_transit": deposits, "payments_pending": issued,
                "bank": books - deposits + issued, "pending": pending, "items": items}

    def set_bank_date(self, entry_ids, bank_date):
        """Mark entries cleared on a date, or (blank date) mark them uncleared again. Returns how many changed."""
        iso = parse_date(bank_date) if bank_date else None
        n = 0
        for eid in entry_ids:
            row = self.conn.execute(
                "SELECT l.name, g.name AS grp FROM entries e JOIN ledgers l ON l.id = e.ledger_id "
                "JOIN groups g ON g.id = l.group_id WHERE e.id = ?", (eid,)).fetchone()
            if not row or row["grp"] != "Bank Accounts":
                raise ValueError("Only bank account entries can be reconciled")
            self.conn.execute("UPDATE entries SET bank_date=? WHERE id=?", (iso, eid))
            n += 1
        self.conn.commit()
        return n

    def auto_match(self, ledger_id, window_days=7):
        """Match uncleared book entries with imported, still-unbooked statement rows of the same amount and direction.

        The statement date within `window_days` of the voucher date and closest wins; a row is used once. A matched
        entry is cleared on the statement date and the statement row is marked as booked against that voucher, so it
        cannot be posted a second time. Returns the number matched.
        """
        self._bank_ledger(ledger_id)
        entries = [i for i in self.recon_items(ledger_id, "31-12-9999") if not i["bank_date"]]
        linked = {r[0] for r in self.conn.execute("SELECT voucher_id FROM bank_txns WHERE voucher_id IS NOT NULL")}
        txns = [dict(t) for t in self.conn.execute(
            "SELECT * FROM bank_txns WHERE bank_ledger_id=? AND voucher_id IS NULL AND verified=1 ORDER BY date, id",
            (ledger_id,))]
        used, matched = set(), 0
        for e in entries:
            if e["voucher_id"] in linked:
                continue
            want_credit = e["amount"] > 0                       # money into the bank = a deposit = a statement credit
            best = None
            for t in txns:
                if t["id"] in used or (t["credit"] if want_credit else t["debit"]) != abs(e["amount"]):
                    continue
                gap = abs((date.fromisoformat(t["date"]) - date.fromisoformat(e["date"])).days)
                if gap <= window_days and (best is None or gap < best[0]):
                    best = (gap, t)
            if not best:
                continue
            t = best[1]
            used.add(t["id"]); linked.add(e["voucher_id"])
            others = self.conn.execute("SELECT ledger_id FROM entries WHERE voucher_id=? AND id<>?",
                                       (e["voucher_id"], e["entry_id"])).fetchall()
            self.conn.execute("UPDATE entries SET bank_date=? WHERE id=?", (t["date"], e["entry_id"]))
            self.conn.execute("UPDATE bank_txns SET voucher_id=?, counter_ledger_id=COALESCE(counter_ledger_id, ?) WHERE id=?",
                              (e["voucher_id"], others[0]["ledger_id"] if len(others) == 1 else None, t["id"]))
            matched += 1
        self.conn.commit()
        return matched

    def post_bank_transactions(self, txn_ids, use_suspense: bool = False):
        """Create Payment/Receipt vouchers for staged rows. Returns (posted, skipped).

        Withdrawal -> Payment: Dr counter ledger, Cr bank.   Deposit -> Receipt: Dr bank, Cr counter.
        Rows with no ledger are skipped unless use_suspense, which books them to 'Suspense A/c'.
        """
        suspense = self.ledger_id("Suspense A/c")
        posted = skipped = 0
        try:
            for tid in txn_ids:
                t = self.conn.execute("SELECT * FROM bank_txns WHERE id=?", (tid,)).fetchone()
                if not t or t["voucher_id"] or not t["verified"]:      # scanned rows need a person's check first
                    skipped += 1
                    continue
                counter = t["counter_ledger_id"] or (suspense if use_suspense else None)
                if not counter:
                    skipped += 1
                    continue
                if t["debit"] > 0:
                    vtype, entries, amt = "Payment", [(counter, "Dr"), (t["bank_ledger_id"], "Cr")], t["debit"]
                else:
                    vtype, entries, amt = "Receipt", [(t["bank_ledger_id"], "Dr"), (counter, "Cr")], t["credit"]
                vid = self.add_voucher(vtype, t["date"], [(l, s, amt / 100) for l, s in entries],
                                       narration=t["narration"], ref=t["ref"], _commit=False, cash_check="confirmed")
                self.conn.execute("UPDATE bank_txns SET voucher_id=?, counter_ledger_id=? WHERE id=?",
                                  (vid, counter, tid))
                self.conn.execute("UPDATE entries SET bank_date=? WHERE voucher_id=? AND ledger_id=?",
                                  (t["date"], vid, t["bank_ledger_id"]))
                posted += 1
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return posted, skipped
