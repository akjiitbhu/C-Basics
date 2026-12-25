"""SQLite schema and company (customer) file management.

Each customer company lives in its own SQLite file, so one customer's data is
physically separate from another's: simple backup, copy and privacy.
"""
import os
import re
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    parent_id INTEGER REFERENCES groups(id),
    nature TEXT NOT NULL CHECK (nature IN ('Asset','Liability','Income','Expense'))
);

CREATE TABLE IF NOT EXISTS ledgers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    group_id INTEGER NOT NULL REFERENCES groups(id),
    opening INTEGER NOT NULL DEFAULT 0,        -- paise, Dr positive / Cr negative
    gstin TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',            -- 2-digit GST state code
    credit_days INTEGER NOT NULL DEFAULT 0,    -- default payment terms for invoices to/from this party
    pan TEXT NOT NULL DEFAULT '',
    tax_section_id INTEGER,                    -- the TDS / TCS section suggested on this party's invoices
    address TEXT NOT NULL DEFAULT '',          -- needed for e-invoice / e-way bill JSON
    city TEXT NOT NULL DEFAULT '',
    pincode TEXT NOT NULL DEFAULT ''
);

-- What the e-invoice and e-way bill portals returned for a document (entered by hand: this program works offline).
CREATE TABLE IF NOT EXISTS einvoice_log (
    voucher_id INTEGER PRIMARY KEY REFERENCES invoices(voucher_id) ON DELETE CASCADE,
    irn TEXT NOT NULL DEFAULT '',
    ack_no TEXT NOT NULL DEFAULT '',
    ack_date TEXT NOT NULL DEFAULT '',
    ewb_no TEXT NOT NULL DEFAULT '',
    ewb_date TEXT NOT NULL DEFAULT '',
    ewb_valid TEXT NOT NULL DEFAULT ''
);

-- TDS (purchases) and TCS (sales): editable sections and what each invoice deducted or collected.
CREATE TABLE IF NOT EXISTS tax_sections (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                        -- 'TDS' | 'TCS'
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    rate REAL NOT NULL,                        -- percent
    rate_nopan REAL NOT NULL,                  -- percent when the party has no PAN
    th_single INTEGER NOT NULL DEFAULT 0,      -- paise: a single bill above this is chargeable
    th_annual INTEGER NOT NULL DEFAULT 0,      -- paise: yearly total above this is chargeable
    on_total INTEGER NOT NULL DEFAULT 0,       -- 1 = work on the invoice total (with GST), 0 = on the taxable value
    on_excess INTEGER NOT NULL DEFAULT 0,      -- 1 = tax only the part above the annual threshold
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS invoice_tds (
    voucher_id INTEGER PRIMARY KEY REFERENCES invoices(voucher_id) ON DELETE CASCADE,
    section_id INTEGER NOT NULL REFERENCES tax_sections(id),
    gross INTEGER NOT NULL,                    -- paise counted towards the threshold
    base INTEGER NOT NULL,                     -- paise the tax was actually worked on
    rate REAL NOT NULL,
    amount INTEGER NOT NULL                    -- paise deducted / collected
);

CREATE TABLE IF NOT EXISTS vouchers (
    id INTEGER PRIMARY KEY,
    vtype TEXT NOT NULL,
    number INTEGER NOT NULL,
    date TEXT NOT NULL,                        -- ISO yyyy-mm-dd
    narration TEXT NOT NULL DEFAULT '',
    ref TEXT NOT NULL DEFAULT '',
    UNIQUE (vtype, number)
);
CREATE INDEX IF NOT EXISTS idx_vouchers_date ON vouchers(date);

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    ledger_id INTEGER NOT NULL REFERENCES ledgers(id),
    -- paise, Dr positive / Cr negative
    amount INTEGER NOT NULL,
    -- bank reconciliation: date the bank cleared this entry (NULL = not yet)
    bank_date TEXT
);
CREATE INDEX IF NOT EXISTS idx_entries_voucher ON entries(voucher_id);
CREATE INDEX IF NOT EXISTS idx_entries_ledger ON entries(ledger_id);

CREATE TABLE IF NOT EXISTS stock_items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    unit TEXT NOT NULL DEFAULT 'Nos',
    hsn TEXT NOT NULL DEFAULT '',
    gst_rate INTEGER NOT NULL DEFAULT 18,
    opening_qty REAL NOT NULL DEFAULT 0,
    opening_value INTEGER NOT NULL DEFAULT 0,  -- paise
    is_service INTEGER NOT NULL DEFAULT 0,     -- services (freight, packing, labour...) carry GST but no stock
    reorder_level REAL NOT NULL DEFAULT 0      -- the Reorder Report lists the item at or below this quantity
);

