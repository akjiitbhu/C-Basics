"""GSTR-2B reconciliation: what your suppliers reported about you, compared with what you booked.

GSTR-2B is the monthly statement of input tax credit (ITC) the GST portal prepares from your suppliers' returns.
Download it from the portal as JSON and import it here. Each document in it is compared with your purchase
invoices (and debit notes, which record purchase returns):

  Matched          same supplier GSTIN and invoice number, amounts agree (within Rs 1)
  Mismatch         same supplier and invoice number but taxable value or tax differs: check the figures
  Probable         same supplier and the same amounts, but a different invoice number: confirm it is the same bill
  Missing in books it is in GSTR-2B but you have not booked it (ITC you may be entitled to claim)
  In books only    you booked it but the supplier has not reported it (ITC at risk until they file)

Invoice numbers are compared after removing spaces, punctuation and leading zeros, the way the portal does.
Only suppliers whose ledger has a GSTIN can be matched. A match can be made or undone by hand.
Covered sections: B2B invoices and credit/debit notes (CDNR); other sections are counted and listed as skipped.
"""
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from .accounting import Books, display_date, fy_start
from .money import fmt
from .reports import Report

TOL = 100                                      # paise: amounts within Rs 1 agree
SKIPPED = ("b2ba", "cdnra", "isd", "isda", "impg", "impgsez", "ecom", "ecoma")


def norm_no(s) -> str:
    """Invoice number as the portal compares it: upper case, letters and digits only, no leading zeros in any run of digits."""
    t = re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
    return re.sub(r"(?<![0-9])0+(?=[0-9])", "", t)          # INV0012 and INV12 are the same bill


def _paise(v) -> int:
    try:
        return int((Decimal(str(v or 0)) * 100).quantize(Decimal(1)))
    except Exception:
        raise ValueError(f"Not a number in the file: {v!r}")


def _iso(d) -> str:
    for fmt_ in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(d), fmt_).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"Unreadable date in the file: {d!r}")


def _amounts(doc):
    """Taxable value and taxes of one document: invoice-level figures, or the sum of its item lines."""
    src = [doc] if "txval" in doc else list(doc.get("items") or doc.get("itms") or [])
    src = [i.get("itm_det", i) for i in src]
    tot = {k: 0 for k in ("txval", "igst", "cgst", "sgst", "cess")}
    for it in src:
        for k in tot:
            tot[k] += _paise(it.get(k))
    return tot


