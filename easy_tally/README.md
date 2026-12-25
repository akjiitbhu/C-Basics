# EasyTally

A simplified, Tally-style accounting desktop app for small businesses, built for an
accountant or consultant who serves **many customers**, with **bank statement PDF import**.

## Run

```bash
cd easy_tally
pip install -r requirements.txt     # pdfplumber, reportlab, openpyxl, rapidocr-onnxruntime (OCR)
python run.py                        # needs Python 3.9+ with Tkinter
```
Linux: if `import tkinter` fails, install it (`sudo apt install python3-tk`).

## Two ways to use it (same data, same features)

- **Desktop window:** `EasyTally` shortcut (or `python run.py`).
- **In your browser, offline:** `EasyTally (Browser)` shortcut (or `python run.py --web`). It starts a
  small server on `127.0.0.1:8765` (this PC only, nothing is sent over the internet, no internet needed)
  and opens your browser. Use the **Quit** button to stop it. Needs no Tkinter, so it also works on
  Mac/Linux with just Python.

Both versions read the same company files, so you can switch between them.

## Install on Windows (no Python needed)

Download `EasyTally-Setup.exe` from the **Actions** tab of the GitHub repository (open the latest
"Build Windows installer" run, then the `EasyTally-Setup` artifact), or from a Release if you attach it.
Double-click, press Next, and EasyTally appears in the Start menu and on the desktop. It runs fully
offline on that one machine. All customer data is in `%USERPROFILE%\EasyTally` and is kept when the
app is uninstalled. To back up or move to another PC, copy that folder.

Windows may show a "SmartScreen" warning because the installer is not code-signed; choose
*More info -> Run anyway*. (A code-signing certificate removes this.)

To build it yourself on Windows: run `build_windows.bat` in this folder.

## Features