-- Inventory depth: locations, batches, and the stock journal (transfers and adjustments).
-- Orders: Sales / Purchase Orders and the Delivery / Receipt Notes against them. They do not post to the books.
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                        -- 'Sales Order' | 'Purchase Order'
    number INTEGER NOT NULL,
    date TEXT NOT NULL,
    party_id INTEGER NOT NULL REFERENCES ledgers(id),
    due_date TEXT NOT NULL DEFAULT '',
    narration TEXT NOT NULL DEFAULT '',
    ref TEXT NOT NULL DEFAULT '',              -- the party's own order number
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS order_lines (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL REFERENCES stock_items(id),
    qty REAL NOT NULL,
    rate INTEGER NOT NULL DEFAULT 0,
    disc_pct REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS order_notes (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                        -- 'Delivery Note' | 'Receipt Note'
    number INTEGER NOT NULL,
    date TEXT NOT NULL,
    narration TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS note_lines (
    id INTEGER PRIMARY KEY,
    note_id INTEGER NOT NULL REFERENCES order_notes(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL REFERENCES stock_items(id),
    qty REAL NOT NULL
);

-- GSTR-2B reconciliation: an imported monthly statement and how each document matches the books.
CREATE TABLE IF NOT EXISTS gstr2b_imports (
    id INTEGER PRIMARY KEY,
    period TEXT NOT NULL UNIQUE,               -- 'YYYY-MM'
    filename TEXT NOT NULL DEFAULT '',
    gstin TEXT NOT NULL DEFAULT '',
    skipped TEXT NOT NULL DEFAULT '{}',        -- sections in the file that are not reconciled, with counts (JSON)
    imported_at TEXT NOT NULL
);
-- Cost centres: income and expense can be tagged to a project, branch, department or vehicle.
CREATE TABLE IF NOT EXISTS cost_centres (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    parent_id INTEGER REFERENCES cost_centres(id)
);
-- Part of one voucher line (a ledger's entry) charged to a cost centre. Signed like entries: Dr positive, Cr negative.
CREATE TABLE IF NOT EXISTS cost_allocs (
    id INTEGER PRIMARY KEY,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    ledger_id INTEGER NOT NULL REFERENCES ledgers(id),
    cc_id INTEGER NOT NULL REFERENCES cost_centres(id),
    amount INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cost_allocs_cc ON cost_allocs(cc_id);
CREATE INDEX IF NOT EXISTS idx_cost_allocs_voucher ON cost_allocs(voucher_id);

-- Budgets: planned income and expense per ledger (and optionally cost centre) for each month of a period.
CREATE TABLE IF NOT EXISTS budgets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    start TEXT NOT NULL,
    end TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_lines (
    id INTEGER PRIMARY KEY,
    budget_id INTEGER NOT NULL REFERENCES budgets(id) ON DELETE CASCADE,
    ledger_id INTEGER NOT NULL REFERENCES ledgers(id),
    cc_id INTEGER NOT NULL DEFAULT 0,          -- 0 = the whole company
    month TEXT NOT NULL,                       -- YYYY-MM
    amount INTEGER NOT NULL,                   -- paise, positive: the planned expense or income
    UNIQUE (budget_id, ledger_id, cc_id, month)
);

CREATE TABLE IF NOT EXISTS gstr2b_docs (
    id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES gstr2b_imports(id) ON DELETE CASCADE,
    ctin TEXT NOT NULL,
    supplier TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,                        -- 'Invoice' | 'Credit Note' | 'Debit Note'
    number TEXT NOT NULL,
    date TEXT NOT NULL,
    value INTEGER NOT NULL DEFAULT 0,
    taxable INTEGER NOT NULL DEFAULT 0,
    igst INTEGER NOT NULL DEFAULT 0, cgst INTEGER NOT NULL DEFAULT 0, sgst INTEGER NOT NULL DEFAULT 0, cess INTEGER NOT NULL DEFAULT 0,
    itc TEXT NOT NULL DEFAULT 'Y',             -- 'Y' = ITC available, 'N' = not available
    reason TEXT NOT NULL DEFAULT '',
    reverse INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'Missing in books',
    voucher_id INTEGER REFERENCES vouchers(id) ON DELETE SET NULL,
    reason_note TEXT NOT NULL DEFAULT '',
    manual INTEGER NOT NULL DEFAULT 0          -- 1 = matched by hand: automatic matching leaves it alone
);

CREATE TABLE IF NOT EXISTS godowns (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS opening_godown (            -- opening stock held outside the Main Location
    item_id INTEGER NOT NULL REFERENCES stock_items(id) ON DELETE CASCADE,
    godown_id INTEGER NOT NULL REFERENCES godowns(id),
    qty REAL NOT NULL,
    PRIMARY KEY (item_id, godown_id)
);
CREATE TABLE IF NOT EXISTS batch_opening (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES stock_items(id) ON DELETE CASCADE,
    batch_no TEXT NOT NULL,
    expiry TEXT NOT NULL DEFAULT '',
    qty REAL NOT NULL,
    UNIQUE (item_id, batch_no)
);
CREATE TABLE IF NOT EXISTS stock_moves (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                        -- 'Transfer' (godown to godown) | 'Adjustment' (quantity in or out)
    number INTEGER NOT NULL,
    date TEXT NOT NULL,
    item_id INTEGER NOT NULL REFERENCES stock_items(id),
    qty REAL NOT NULL,                         -- transfers: positive; adjustments: signed (+ found, - lost)
    godown_id INTEGER NOT NULL REFERENCES godowns(id),     -- from godown / the godown adjusted
    to_godown_id INTEGER REFERENCES godowns(id),
    batch_no TEXT NOT NULL DEFAULT '',
    narration TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS invoices (
    voucher_id INTEGER PRIMARY KEY REFERENCES vouchers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                        -- Sales | Purchase | Credit Note | Debit Note
    party_id INTEGER NOT NULL REFERENCES ledgers(id),
    intra_state INTEGER NOT NULL,
    taxable INTEGER NOT NULL,
    cgst INTEGER NOT NULL, sgst INTEGER NOT NULL, igst INTEGER NOT NULL,
    total INTEGER NOT NULL,                    -- after round-off
    round_off INTEGER NOT NULL DEFAULT 0,      -- paise added to reach a whole rupee (may be negative)
    due_date TEXT NOT NULL DEFAULT '',
    credit_days INTEGER NOT NULL DEFAULT 0,
    pos TEXT NOT NULL DEFAULT '',              -- place of supply (state code) when it differs from the party's state
    ship_to TEXT NOT NULL DEFAULT '',
    vehicle_no TEXT NOT NULL DEFAULT '',
    transporter TEXT NOT NULL DEFAULT '',
    lr_no TEXT NOT NULL DEFAULT '',
    order_id INTEGER REFERENCES orders(id),    -- the Sales / Purchase Order this invoice was raised from
    trans_id TEXT NOT NULL DEFAULT '',         -- transporter GSTIN / ID (e-way bill)
    trans_mode TEXT NOT NULL DEFAULT '1',      -- 1 road, 2 rail, 3 air, 4 ship
    distance INTEGER NOT NULL DEFAULT 0,       -- km; 0 = let the portal work it out
    veh_type TEXT NOT NULL DEFAULT 'R'         -- R regular, O over-dimensional cargo
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id INTEGER PRIMARY KEY,
    voucher_id INTEGER NOT NULL REFERENCES invoices(voucher_id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL REFERENCES stock_items(id),
    qty REAL NOT NULL,
    rate INTEGER NOT NULL,                     -- paise per unit
    gst_rate INTEGER NOT NULL,
    taxable INTEGER NOT NULL,                  -- after discount
    cgst INTEGER NOT NULL, sgst INTEGER NOT NULL, igst INTEGER NOT NULL,
    discount INTEGER NOT NULL DEFAULT 0,       -- paise taken off qty x rate
    disc_pct REAL,                             -- the percentage typed, when the discount was given as a percentage
    godown_id INTEGER REFERENCES godowns(id),  -- NULL = the Main Location
    batch_no TEXT NOT NULL DEFAULT '',
    expiry TEXT NOT NULL DEFAULT ''
);

-- Bank statement import: rows are staged here, reviewed, then posted as vouchers.
CREATE TABLE IF NOT EXISTS bank_imports (
    id INTEGER PRIMARY KEY,
    bank_ledger_id INTEGER NOT NULL REFERENCES ledgers(id),
    filename TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source TEXT NOT NULL DEFAULT 'pdf',        -- 'pdf' (text layer) or 'ocr' (scan / photo)
    pages INTEGER NOT NULL DEFAULT 0,
    engine TEXT NOT NULL DEFAULT '',
    opening_balance INTEGER,                   -- paise, typed in by the person verifying the scan
    closing_balance INTEGER
);

-- Straightened page images kept for scans, so rows can be checked against the page later.
CREATE TABLE IF NOT EXISTS bank_pages (
    import_id INTEGER NOT NULL REFERENCES bank_imports(id) ON DELETE CASCADE,
    page INTEGER NOT NULL,
    mime TEXT NOT NULL DEFAULT 'image/jpeg',
    image BLOB NOT NULL,
    PRIMARY KEY (import_id, page)
);

CREATE TABLE IF NOT EXISTS bank_txns (
    id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES bank_imports(id) ON DELETE CASCADE,
    bank_ledger_id INTEGER NOT NULL REFERENCES ledgers(id),
    date TEXT NOT NULL,
    narration TEXT NOT NULL,
    ref TEXT NOT NULL DEFAULT '',
    debit INTEGER NOT NULL DEFAULT 0,          -- paise withdrawn
    credit INTEGER NOT NULL DEFAULT 0,         -- paise deposited
    balance INTEGER,                           -- paise, may be NULL
    uncertain INTEGER NOT NULL DEFAULT 0,      -- direction (Dr/Cr) was guessed
    counter_ledger_id INTEGER REFERENCES ledgers(id),
    voucher_id INTEGER REFERENCES vouchers(id) ON DELETE SET NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL DEFAULT 'pdf',        -- 'pdf' | 'ocr' | 'manual'
    verified INTEGER NOT NULL DEFAULT 1,       -- OCR rows start at 0 and cannot be posted until checked by a person
    confidence REAL NOT NULL DEFAULT 1,
    page INTEGER NOT NULL DEFAULT 0,
    y0 REAL NOT NULL DEFAULT 0,                -- vertical band of the row on the page image (0..1)
    y1 REAL NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    ord REAL                                   -- statement order (allows inserting a missing row between two rows)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    user TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

-- Vouchers brought in from Tally XML; the fingerprint stops a file being imported twice.
CREATE TABLE IF NOT EXISTS tally_imports (
    fingerprint TEXT PRIMARY KEY,
    voucher_id INTEGER REFERENCES vouchers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bank_rules (
    id INTEGER PRIMARY KEY,
    keyword TEXT NOT NULL UNIQUE,              -- matched case-insensitively in narration
    ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE
);
"""

# (name, parent, nature)
DEFAULT_GROUPS = [
    ("Capital Account", None, "Liability"),
    ("Reserves & Surplus", "Capital Account", "Liability"),
    ("Loans (Liability)", None, "Liability"),
    ("Secured Loans", "Loans (Liability)", "Liability"),
    ("Unsecured Loans", "Loans (Liability)", "Liability"),
    ("Bank OD A/c", "Loans (Liability)", "Liability"),

    ("Current Liabilities", None, "Liability"),
    ("Duties & Taxes", "Current Liabilities", "Liability"),
    ("Sundry Creditors", "Current Liabilities", "Liability"),
    ("Provisions", "Current Liabilities", "Liability"),
    ("Fixed Assets", None, "Asset"),
    ("Investments", None, "Asset"),
    ("Current Assets", None, "Asset"),
    ("Bank Accounts", "Current Assets", "Asset"),
    ("Cash-in-Hand", "Current Assets", "Asset"),
    ("Sundry Debtors", "Current Assets", "Asset"),
    ("Deposits (Asset)", "Current Assets", "Asset"),
    ("Loans & Advances (Asset)", "Current Assets", "Asset"),
    ("Stock-in-Hand", "Current Assets", "Asset"),
    ("Misc. Expenses (ASSET)", None, "Asset"),
    ("Suspense A/c", None, "Asset"),
    ("Sales Accounts", None, "Income"),
    ("Direct Incomes", None, "Income"),
    ("Indirect Incomes", None, "Income"),
    ("Purchase Accounts", None, "Expense"),
    ("Direct Expenses", None, "Expense"),
    ("Indirect Expenses", None, "Expense"),
]

# (name, group)
DEFAULT_LEDGERS = [
    ("Cash", "Cash-in-Hand"),
    ("Sales", "Sales Accounts"),
    ("Purchase", "Purchase Accounts"),
    # Rate-wise GST ledgers for the common slabs (5% and 18%); other rates get theirs the first time they are used.
    ("Output CGST 2.5%", "Duties & Taxes"),
    ("Output SGST 2.5%", "Duties & Taxes"),
    ("Output IGST 5%", "Duties & Taxes"),
    ("Output CGST 9%", "Duties & Taxes"),
    ("Output SGST 9%", "Duties & Taxes"),
    ("Output IGST 18%", "Duties & Taxes"),
    ("Input CGST 2.5%", "Duties & Taxes"),
    ("Input SGST 2.5%", "Duties & Taxes"),
    ("Input IGST 5%", "Duties & Taxes"),
    ("Input CGST 9%", "Duties & Taxes"),
    ("Input SGST 9%", "Duties & Taxes"),
    ("Input IGST 18%", "Duties & Taxes"),
    ("Bank Charges", "Indirect Expenses"),
    ("Round Off", "Indirect Expenses"),
    ("Interest Received", "Indirect Incomes"),
    ("Suspense A/c", "Suspense A/c"),
]

# Starter keyword rules for bank narrations.
DEFAULT_RULES = [
    ("SMS CHARGES", "Bank Charges"),
    ("BANK CHARGES", "Bank Charges"),
    ("SERVICE CHARGE", "Bank Charges"),
    ("INTEREST", "Interest Received"),
    ("ATM WDL", "Cash"),
    ("CASH WITHDRAWAL", "Cash"),
    ("CASH DEPOSIT", "Cash"),
]


def home_dir() -> Path:
    return Path(os.environ.get("EASYTALLY_HOME", Path.home() / "EasyTally"))


def companies_dir() -> Path:
    d = home_dir() / "companies"
    d.mkdir(parents=True, exist_ok=True)
    return d


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return s or "company"


def company_path(slug: str) -> Path:
    return companies_dir() / f"{slug}.db"


def connect(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)  # web server uses threads + a lock
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


SCHEMA_VERSION = 11


def migrate(conn: sqlite3.Connection):
    """Bring an older company file up to date. Safe to run on every open."""
    conn.executescript(SCHEMA)            # all CREATE ... IF NOT EXISTS
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        # v1: invoices.kind accepts Credit Note / Debit Note (old files had a CHECK on it).
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name='invoices'").fetchone()
        if row and "CHECK" in row[0]:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("""CREATE TABLE invoices_new (
                voucher_id INTEGER PRIMARY KEY REFERENCES vouchers(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                party_id INTEGER NOT NULL REFERENCES ledgers(id),
                intra_state INTEGER NOT NULL,
                taxable INTEGER NOT NULL,
                cgst INTEGER NOT NULL, sgst INTEGER NOT NULL, igst INTEGER NOT NULL,
                total INTEGER NOT NULL)""")
            conn.execute("INSERT INTO invoices_new SELECT * FROM invoices")
            conn.execute("DROP TABLE invoices")
            conn.execute("ALTER TABLE invoices_new RENAME TO invoices")
            conn.execute("PRAGMA foreign_keys = ON")
    if version < 2:
        # v2: scanned-statement support (page images, verification flag, row order)
        _add_columns(conn, "bank_imports", {
            "source": "TEXT NOT NULL DEFAULT 'pdf'", "pages": "INTEGER NOT NULL DEFAULT 0",
            "engine": "TEXT NOT NULL DEFAULT ''", "opening_balance": "INTEGER", "closing_balance": "INTEGER"})
        _add_columns(conn, "bank_txns", {
            "source": "TEXT NOT NULL DEFAULT 'pdf'", "verified": "INTEGER NOT NULL DEFAULT 1",
            "confidence": "REAL NOT NULL DEFAULT 1", "page": "INTEGER NOT NULL DEFAULT 0",
            "y0": "REAL NOT NULL DEFAULT 0", "y1": "REAL NOT NULL DEFAULT 0",
            "note": "TEXT NOT NULL DEFAULT ''", "ord": "REAL"})
        conn.execute("UPDATE bank_txns SET ord = id WHERE ord IS NULL")
    if version < 3:
        # v3: invoice enhancements
        _add_columns(conn, "ledgers", {"credit_days": "INTEGER NOT NULL DEFAULT 0"})
        _add_columns(conn, "stock_items", {"is_service": "INTEGER NOT NULL DEFAULT 0"})
        _add_columns(conn, "invoices", {
            "round_off": "INTEGER NOT NULL DEFAULT 0", "due_date": "TEXT NOT NULL DEFAULT ''",
            "credit_days": "INTEGER NOT NULL DEFAULT 0", "pos": "TEXT NOT NULL DEFAULT ''",
            "ship_to": "TEXT NOT NULL DEFAULT ''", "vehicle_no": "TEXT NOT NULL DEFAULT ''",
            "transporter": "TEXT NOT NULL DEFAULT ''", "lr_no": "TEXT NOT NULL DEFAULT ''"})
        _add_columns(conn, "invoice_lines", {"discount": "INTEGER NOT NULL DEFAULT 0", "disc_pct": "REAL"})
    if version < 4:
        # v4: bank reconciliation. Everything entered before this existed is left unreconciled.
        _add_columns(conn, "entries", {"bank_date": "TEXT"})
    if version < 9:
        _add_columns(conn, "ledgers", {"address": "TEXT NOT NULL DEFAULT ''", "city": "TEXT NOT NULL DEFAULT ''",
                                       "pincode": "TEXT NOT NULL DEFAULT ''"})
        _add_columns(conn, "invoices", {"trans_id": "TEXT NOT NULL DEFAULT ''", "trans_mode": "TEXT NOT NULL DEFAULT '1'",
                                        "distance": "INTEGER NOT NULL DEFAULT 0", "veh_type": "TEXT NOT NULL DEFAULT 'R'"})
    if version < 7:
        _add_columns(conn, "ledgers", {"pan": "TEXT NOT NULL DEFAULT ''", "tax_section_id": "INTEGER"})
    if version < 6:
        _add_columns(conn, "invoices", {"order_id": "INTEGER"})     # the order an invoice was raised from
    if version < 5:
        # v5: inventory depth. Tables come from the schema script; existing items and lines live in the Main Location.
        _add_columns(conn, "stock_items", {"reorder_level": "REAL NOT NULL DEFAULT 0"})
        _add_columns(conn, "invoice_lines", {"godown_id": "INTEGER", "batch_no": "TEXT NOT NULL DEFAULT ''",
                                             "expiry": "TEXT NOT NULL DEFAULT ''"})
    conn.execute("INSERT OR IGNORE INTO godowns(name) VALUES ('Main Location')")
    from . import tds
    if version < 7:                       # a company starts with the standard list once; later edits and deletions stay
        tds.seed(conn)
    _ensure_groups(conn)
    _ensure_ledgers(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _ensure_ledgers(conn):
    """Add default ledgers that older files lack (currently 'Round Off'). Never touches existing ones."""
    groups = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM groups")}
    have = {r["name"] for r in conn.execute("SELECT name FROM ledgers")}
    for lname, gname in DEFAULT_LEDGERS:
        if lname not in have and gname in groups:
            conn.execute("INSERT INTO ledgers(name, group_id) VALUES (?,?)", (lname, groups[gname]))


def _add_columns(conn, table, columns):
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns.items():
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def _ensure_groups(conn):
    """Add any default groups missing from older files (does not touch existing ones)."""
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM groups")}
    for gname, parent, nature in DEFAULT_GROUPS:
        if gname not in ids:
            cur = conn.execute("INSERT INTO groups(name, parent_id, nature) VALUES (?,?,?)",
                               (gname, ids.get(parent), nature))
            ids[gname] = cur.lastrowid


def init_company(conn: sqlite3.Connection, name: str, state: str = "", gstin: str = ""):
    conn.executescript(SCHEMA)
    conn.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                     [("name", name), ("state", state), ("gstin", gstin)])
    ids = {}
    for gname, parent, nature in DEFAULT_GROUPS:
        cur = conn.execute("INSERT INTO groups(name, parent_id, nature) VALUES (?,?,?)",
                           (gname, ids.get(parent), nature))
        ids[gname] = cur.lastrowid
    lids = {}
    for lname, gname in DEFAULT_LEDGERS:
        cur = conn.execute("INSERT INTO ledgers(name, group_id) VALUES (?,?)", (lname, ids[gname]))
        lids[lname] = cur.lastrowid
    for kw, lname in DEFAULT_RULES:
        conn.execute("INSERT INTO bank_rules(keyword, ledger_id) VALUES (?,?)", (kw, lids[lname]))
    from . import tds
    tds.seed(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