def parse(content) -> dict:
    """Read a GSTR-2B JSON file. Returns {gstin, period 'YYYY-MM', docs: [...], skipped: {section: count}}."""
    try:
        data = json.loads(content if isinstance(content, str) else bytes(content).decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("This is not a JSON file. Download GSTR-2B as JSON from the GST portal (Returns > GSTR-2B > Download).")
    root = data.get("data", data) if isinstance(data, dict) else None
    if not isinstance(root, dict) or "docdata" not in root:
        raise ValueError("This does not look like a GSTR-2B file (no document data found).")
    rtn = str(root.get("rtnprd") or data.get("rtnprd") or "")
    if not re.fullmatch(r"\d{6}", rtn) or not 1 <= int(rtn[:2]) <= 12:
        raise ValueError("The return period (rtnprd, like 042026) is missing from the file.")
    docs, skipped = [], {}
    dd = root["docdata"]
    for sec in dd.get("b2b") or []:
        for inv in sec.get("inv") or []:
            docs.append(_doc(sec, inv, "Invoice", inv.get("inum"), inv.get("dt"), inv))
    for sec in dd.get("cdnr") or []:
        for nt in sec.get("nt") or []:
            docs.append(_doc(sec, nt, "Credit Note" if str(nt.get("typ", "C")).upper().startswith("C") else "Debit Note",
                             nt.get("ntnum"), nt.get("dt"), nt))
    for name in SKIPPED:
        n = len(dd.get(name) or [])
        if n:
            skipped[name] = n
    return {"gstin": root.get("gstin") or data.get("gstin") or "", "period": f"{rtn[2:]}-{rtn[:2]}", "docs": docs, "skipped": skipped}


def _doc(sec, d, kind, number, dt, tax_src):
    a = _amounts(tax_src)
    if not number:
        raise ValueError("A document in the file has no number")
    return {"ctin": str(sec.get("ctin") or "").upper(), "supplier": sec.get("trdnm") or "", "kind": kind, "number": str(number),
            "date": _iso(dt), "value": _paise(d.get("val")), "taxable": a["txval"], "igst": a["igst"], "cgst": a["cgst"],
            "sgst": a["sgst"], "cess": a["cess"], "itc": "N" if str(d.get("itcavl", "Y")).upper() == "N" else "Y",
            "reason": d.get("rsn") or "", "reverse": 1 if str(d.get("rev", "N")).upper() == "Y" else 0}


# ---------------------------------------------------------------------------------------------- storage
def import_file(b: Books, content, filename="", replace=False) -> int:
    p = parse(content)
    co = (b.setting("gstin") or "").upper()
    if co and p["gstin"] and p["gstin"].upper() != co:
        raise ValueError(f"This file is for GSTIN {p['gstin']}, but this company's GSTIN is {co}.")
    old = b.conn.execute("SELECT id FROM gstr2b_imports WHERE period=?", (p["period"],)).fetchone()
    if old and not replace:
        raise ValueError(f"GSTR-2B for {p['period'][5:]}-{p['period'][:4]} is already imported. Replace it? "
                         "(Matches you made by hand for that month will be lost.)")
    try:
        if old:
            b.conn.execute("DELETE FROM gstr2b_imports WHERE id=?", (old["id"],))
        imp = b.conn.execute("INSERT INTO gstr2b_imports(period, filename, gstin, skipped, imported_at) VALUES (?,?,?,?,?)",
                             (p["period"], filename, p["gstin"], json.dumps(p["skipped"]), datetime.now().isoformat(timespec="seconds"))).lastrowid
        b.conn.executemany(
            "INSERT INTO gstr2b_docs(import_id, ctin, supplier, kind, number, date, value, taxable, igst, cgst, sgst, cess, itc, reason, reverse)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(imp, d["ctin"], d["supplier"], d["kind"], d["number"], d["date"], d["value"], d["taxable"], d["igst"], d["cgst"],
              d["sgst"], d["cess"], d["itc"], d["reason"], d["reverse"]) for d in p["docs"]])
        b.conn.commit()
    except Exception:
        b.conn.rollback()
        raise
    rematch(b, imp)
    return imp


def delete_import(b: Books, import_id):
    if not b.conn.execute("SELECT 1 FROM gstr2b_imports WHERE id=?", (import_id,)).fetchone():
        raise ValueError("Import not found")
    b.conn.execute("DELETE FROM gstr2b_imports WHERE id=?", (import_id,))
    b.conn.commit()


def imports(b: Books):
    out = []
    for i in b.conn.execute("SELECT * FROM gstr2b_imports ORDER BY period DESC"):
        counts = {r["status"]: r["n"] for r in b.conn.execute(
            "SELECT status, COUNT(*) n FROM gstr2b_docs WHERE import_id=? GROUP BY status", (i["id"],))}
        out.append({"id": i["id"], "period": i["period"], "filename": i["filename"], "imported_at": i["imported_at"],
                    "skipped": json.loads(i["skipped"] or "{}"), "counts": counts, "total": sum(counts.values())})
    return out


# ---------------------------------------------------------------------------------------------- matching
BOOK_KIND = {"Invoice": "Purchase", "Credit Note": "Debit Note", "Debit Note": "Purchase"}


def _period_bounds(period):
    y, m = int(period[:4]), int(period[5:])
    start = date(y, m, 1)
    end = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return start.isoformat(), end.isoformat()


def books_docs(b: Books, period):
    """Purchase invoices and debit notes (from suppliers with a GSTIN) up to the end of the period, with taxes."""
    start, end = _period_bounds(period)
    since = (date.fromisoformat(start) - timedelta(days=365)).isoformat()
    rows = b.conn.execute(
        """SELECT v.id, v.date, v.number, v.ref, i.kind, i.party_id, i.taxable, i.cgst, i.sgst, i.igst, i.total, p.name AS party, p.gstin
           FROM invoices i JOIN vouchers v ON v.id=i.voucher_id JOIN ledgers p ON p.id=i.party_id
           WHERE i.kind IN ('Purchase','Debit Note') AND v.date>=? AND v.date<=? ORDER BY v.date, v.id""", (since, end)).fetchall()
    return [{**dict(r), "ref": r["ref"] or f"{r['kind']} {r['number']}", "gstin": (r["gstin"] or "").upper(), "cess": 0} for r in rows]