| Area | What it does |
|---|---|
| Multi-customer | Each customer company is its own SQLite file in `~/EasyTally/companies/` (override with `EASYTALLY_HOME`). |
| Masters | Tally-style groups, ledgers (opening balance, GSTIN, state), stock items (HSN, GST rate). GSTINs are format-checked and must agree with the state (its first two digits are the state code). Every new company starts with **rate-wise GST ledgers ready** under Duties & Taxes: Output and Input CGST 2.5% / 9%, SGST 2.5% / 9% and IGST 5% / 18% (CGST/SGST are half the slab), plus Sales and Purchase. An invoice posts each rate's tax to its own ledger (a mixed 5% and 18% invoice posts to both); another rate gets its ledger the first time it is used. Companies created earlier keep their old single *Output/Input CGST, SGST, IGST* ledgers and history; new and edited invoices use the rate-wise ones. GST returns and the GST Summary read the invoices, so they are unaffected. |
| Vouchers | Payment, Receipt, Journal, Contra. Debits must equal credits. **Vouchers can be edited** in place (type and number are kept). |
| GST documents | Sales and purchase invoices, **credit notes** (sales returns) and **debit notes** (purchase returns). CGST+SGST or IGST by state; stock follows. Invoices and notes can be edited. |
| **Invoice enhancements** | **Discount** per line (a percentage *or* an amount; GST is charged on the discounted value). **Round-off** to the whole rupee, with a *Round Off* ledger, switchable per company or per invoice. **Credit days / due date**: set default credit days on a party, override per invoice; the **Overdue Receivables / Payables** reports list bills past their due date, most overdue first. **Place of supply** can differ from the party's state (it decides CGST+SGST vs IGST and goes into GSTR-1). **Ship-to, transporter, vehicle and LR numbers**. **Automatic sales invoice numbers** from a prefix (e.g. `INV/0001`). **Services** (freight, packing, labour) carry GST and appear in HSN/SAC summaries but never touch stock. Ledgers can be edited. All of it is printed on the invoice only when used. |
| **Bank reconciliation (BRS)** | The *Bank Reconciliation* tab lists every entry on a bank account. Tick what the bank has cleared and give the date it appeared on the statement (singly or in bulk). The screen shows **balance as per books**, payments issued but not yet cleared, deposits not yet credited, and **balance as per bank**, to compare with your statement. **Auto-match** pairs uncleared entries with imported statement rows of the same amount and direction within 7 days, clears them on the statement date and marks the statement row as already booked, so it cannot be posted twice. Rows posted from a statement are cleared automatically. The *Bank Reconciliation* report prints the standard BRS with drill-down. The opening balance is taken as already agreed with the bank. |
| **Financial year close** | *Admin > Financial year*: pick the year end, **Preview** what will be carried (closing balances, stock value, profit, warnings such as unreconciled bank entries), then **Close year**. A new company file is created for the next year with every balance-sheet ledger, the closing stock (quantity and value), masters, settings and bank rules carried forward; income and expense ledgers start at nil and the year's profit moves to *Profit & Loss A/c (b/f)*, so the new Balance Sheet balances. The old company is locked up to the year end (**Books locked up to** date: nothing can be added, edited or deleted on or before it; an administrator can change or clear it). Years chain: the next close carries the accumulated profit. Pending bills carry as opening balances (their individual dates and due dates stay in the old file). |
| **Inventory depth** | *Inventory* tab. **Godowns** (locations; *Main Location* by default and holds all existing stock). Purchase, sales and note lines can name a **godown**, **batch** and **expiry**. **Stock transfer** moves quantity between godowns with no accounting entry. **Stock adjustment** (damage, loss, found stock, count correction) adds or removes quantity at average cost, so a loss lowers closing stock and profit. Per item **reorder level**. Reports: *Godown-wise Stock*, *Batch Summary*, *Expiry Report* (expired in red, next 90 days), *Reorder Report*; the Stock Ledger shows adjustments. *Admin > Invoices > Selling more than is in stock* can **block** sales, debit notes, transfers and write-offs that exceed stock in that godown or batch (off by default). Year close carries each godown's stock, batches and reorder levels. Valuation stays weighted-average. |
| **Orders** | *Orders* tab. **Sales Orders** (from customers) and **Purchase Orders** (to suppliers) with rate and discount, a due date and the party's own order number; numbered SO-0001 / PO-0001. **Delivery Notes** (sales) and **Receipt Notes** (purchases) record part or full dispatch/receipt against an order and refuse more than what is pending. **Create invoice** raises the Tax Invoice / Purchase with the party and the quantities still to bill filled in; the order's status (*Open*, *Partly done*, *Completed*) follows the invoices automatically, and the order number prints on the invoice. An order can be edited, closed (cancels the balance) or deleted while no invoice hangs off it. Orders and notes are records only: they do not post to the books and do not move stock (that happens when the invoice is posted). Reports: *Pending Sales Orders*, *Pending Purchase Orders* (overdue lines in red), *Order Register*. Pending orders stay in the old file when the year is closed; raise or re-enter them in the new year. |
| **TDS / TCS** | **TDS** is deducted on a *Purchase* invoice (choose the section on the invoice form; it starts with the party's usual section from *Masters*), **TCS** is added on a *Sales* invoice. A purchase posts *Dr Purchase / Input GST, Cr Supplier (net of TDS), Cr TDS Payable - section*; a sale posts *Dr Customer (incl. TCS), Cr Sales / GST, Cr TCS Payable - section*. The form shows the tax and the net/gross amount payable as you type, and invoices print "Add: TCS ... Amount payable". Limits (single-bill and annual) are counted **per party, per section, per financial year**: when the annual limit is crossed the tax is deducted on the whole year so far (catching up on earlier bills); sections marked *on excess* tax only the part above the limit. Tax is rounded to the nearest rupee. A party with **no PAN** (entered, or inside its GSTIN) gets the higher no-PAN rate and is flagged red. Paying the government is an ordinary Payment voucher (*Dr TDS Payable, Cr Bank*). Reports: *TDS / TCS Register* (date, invoice, party, PAN, section, rate, tax, deposit-by date: the data for the quarterly return) and *TDS / TCS Liability* (month by month against what you have paid, overdue in red). **The starting list of sections, rates and limits is only a convenience: check each with your tax adviser and edit it in *Admin > TDS / TCS sections*.** Not covered: TDS on journal/payment vouchers (book such expenses as an invoice with a service item), lower-deduction certificates, challan/BSR details and the return file itself. Editing an earlier invoice does not re-work later ones. |
| **GSTR-2B reconciliation** | *GSTR-2B* tab. Download GSTR-2B as **JSON** from the GST portal (Returns > GSTR-2B > Download) and import it (one file per month; re-importing asks before replacing). Each B2B invoice and credit/debit note is compared with your purchase invoices and debit notes by supplier GSTIN and invoice number (spaces, punctuation and leading zeros ignored, as the portal does), amounts agreeing within Rs 1: **Matched**, **Mismatch** (same bill, different taxable value or tax, with the difference spelt out), **Probable** (same supplier and amounts, different invoice number), **Missing in books** (in 2B, not booked: book it to claim the ITC) and **In books only** (booked, supplier has not reported it: ITC at risk). *Accept* confirms a Probable or Mismatch, *Link...* ties a 2B document to a booked invoice by hand, *Unmatch* undoes a match; an invoice later booked, or a supplier's GSTIN added, is picked up by *Re-run matching*. Late-reported invoices from earlier months still match. Reports: *GSTR-2B Reconciliation* (printable, problems first) and *GSTR-2B ITC Summary* (ITC per 2B, not available/blocked, booked in your purchases, matched, not in your books, not in 2B). Only suppliers whose ledger has a GSTIN can be matched; ISD, imports, amendments (B2BA/CDNRA) and e-commerce sections are counted and listed as skipped; reverse-charge and the 2B ITC-reversal tables are not reconciled. Imports stay with the company file they were made in (not carried by year close). |
| **E-invoice & e-way bill JSON** | *E-Invoice / E-Way* tab. EasyTally works offline, so it **prepares the JSON** and you upload it on the GST portals. Tick Tax Invoices / Credit Notes and download the *e-invoice* file (INV-01 schema v1.1: seller, buyer, items with HSN/SAC, GST split, discount, round-off, TCS as other charges, ship-to and transport block) or the *e-way bill* bulk file (Part A: goods only, tax rates per item, vehicle / transporter / distance). Every document is checked first and each problem is explained in plain words (no GSTIN or PIN code on the buyer, missing HSN, invoice number the portal rejects, vehicle number format, services-only bill...). Needs: company city and PIN (Admin), customer address, city and PIN (Masters), transporter ID / mode / distance (invoice form, *Terms, shipping and transport*). After the portal replies, *Enter portal numbers* saves the IRN, acknowledgement and e-way bill number; they print on the invoice PDF, and a document with an IRN is locked against edit and delete (clear it after cancelling on the portal). Covers B2B sales and credit notes inside India; not exports, SEZ, reverse charge, e-commerce operators, or cancelling / amending on the portal. Check a first file on the portal's own validator before relying on it. |
| **Cost centres** | *Masters > Cost centres*: projects, branches, departments or vehicles, optionally nested (a parent shows the total of its children). Tag income and expense lines to a centre when you enter a voucher (a *Cost centre* picker appears for those ledgers) or an invoice (sales / purchase value before tax); a line can be split between centres through the API and such splits are kept when you edit. Reports under *Cost Centres*: **Cost Centre Summary** (expense, income and profit / loss per centre, with an *(Not allocated)* row in red so untagged postings never vanish and the total always agrees with the books), **Cost Centre Breakup** (ledger-wise) and **Cost Centre Vouchers**; click a centre to drill down. Only income and expense ledgers can be tagged; a centre in use cannot be deleted; year close carries the centres (not the tags). Not covered: cost categories, tagging balance-sheet ledgers, per-item invoice allocation, and Tally XML import / export of cost centres. |
| **Budgets** | *Budgets* tab. Create a budget for up to 36 whole months (optionally starting from the previous period's actuals plus a percentage), then fill a grid of income and expense ledgers by month: type each month, or type a line's **Total** to spread it equally. A line can be for the whole company or for one cost centre (its sub-centres included). **Budget vs Actual** (Reports; choose the budget and the *As on* date) shows budget to date, actual from the books, variance and variance %, and the budget for the whole period, with income and expense totals and the surplus; variance is positive when income is above plan or expense below it, and unfavourable lines are red. Only income and expense ledgers can be budgeted. Not covered: warnings while entering a voucher that exceeds a budget, balance-sheet (cash / stock) budgets, and budgets on ledger groups. |
| **Keyboard-driven entry** | Enter your vouchers and invoices without the mouse. The ledger, party and item boxes are *type-to-search* (a few letters from anywhere in the name; Enter picks it, and unclear text is refused rather than guessed). **Enter** moves to the next field and, on the last field of a line, adds the line and returns to the ledger / item box; Enter on an empty ledger or item box finishes the document (a voucher asks before saving). **F4-F7** pick Contra / Payment / Receipt / Journal, **F8 / F9** Tax Invoice / Purchase, **Ctrl+F8 / Ctrl+F9** Credit / Debit Note, **Ctrl+S** saves, **Esc** cancels (asks first if there is unsaved work), **Alt+1...Alt+9** switch tabs, and **F1** or **?** (or the *Shortcuts* button) lists them all. This is in the browser (web) version; the Tkinter desktop window is unchanged. |
| **PDF invoices** | One-click printable tax invoice / credit note / debit note with company details, HSN, tax split, amount in words (Indian system), bank details and terms. |
| **Tax Invoice (GST Sale), print preview** | A sale is a **Tax Invoice (GST Sale)**. After you save a document a **print preview** opens at once (Print, Download PDF, Open PDF); the same preview opens from *Preview / Print* in the list, and the desktop window opens the PDF. **GST % is 0, 5 or 18** (the current slabs; 12% and 28% were withdrawn from 22 Sep 2025), chosen **per line** on the invoice, defaulting to the item's rate. Items can be changed to another rate later; saved invoices keep theirs, and items or old invoices that still carry 12%/28% keep working. |
| **Bank statement import** | Pick PDFs, review, map to ledgers, post as vouchers (details below). **Scanned PDFs and photos** are read with offline OCR, then every row is verified by hand against the page before it can be posted. |
| **Cash limit checks** | Cash payments above the limit (default ₹10,000, Sec 40A(3)) and cash receipts above the limit (default ₹1,99,999.99, i.e. ₹2 lakh or more, Sec 269ST) are shown in **red** while you type, in the voucher list, Day Book and Ledger, and in the *Cash Limit Exceptions* report. Same-day cash with one person is added up. On save you are asked to confirm (or the entry is blocked, your choice in Admin > Company details). Overrides are in the audit trail. Moves between your own cash and bank accounts are not checked. |
| **Receivables and payables** | Ageing (0-30 / 31-60 / 61-90 / over 90 days) and bill-wise outstanding per customer or supplier, with receipts, payments and notes settled oldest-first (FIFO). |
| **GST returns** | **GSTR-1** (B2B, B2C large and small, credit notes, HSN summary, document series) and **GSTR-3B** summary as JSON in the GST offline-tool layout, plus Excel working papers and a list of warnings (missing HSN, bad GSTIN, long invoice numbers...). |
| **Tally exchange** | Export ledgers and vouchers as Tally XML; import a Tally XML export (groups, ledgers, opening balances, accounting vouchers). Imports are de-duplicated. |
| **Backup and restore** | One-click zip backup of a company or all companies (consistent even while running). Restore as a copy, or replace (the old file is kept as `.bak`). |
| **Users, roles, audit** | Browser version: sign-in required. Roles: admin (everything), accountant (enter, edit, delete data), viewer (reports only). Every change is written to a per-company audit trail. |
| **Reports (Tally-style, with drill-down)** | Grouped menu: **Books** (Day Book, Voucher Register, Cash/Bank Book, Ledger Statement, Group Summary), **Statements** (Trial Balance, Trading Account, P&L with opening/closing stock, Balance Sheet, Cash Flow, Receipts & Payments, Ratio Analysis), **Registers** (Sales, Purchase), **GST** (GST Summary, HSN Summary for sales and purchases), **Stock** (Stock Summary, Stock Ledger, Item-wise Summary), **Outstanding** (ageing, bills), **Controls** (cash limit exceptions). **Click any ledger, group, item or voucher in a report to open it** (a voucher opens with its entries, items, Print preview and Edit); **Back** returns up a level. All export to CSV. |

## How bank statement import works

1. **Parse** (`easytally/bank_import.py`). Text-based PDFs only (the kind downloaded from net
   banking). Two strategies: ruled tables located by header names (Date / Narration /
   Withdrawal / Deposit / Balance), then line-by-line text. In text mode, debit vs credit is
   derived from the change in the running balance, not guessed from words.
2. **Verify.** The running balance is re-checked row by row; breaks (a missing or misread row)
   and guessed directions are reported and highlighted yellow ("Check Dr/Cr").
3. **Stage + dedupe.** Rows go to a review grid. Re-importing the same or an overlapping
   statement never creates duplicates, and two genuinely identical same-day transactions are
   both kept.
4. **Map to ledgers.** Keyword rules suggest a ledger (for example `SMS CHARGES` -> Bank Charges).
   Set a ledger by hand, and tick "Remember" to learn a keyword for later imports.
5. **Post.** Post selected rows, all rows with a ledger, or everything (unmapped rows go to
   `Suspense A/c` so the bank ledger still matches the statement). Deleting a voucher returns
   its bank row to Pending.

Every bank formats statements differently, so if a bank is not recognised, add a sample to
`tests/` and extend `_locate_columns` or the text parser.

## Scanned statements and photos (OCR) with manual verification

Browser version. PDFs with no text layer (scans) and JPG/PNG photos are read with **OCR**
(RapidOCR; the models are inside the installer, so it runs offline and nothing leaves the PC).
OCR is never trusted blindly:

1. **Read.** Each page is rendered at 250 dpi, straightened (de-skewed up to 3 degrees) and OCR'd.
   Rows are rebuilt from word positions. If the table has Debit / Credit / Balance headings, the
   column an amount sits under decides debit or credit; otherwise the running balance does. Known
   OCR damage is repaired (dates like `05/0.4/2025`, `;` read for `,`, fused numbers like
   `412.001,52,894.30`).
2. **Everything starts unverified.** Each row keeps its OCR confidence, the straightened page
   image and its position on it. **Unverified rows cannot be posted**: the server refuses them,
   whatever the screen shows.
3. **Verify against the page.** *Bank Statements > Verify* shows the scanned page across the top
   (the selected row is highlighted; the page stays in view while you scroll) and an editable row
   list below. Correct anything misread and press **Save ✓**, which verifies that row.
4. **The arithmetic helps you.** Each row is checked: previous balance + credit - debit must equal
   its balance. A row that fails is shown in red with one-click fixes ("Amount is 5,000.00",
   "Balance is 1,57,500.00") and, if OCR missed a whole line, "A debit of 5,000.00 is missing
   above", which inserts a row in the right place for you to fill in. Type the statement's opening
   and closing balances to check the total as well.
5. **Bulk actions, on purpose explicit.** *Verify all rows that add up* only marks rows whose balance
   checks out; *Verify all remaining* asks you to confirm that you compared every row.
6. Post as usual. Verifications, corrections, inserted rows and posting are on the audit trail.

Honest limits: OCR can misread digits (`5` for `S`, `1` for `I`) and can **miss whole lines**, which is
why the balance check and the page image matter. Use a sharp, straight-on scan (200 dpi or better).
Phone photos work best flat and evenly lit; curved or angled pages (perspective) are not corrected.
Handwriting, password-protected PDFs and statements over 60 pages are not supported. A scan takes
about 2-5 seconds per page; other screens keep working meanwhile. The desktop window does not read
scans; it tells you to use the browser version.

## Accounting notes

- Amounts are stored as integer paise, never floats.
- Stock is valued at weighted-average cost. Credit and debit notes reduce sales and purchases. P&L
  includes opening and closing stock, and the Balance Sheet includes stock-in-hand. Opening stock has no
  ledger, so include its value in capital or opening balances, or the Trial Balance shows a difference.
- Outstanding bills use **FIFO settlement**: any receipt or payment settles the oldest open bill. There is
  no manual "against reference" allocation.

## Security model (browser version)

- The server listens on `127.0.0.1` only, refuses other Host/Origin headers, and requires a custom header
  on every change, so other websites open in your browser cannot read or alter your books.
- Passwords are salted PBKDF2-SHA256 hashes in `users.db` (not inside company files). Five failed
  sign-ins lock that username for a minute. Sessions are HttpOnly, SameSite=Strict cookies, and expire
  after 12 idle hours. Signing out closes the open company.
- **The desktop window has no sign-in.** Use the browser version if you need logins.
- Forgot the admin password? Close EasyTally and delete `users.db` in the EasyTally folder. Accounts
  reset; accounting data is untouched.
- Only one company is open at a time on the server, shared by everyone signed in on that PC.

## Known limits

- **GST returns are prepared, not filed.** Always read the warnings, then validate the JSON in the GST
  offline tool or portal: the portal's schema changes. Not covered: GSTR-2A/2B matching, RCM, composition
  and SEZ/export cases, e-invoice IRN, e-way bills, TDS/TCS, GSTR-9.
- **Tally exchange** covers ledgers and accounting vouchers only. Stock items, inventory entries and bill
  references are not carried over, and imported sales are plain vouchers, so they do not feed the GST returns.
  Tally's XML varies by version; test with a copy before relying on it.
- **Cash limits** are an internal control, not tax advice: the rules have exceptions (for example higher
  limits for transporters, and receipts from banks or the government), so adjust the limits to your case.
  A day's total is added up only for vouchers with a single other party. Tally imports are not checked
  when they come in, but show up in the Cash Limit Exceptions report. The desktop window asks for
  confirmation but does not colour lists red.
- Not included: payroll, cost centres, budgets, multi-currency, bank reconciliation screen, financial-year
  closing, multi-PC or network use (one machine only).
- The desktop window has the same books but not every new screen: editing vouchers and invoices, PDF
  invoices, GST returns, Tally exchange, backup, users and audit are in the browser version. Credit/debit
  notes and the new reports are available in both.

## Tests

```bash
python -m unittest discover -s tests -t .
```
The web tests start a real local server and check the JSON API and its security rules
(foreign hosts/origins are refused). The desktop UI test uses a stub `tkinter`, so it checks wiring and logic, not appearance.

## Layout

```
easytally/
  db.py           schema, default groups/ledgers, company files
  accounting.py   Books: masters, vouchers, GST invoices, bank staging/posting
  bank_import.py  PDF statement parser and consistency checks
  ocr.py          OCR for scans/photos: render, deskew, read, rebuild rows
  gst.py          GST rates, state codes, CGST/SGST/IGST maths
  gst_returns.py  GSTR-1 / GSTR-3B JSON and Excel
  invoice_pdf.py  printable invoices, amount in words
  tally_xml.py    Tally XML import and export
  backup.py       backup / restore of company files
  auth.py         users, roles, sessions (browser version)
  reports.py      core reports, report catalog + CSV export
  reports_tally.py  the Tally-style report pack (registers, books, cash flow, ratios, ...)
  ui/             Tkinter desktop screens (thin layer over the modules above)
  web/            offline browser version: api.py (JSON API), server.py (localhost server), static/index.html
```