def _taxes(d):
    return d["igst"] + d["cgst"] + d["sgst"]


def _diffs(doc, bk):
    """What differs between the 2B document and the books document (paise, 2B minus books)."""
    out = {"taxable": doc["taxable"] - bk["taxable"], "igst": doc["igst"] - bk["igst"], "cgst": doc["cgst"] - bk["cgst"],
           "sgst": doc["sgst"] - bk["sgst"]}
    return {k: v for k, v in out.items() if abs(v) > TOL}


def _reason(diffs):
    names = {"taxable": "taxable value", "igst": "IGST", "cgst": "CGST", "sgst": "SGST"}
    return "; ".join(f"{names[k]} differs by {fmt(abs(v))} ({'2B higher' if v > 0 else 'books higher'})" for k, v in diffs.items())


def rematch(b: Books, import_id):
    """(Re)do the automatic matching for an import. Matches made by hand are kept."""
    imp = b.conn.execute("SELECT period FROM gstr2b_imports WHERE id=?", (import_id,)).fetchone()
    if not imp:
        raise ValueError("Import not found")
    docs = [dict(d) for d in b.conn.execute("SELECT * FROM gstr2b_docs WHERE import_id=? ORDER BY id", (import_id,))]
    used = {r[0] for r in b.conn.execute("SELECT voucher_id FROM gstr2b_docs WHERE voucher_id IS NOT NULL AND "
                                         "(import_id<>? OR manual=1)", (import_id,))}
    books = [d for d in books_docs(b, imp["period"]) if d["id"] not in used and d["gstin"]]
    result = {}                                      # doc id -> (status, voucher_id, reason)
    auto = [d for d in docs if not d["manual"]]
    # pass 1: same supplier and same normalised number
    for doc in auto:
        pool = [x for x in books if x["id"] not in used and x["gstin"] == doc["ctin"] and x["kind"] == BOOK_KIND[doc["kind"]]
                and norm_no(x["ref"]) == norm_no(doc["number"])]
        if pool:
            bk = min(pool, key=lambda x: abs((date.fromisoformat(x["date"]) - date.fromisoformat(doc["date"])).days))
            used.add(bk["id"])
            diffs = _diffs(doc, bk)
            result[doc["id"]] = ("Mismatch", bk["id"], _reason(diffs)) if diffs else ("Matched", bk["id"], "")
    # pass 2: same supplier, same amounts, different number
    for doc in auto:
        if doc["id"] in result:
            continue
        pool = [x for x in books if x["id"] not in used and x["gstin"] == doc["ctin"] and x["kind"] == BOOK_KIND[doc["kind"]]
                and not _diffs(doc, x)]
        if pool:
            bk = min(pool, key=lambda x: abs((date.fromisoformat(x["date"]) - date.fromisoformat(doc["date"])).days))
            used.add(bk["id"])
            result[doc["id"]] = ("Probable", bk["id"], f"Invoice number differs: books have '{bk['ref']}', 2B has '{doc['number']}'")
        else:
            has_ledger = b.conn.execute("SELECT 1 FROM ledgers WHERE UPPER(gstin)=?", (doc["ctin"],)).fetchone()
            result[doc["id"]] = ("Missing in books", None,
                                 "" if has_ledger else "No ledger has this supplier's GSTIN: add it to the supplier's ledger to match")
    for did, (status, vid, reason) in result.items():
        b.conn.execute("UPDATE gstr2b_docs SET status=?, voucher_id=?, reason_note=? WHERE id=?", (status, vid, reason, did))
    b.conn.commit()


def link(b: Books, doc_id, voucher_id):
    """Match a 2B document to a purchase document by hand (also confirms a Probable or Mismatch)."""
    doc = b.conn.execute("SELECT * FROM gstr2b_docs WHERE id=?", (doc_id,)).fetchone()
    if not doc:
        raise ValueError("2B document not found")
    imp = b.conn.execute("SELECT period FROM gstr2b_imports WHERE id=?", (doc["import_id"],)).fetchone()
    bk = next((x for x in books_docs(b, imp["period"]) if x["id"] == voucher_id), None)
    if not bk:
        raise ValueError("That is not a purchase invoice or debit note on or before the end of this period")
    if b.conn.execute("SELECT 1 FROM gstr2b_docs WHERE voucher_id=? AND id<>?", (voucher_id, doc_id)).fetchone():
        raise ValueError("That invoice is already matched to another GSTR-2B document")
    diffs = _diffs(dict(doc), bk)
    b.conn.execute("UPDATE gstr2b_docs SET status=?, voucher_id=?, reason_note=?, manual=1 WHERE id=?",
                   ("Matched (manual)", voucher_id, ("Accepted by hand. " + _reason(diffs)) if diffs else "Matched by hand", doc_id))
    b.conn.commit()


def unlink(b: Books, doc_id):
    if not b.conn.execute("SELECT 1 FROM gstr2b_docs WHERE id=?", (doc_id,)).fetchone():
        raise ValueError("2B document not found")
    b.conn.execute("UPDATE gstr2b_docs SET status='Missing in books', voucher_id=NULL, reason_note='', manual=0 WHERE id=?", (doc_id,))
    b.conn.commit()
    imp = b.conn.execute("SELECT import_id FROM gstr2b_docs WHERE id=?", (doc_id,)).fetchone()[0]
    rematch(b, imp)


def candidates(b: Books, doc_id):
    """Unmatched purchase documents the user could link a 2B document to (same supplier GSTIN first)."""
    doc = b.conn.execute("SELECT * FROM gstr2b_docs WHERE id=?", (doc_id,)).fetchone()
    if not doc:
        raise ValueError("2B document not found")
    period = b.conn.execute("SELECT period FROM gstr2b_imports WHERE id=?", (doc["import_id"],)).fetchone()["period"]
    used = {r[0] for r in b.conn.execute("SELECT voucher_id FROM gstr2b_docs WHERE voucher_id IS NOT NULL AND id<>?", (doc_id,))}
    rows = [x for x in books_docs(b, period) if x["id"] not in used and x["kind"] == BOOK_KIND[doc["kind"]]]
    rows.sort(key=lambda x: (x["gstin"] != doc["ctin"], x["date"]))
    return rows[:200]


# ---------------------------------------------------------------------------------------------- reports
def _import_for(b, period):
    row = b.conn.execute("SELECT * FROM gstr2b_imports WHERE period=?", (period,)).fetchone()
    if not row:
        raise ValueError(f"GSTR-2B for {period[5:]}-{period[:4]} has not been imported. Use the GSTR-2B tab to import it.")
    return row


def _has_import(b, period):
    return b.conn.execute("SELECT 1 FROM gstr2b_imports WHERE period=?", (period,)).fetchone() is not None


def _heal(b: Books, imp):
    """A booked invoice that was deleted after a match leaves the 2B document unmatched again."""
    b.conn.execute("UPDATE gstr2b_docs SET manual=0 WHERE import_id=? AND voucher_id IS NULL AND manual=1", (imp["id"],))
    b.conn.commit()
    rematch(b, imp["id"])


ORDER = {"Mismatch": 0, "Probable": 1, "Missing in books": 2, "In books only": 3, "Matched (manual)": 4, "Matched": 5}


def rows(b: Books, period):
    """Every 2B document with its book match, then the month's purchases the supplier has not reported. Problems first."""
    imp = _import_for(b, period)
    _heal(b, imp)
    out = []
    bk = {d["id"]: d for d in books_docs(b, period)}
    for d in b.conn.execute("SELECT * FROM gstr2b_docs WHERE import_id=?", (imp["id"],)):
        x = bk.get(d["voucher_id"]) if d["voucher_id"] else None
        note = d["reason_note"] or ""
        if d["itc"] == "N":
            note = "ITC not available in 2B" + (f" ({d['reason']})" if d["reason"] else "") + ("; " + note if note else "")
        out.append({"doc_id": d["id"], "status": d["status"], "supplier": d["supplier"], "ctin": d["ctin"], "number": d["number"],
                    "kind": d["kind"], "date": d["date"], "taxable": d["taxable"], "tax": _taxes(d), "itc": d["itc"],
                    "book": {"id": x["id"], "ref": x["ref"], "taxable": x["taxable"], "tax": _taxes(x)} if x else None, "note": note})
    start, end = _period_bounds(period)
    linked = {r[0] for r in b.conn.execute("SELECT voucher_id FROM gstr2b_docs WHERE voucher_id IS NOT NULL")}
    for x in bk.values():
        if x["id"] not in linked and x["gstin"] and start <= x["date"] <= end:
            out.append({"doc_id": None, "status": "In books only", "supplier": x["party"], "ctin": x["gstin"], "number": "",
                        "kind": "", "date": x["date"], "taxable": 0, "tax": 0, "itc": "",
                        "book": {"id": x["id"], "ref": x["ref"], "taxable": x["taxable"], "tax": _taxes(x)},
                        "note": "Supplier has not reported it: ITC at risk"})
    out.sort(key=lambda t: (ORDER.get(t["status"], 9), t["supplier"].lower()))
    return out


def reconciliation(b: Books, period) -> Report:
    r = Report(f"GSTR-2B Reconciliation  {period[5:]}-{period[:4]}" + ("" if _has_import(b, period) else "  (not imported yet)"),
               ["Status", "Supplier", "GSTIN", "Invoice (2B)", "Date", "Taxable (2B)", "Tax (2B)", "ITC", "Invoice (books)",
                "Taxable (books)", "Tax (books)", "Note"])
    if not _has_import(b, period):
        return r                                   # the report shows a title only; the GSTR-2B tab explains how to import
    for t in rows(b, period):
        x = t["book"]
        r.rows.append([t["status"], t["supplier"], t["ctin"], t["number"], display_date(t["date"]),
                       fmt(t["taxable"]) if t["doc_id"] else "", fmt(t["tax"]) if t["doc_id"] else "",
                       {"Y": "Yes", "N": "No"}.get(t["itc"], ""), x["ref"] if x else "", fmt(x["taxable"]) if x else "",
                       fmt(x["tax"]) if x else "", t["note"]])
        if x:
            r.link(8, "voucher", x["id"])
        if t["status"] in ("Mismatch", "Probable", "Missing in books", "In books only"):
            r.mark_red([0])
    return r


def itc_summary(b: Books, period) -> Report:
    """ITC per GSTR-2B against ITC booked, split into what agrees and what does not."""
    r = Report(f"GSTR-2B ITC Summary  {period[5:]}-{period[:4]}" + ("" if _has_import(b, period) else "  (not imported yet)"),
               ["", "IGST", "CGST", "SGST", "Total"])
    if not _has_import(b, period):
        return r
    imp = _import_for(b, period)
    _heal(b, imp)
    heads = ("igst", "cgst", "sgst")
    z = lambda: {h: 0 for h in heads}
    sign = lambda d: -1 if d["kind"] == "Credit Note" else 1
    avail, notavail, matched, only2b = z(), z(), z(), z()
    for d in b.conn.execute("SELECT * FROM gstr2b_docs WHERE import_id=?", (imp["id"],)):
        s = -1 if d["kind"] == "Credit Note" else 1
        bucket = avail if d["itc"] == "Y" else notavail
        for h in heads:
            bucket[h] += s * d[h]
            if d["itc"] == "Y":
                (matched if d["voucher_id"] else only2b)[h] += s * d[h]
    start, end = _period_bounds(imp["period"])
    books, booksonly = z(), z()
    linked = {x[0] for x in b.conn.execute("SELECT voucher_id FROM gstr2b_docs WHERE voucher_id IS NOT NULL")}
    for x in books_docs(b, period):
        if not start <= x["date"] <= end:
            continue
        s = -1 if x["kind"] == "Debit Note" else 1
        for h in heads:
            books[h] += s * x[h]
            if x["id"] not in linked and x["gstin"]:
                booksonly[h] += s * x[h]
    lines = [("ITC available per GSTR-2B", avail), ("ITC not available per GSTR-2B (blocked / reversed)", notavail),
             ("ITC booked in your purchases this month", books), ("Of 2B ITC: matched with your books", matched),
             ("Of 2B ITC: not in your books (claim after booking)", only2b), ("Of your books: not in GSTR-2B (at risk)", booksonly)]
    for label, v in lines:
        r.rows.append([label] + [fmt(v[h]) for h in heads] + [fmt(sum(v.values()))])
    return r
