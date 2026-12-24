"""E-invoice (IRP) and e-way bill JSON for sales documents, built offline from the books.

This program never connects to the GST portals. It prepares the JSON you upload there:
  * e-invoice: the INV-01 schema (version 1.1), as a list, for the e-invoice portal's bulk upload / the offline tool
  * e-way bill: the bulk-generation format (version 1.0.0123), Part A with the transport details

Before a file is produced every document is checked and problems are explained in plain words (missing PIN code,
buyer GSTIN, HSN code, an invoice number the portal would reject...). After the portal answers, record the IRN and
acknowledgement (and the e-way bill number) against the document: they print on the invoice, and a document with an
IRN is locked against editing and deletion, as it would be on the portal.

Supported: Tax Invoices and Credit Notes to registered (B2B) buyers inside India. Not covered: exports, SEZ supplies,
reverse charge, e-commerce operators, dispatch-from / ship-to parties with their own GSTIN, and cancelling or
amending on the portal. Check a first file on the portal's own validator before relying on it.
"""
import json
import re
from datetime import datetime
from decimal import Decimal

from .accounting import Books, display_date
from .gst import STATES

DOC_TYPE = {"Sales": "INV", "Credit Note": "CRN"}
EWB_LIMIT = 5000000                                  # paise: an e-way bill is needed for goods worth more than Rs 50,000
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
DOCNO_RE = re.compile(r"^[A-Za-z1-9][A-Za-z0-9/-]{0,15}$")
VEHICLE_RE = re.compile(r"^[A-Z]{2}[0-9]{1,2}[A-Z]{0,3}[0-9]{4}$")
HSN_RE = re.compile(r"^[0-9]{4,8}$")
UQC = {"NOS": "NOS", "NO": "NOS", "NUMBERS": "NOS", "PCS": "PCS", "PC": "PCS", "PIECE": "PCS", "PIECES": "PCS", "KG": "KGS",
       "KGS": "KGS", "G": "GMS", "GM": "GMS", "GMS": "GMS", "L": "LTR", "LTR": "LTR", "LITRE": "LTR", "LITRES": "LTR", "ML": "MLT",
       "M": "MTR", "MTR": "MTR", "METER": "MTR", "METRE": "MTR", "BOX": "BOX", "BOXES": "BOX", "SET": "SET", "SETS": "SET",
       "PAIR": "PRS", "PAIRS": "PRS", "DOZEN": "DOZ", "DOZ": "DOZ", "UNIT": "UNT", "UNITS": "UNT", "TON": "TON", "TONNE": "TNE",
       "TONNES": "TNE", "BAG": "BAG", "BAGS": "BAG", "BOTTLE": "BTL", "BTL": "BTL", "CARTON": "CTN", "CTN": "CTN", "PACK": "PAC",
       "PKT": "PAC", "ROLL": "ROL", "SQM": "SQM", "SQFT": "SQF", "CM": "CMS", "BUNDLE": "BDL", "CAN": "CAN", "DRUM": "DRM"}


def _r(paise) -> float:
    return float((Decimal(int(paise)) / 100).quantize(Decimal("0.01")))


def _date(iso) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d/%m/%Y")


def _lines(text, n=100):
    """Split a free-text address into Addr1 / Addr2 (portal limit: 100 characters each)."""
    parts = [p.strip() for p in re.split(r"[\n,]+", text or "") if p.strip()]
    if not parts:
        return "", ""
    a1 = parts[0]
    rest = ", ".join(parts[1:])
    while len(a1) < 3 and rest:                          # the portal wants at least 3 characters
        a1, rest = a1 + ", " + rest, ""
    return a1[:n], rest[:n]


def _unit(name, service):
    key = re.sub(r"[^A-Z]", "", (name or "").upper())
    return UQC.get(key) or UQC.get((name or "").upper().strip()) or ("OTH" if service else "OTH")


class _Doc:
    """Everything one invoice needs, read once, with the problems found while reading it."""

    def __init__(self, b: Books, vid: int):
        self.b, self.vid, self.problems = b, vid, []
        v = b.conn.execute("SELECT * FROM vouchers WHERE id=?", (vid,)).fetchone()
        inv = b.conn.execute("SELECT * FROM invoices WHERE voucher_id=?", (vid,)).fetchone()
        if not v or not inv:
            raise ValueError("Invoice not found")
        self.v, self.inv = v, inv
        self.party = b.get_ledger(inv["party_id"])
        self.co = b.settings()
        self.lines = b.conn.execute(
            """SELECT l.*, i.name, i.hsn, i.unit, i.is_service FROM invoice_lines l JOIN stock_items i ON i.id=l.item_id
               WHERE l.voucher_id=? ORDER BY l.id""", (vid,)).fetchall()
        self.tcs = b.conn.execute("SELECT t.amount FROM invoice_tds t JOIN tax_sections s ON s.id=t.section_id "
                                  "WHERE t.voucher_id=? AND s.kind='TCS'", (vid,)).fetchone()
        self.tcs = self.tcs["amount"] if self.tcs else 0
        self.label = v["ref"] or f"{inv['kind']} {v['number']}"

    def need(self, ok, message):
        if not ok:
            self.problems.append(message)
        return ok

    # -- the two parties ------------------------------------------------------------------------
    def seller(self):
        co = self.co
        g = (co.get("gstin") or "").upper()
        self.need(GSTIN_RE.match(g), "Your company's GSTIN is missing or invalid (Admin > Company details).")
        a1, a2 = _lines(co.get("address"))
        self.need(a1, "Your company's address is missing (Admin > Company details).")
        self.need(co.get("city"), "Your company's city / location is missing (Admin > Company details).")
        self.need(re.fullmatch(r"[1-9][0-9]{5}", co.get("pincode") or ""), "Your company's 6-digit PIN code is missing (Admin > Company details).")
        d = {"Gstin": g, "LglNm": co.get("name") or "", "Addr1": a1, "Loc": co.get("city") or "",
             "Pin": int(co["pincode"]) if (co.get("pincode") or "").isdigit() else 0, "Stcd": g[:2]}
        if a2:
            d["Addr2"] = a2
        if re.fullmatch(r"[0-9]{6,12}", re.sub(r"\D", "", co.get("phone") or "")) and len(re.sub(r"\D", "", co.get("phone"))) <= 12:
            d["Ph"] = re.sub(r"\D", "", co["phone"])
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", co.get("email") or ""):
            d["Em"] = co["email"]
        return d

    def buyer(self):
        p, n = self.party, self.party["name"]
        g = (p["gstin"] or "").upper()
        if not self.need(g, f"{n} has no GSTIN. E-invoices are for registered buyers; add the GSTIN to the ledger "
                            "(Masters), or this sale does not need one."):
            g = ""
        else:
            self.need(GSTIN_RE.match(g), f"{n}: the GSTIN {g} is not in a valid format.")
        a1, a2 = _lines(p["address"])
        self.need(a1, f"{n}: address is missing (Masters > edit the ledger).")
        self.need(p["city"], f"{n}: city / location is missing (Masters).")
        self.need(re.fullmatch(r"[1-9][0-9]{5}", p["pincode"] or ""), f"{n}: 6-digit PIN code is missing (Masters).")
        stcd = g[:2] if g else (p["state"] or "")
        pos = (self.inv["pos"] or stcd or "").strip()
        self.need(stcd in STATES, f"{n}: the state could not be worked out (check the GSTIN).")
        self.need(pos in STATES, "The place of supply is not a valid state.")
        d = {"Gstin": g, "LglNm": n, "Pos": pos, "Addr1": a1, "Loc": p["city"],
             "Pin": int(p["pincode"]) if (p["pincode"] or "").isdigit() else 0, "Stcd": stcd}
        if a2:
            d["Addr2"] = a2
        return d

    def number(self):
        ref = self.v["ref"] or ""
        self.need(DOCNO_RE.match(ref), f"Document number '{ref}' will be rejected by the portal: use up to 16 letters, digits, / or -, "
                                       "not starting with 0 or a symbol (set a prefix such as INV/ under Admin > Invoices).")
        return ref

    def items(self):
        out = []
        for n, l in enumerate(self.lines, 1):
            svc = bool(l["is_service"])
            hsn = (l["hsn"] or "").strip()
            self.need(HSN_RE.match(hsn), f"{l['name']}: the {'SAC' if svc else 'HSN'} code must be 4 to 8 digits (Masters > items).")
            gross = l["taxable"] + l["discount"]
            out.append({"SlNo": str(n), "PrdDesc": l["name"][:300], "IsServc": "Y" if svc else "N", "HsnCd": hsn,
                        "Qty": float(l["qty"]), "Unit": _unit(l["unit"], svc), "UnitPrice": _r(l["rate"]), "TotAmt": _r(gross),
                        "Discount": _r(l["discount"]), "PreTaxVal": _r(l["taxable"]), "AssAmt": _r(l["taxable"]),
                        "GstRt": float(l["gst_rate"]), "IgstAmt": _r(l["igst"]), "CgstAmt": _r(l["cgst"]), "SgstAmt": _r(l["sgst"]),
                        "CesRt": 0, "CesAmt": 0, "OthChrg": 0, "TotItemVal": _r(l["taxable"] + l["cgst"] + l["sgst"] + l["igst"])})
            self.need(l["qty"] > 0, f"{l['name']}: quantity must be greater than zero.")
        self.need(out, "The document has no items.")
        return out


def build_einvoice(b: Books, vid: int):
    """(document dict, problems). The document is returned even when there are problems, so it can be inspected."""
    d = _Doc(b, vid)
    kind = d.inv["kind"]
    if not d.need(kind in DOC_TYPE, f"E-invoice JSON is made for Tax Invoices and Credit Notes, not for a {kind}."):
        return {}, d.problems
    seller, buyer, no = d.seller(), d.buyer(), d.number()
    items = d.items()
    inv = d.inv
    val = {"AssVal": _r(inv["taxable"]), "CgstVal": _r(inv["cgst"]), "SgstVal": _r(inv["sgst"]), "IgstVal": _r(inv["igst"]),
           "CesVal": 0, "StCesVal": 0, "Discount": 0, "OthChrg": _r(d.tcs), "RndOffAmt": _r(inv["round_off"]),
           "TotInvVal": _r(inv["total"] + d.tcs)}
    calc = sum(i["TotItemVal"] for i in items) + val["OthChrg"] + val["RndOffAmt"]
    d.need(abs(calc - val["TotInvVal"]) <= 1, f"The item totals ({calc:.2f}) do not add up to the invoice total ({val['TotInvVal']:.2f}).")
    d.need(abs(sum(i["AssAmt"] for i in items) - val["AssVal"]) <= 1, "The item values do not add up to the taxable value.")
    intra = seller["Stcd"] == buyer["Pos"]
    d.need(bool(inv["igst"]) != intra or not (inv["igst"] or inv["cgst"]),
           "The tax split does not fit the place of supply (CGST+SGST within the state, IGST between states): re-save the invoice.")
    doc = {"Version": "1.1",
           "TranDtls": {"TaxSch": "GST", "SupTyp": "B2B", "RegRev": "N", "EcmGstin": None, "IgstOnIntra": "N"},
           "DocDtls": {"Typ": DOC_TYPE[kind], "No": no, "Dt": _date(d.v["date"])},
           "SellerDtls": seller, "BuyerDtls": buyer, "ItemList": items, "ValDtls": val}
    ship = (inv["ship_to"] or "").strip()
    if ship:
        a1, a2 = _lines(ship)
        doc["ShipDtls"] = {"LglNm": buyer["LglNm"], "Addr1": a1, "Loc": buyer["Loc"], "Pin": buyer["Pin"], "Stcd": buyer["Stcd"]}
        if a2:
            doc["ShipDtls"]["Addr2"] = a2
        if buyer["Gstin"]:
            doc["ShipDtls"]["Gstin"] = buyer["Gstin"]
    if inv["trans_id"] or inv["vehicle_no"]:
        ew = {"Distance": inv["distance"], "TransMode": inv["trans_mode"]}
        if inv["trans_id"]:
            ew["TransId"] = inv["trans_id"]
        if inv["transporter"]:
            ew["TransName"] = inv["transporter"][:100]
        if inv["lr_no"]:
            ew["TransDocNo"] = inv["lr_no"]
            ew["TransDocDt"] = _date(d.v["date"])
        if inv["vehicle_no"]:
            veh = re.sub(r"[^A-Z0-9]", "", inv["vehicle_no"].upper())
            d.need(VEHICLE_RE.match(veh), f"Vehicle number '{inv['vehicle_no']}' is not in the usual format (like MH12AB1234).")
            ew["VehNo"], ew["VehType"] = veh, inv["veh_type"]
        doc["EwbDtls"] = ew
    return doc, d.problems


def build_ewb(b: Books, vid: int):
    """(bill dict for the bulk e-way bill upload, problems)."""
    d = _Doc(b, vid)
    inv = d.inv
    if not d.need(inv["kind"] == "Sales", f"E-way bill JSON is made for Tax Invoices (sales of goods), not for a {inv['kind']}."):
        return {}, d.problems
    goods = [l for l in d.lines if not l["is_service"]]
    d.need(goods, "An e-way bill is for goods; this invoice has only services.")
    seller, buyer, no = d.seller(), d.buyer(), d.number()
    d.need(buyer["Gstin"] or True, "")
    veh = re.sub(r"[^A-Z0-9]", "", (inv["vehicle_no"] or "").upper())
    mode = inv["trans_mode"]
    if mode == "1":
        d.need(veh or inv["trans_id"], "Enter the vehicle number or the transporter's ID (Invoices > Terms, shipping and transport details).")
    else:
        d.need(inv["lr_no"], "For rail, air or ship, enter the transport document number (LR / GR / RR / airway bill no.).")
    if veh:
        d.need(VEHICLE_RE.match(veh), f"Vehicle number '{inv['vehicle_no']}' is not in the usual format (like MH12AB1234).")
    for l in goods:
        d.need(HSN_RE.match((l["hsn"] or "").strip()), f"{l['name']}: the HSN code must be 4 to 8 digits (Masters > items).")
    main = max(goods, key=lambda l: l["taxable"], default=None)
    ship = (inv["ship_to"] or "").strip()
    t_a1, t_a2 = _lines(ship) if ship else (buyer["Addr1"], buyer.get("Addr2", ""))
    items = []
    for n, l in enumerate(goods, 1):
        half = l["gst_rate"] / 2.0
        intra = bool(l["cgst"] or l["sgst"]) or not l["igst"]
        items.append({"itemNo": n, "productName": l["name"][:100], "productDesc": l["name"][:100],
                      "hsnCode": int(l["hsn"]) if (l["hsn"] or "").isdigit() else 0, "quantity": float(l["qty"]),
                      "qtyUnit": _unit(l["unit"], False), "taxableAmount": _r(l["taxable"]),
                      "sgstRate": half if intra else 0, "cgstRate": half if intra else 0, "igstRate": 0 if intra else float(l["gst_rate"]),
                      "cessRate": 0, "cessNonadvol": 0})
    taxable = sum(l["taxable"] for l in goods)
    cg, sg, ig = (sum(l[k] for l in goods) for k in ("cgst", "sgst", "igst"))
    other = d.tcs + inv["round_off"] + sum(l["taxable"] + l["cgst"] + l["sgst"] + l["igst"] for l in d.lines if l["is_service"])
    total = taxable + cg + sg + ig + other
    bill = {"userGstin": seller["Gstin"], "supplyType": "O", "subSupplyType": 1, "subSupplyDesc": "", "docType": "INV",
            "docNo": no, "docDate": _date(d.v["date"]), "transType": 1,
            "fromGstin": seller["Gstin"], "fromTrdName": seller["LglNm"], "fromAddr1": seller["Addr1"], "fromAddr2": seller.get("Addr2", ""),
            "fromPlace": seller["Loc"], "fromPincode": seller["Pin"], "actFromStateCode": int(seller["Stcd"] or 0),
            "fromStateCode": int(seller["Stcd"] or 0),
            "toGstin": buyer["Gstin"] or "URP", "toTrdName": buyer["LglNm"], "toAddr1": t_a1, "toAddr2": t_a2,
            "toPlace": buyer["Loc"], "toPincode": buyer["Pin"], "actToStateCode": int(buyer["Stcd"] or 0),
            "toStateCode": int(buyer["Stcd"] or 0),
            "totalValue": _r(taxable), "cgstValue": _r(cg), "sgstValue": _r(sg), "igstValue": _r(ig), "cessValue": 0,
            "cessNonAdvolValue": 0, "otherValue": _r(other), "totInvValue": _r(total),
            "transMode": mode, "transDistance": str(inv["distance"]), "transporterName": inv["transporter"] or "",
            "transporterId": inv["trans_id"] or "", "transDocNo": inv["lr_no"] or "", "transDocDate": _date(d.v["date"]) if inv["lr_no"] else "",
            "vehicleNo": veh, "vehicleType": inv["veh_type"] if veh else "",
            "mainHsnCode": int(main["hsn"]) if main and (main["hsn"] or "").isdigit() else 0, "itemList": items}
    return bill, d.problems


# ---------------------------------------------------------------------------------------------- files
def einvoice_file(b: Books, ids, skip_invalid=False):
    """(JSON bytes, {voucher id: [problems]}). Without skip_invalid a single problem stops the file."""
    docs, bad = [], {}
    for vid in ids:
        doc, problems = build_einvoice(b, vid)
        if problems:
            bad[vid] = problems
        else:
            docs.append(doc)
    if bad and not skip_invalid:
        return None, bad
    if not docs:
        raise ValueError("There is nothing to export.")
    return json.dumps(docs, indent=2, ensure_ascii=False).encode("utf-8"), bad


def ewb_file(b: Books, ids, skip_invalid=False):
    bills, bad = [], {}
    for vid in ids:
        bill, problems = build_ewb(b, vid)
        if problems:
            bad[vid] = problems
        else:
            bills.append(bill)
    if bad and not skip_invalid:
        return None, bad
    if not bills:
        raise ValueError("There is nothing to export.")
    return json.dumps({"version": "1.0.0123", "billLists": bills}, indent=2, ensure_ascii=False).encode("utf-8"), bad


# ---------------------------------------------------------------------------------------------- portal results
def record(b: Books, vid, irn=None, ack_no=None, ack_date=None, ewb_no=None, ewb_date=None, ewb_valid=None):
    """Save what the portals returned. Only the fields given are changed."""
    inv = b.conn.execute("SELECT kind FROM invoices WHERE voucher_id=?", (vid,)).fetchone()
    if not inv:
        raise ValueError("Invoice not found")
    cur = b.conn.execute("SELECT * FROM einvoice_log WHERE voucher_id=?", (vid,)).fetchone()
    row = dict(cur) if cur else {"voucher_id": vid, "irn": "", "ack_no": "", "ack_date": "", "ewb_no": "", "ewb_date": "", "ewb_valid": ""}
    if irn is not None:
        irn = irn.strip().lower()
        if irn and not re.fullmatch(r"[0-9a-f]{64}", irn):
            raise ValueError("The IRN is a 64-character code of letters a-f and digits. Copy it exactly from the portal.")
        if irn and inv["kind"] not in DOC_TYPE:
            raise ValueError("Only Tax Invoices and Credit Notes carry an IRN.")
        row["irn"] = irn
    if ack_no is not None:
        if ack_no.strip() and not re.fullmatch(r"[0-9]{1,20}", ack_no.strip()):
            raise ValueError("The acknowledgement number is digits only.")
        row["ack_no"] = ack_no.strip()
    for key, val in (("ack_date", ack_date), ("ewb_date", ewb_date), ("ewb_valid", ewb_valid)):
        if val is not None:
            row[key] = _iso_dt(val) if val.strip() else ""
    if ewb_no is not None:
        if ewb_no.strip() and not re.fullmatch(r"[0-9]{12}", ewb_no.strip()):
            raise ValueError("An e-way bill number has 12 digits.")
        row["ewb_no"] = ewb_no.strip()
    if row["irn"] and not row["ack_no"]:
        raise ValueError("Enter the acknowledgement number with the IRN.")
    if not any(row[k] for k in ("irn", "ack_no", "ack_date", "ewb_no", "ewb_date", "ewb_valid")):
        b.conn.execute("DELETE FROM einvoice_log WHERE voucher_id=?", (vid,))
    else:
        b.conn.execute("INSERT OR REPLACE INTO einvoice_log(voucher_id, irn, ack_no, ack_date, ewb_no, ewb_date, ewb_valid) "
                       "VALUES (?,?,?,?,?,?,?)", (vid, row["irn"], row["ack_no"], row["ack_date"], row["ewb_no"], row["ewb_date"], row["ewb_valid"]))
    b.conn.commit()


def _iso_dt(text):
    text = text.strip()
    for f in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, f).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"Unreadable date: {text!r}")


def clear(b: Books, vid, what):
    """Remove a recorded IRN (after cancelling it on the portal) or e-way bill number."""
    if what == "irn":
        record(b, vid, irn="", ack_no="", ack_date="")
    elif what == "ewb":
        record(b, vid, ewb_no="", ewb_date="", ewb_valid="")
    else:
        raise ValueError("Choose irn or ewb")


def status_rows(b: Books, start, end):
    """Sales invoices and credit notes in a period with where each stands."""
    out = []
    for r in b.conn.execute(
            """SELECT v.id, v.date, v.number, v.ref, i.kind, i.total, p.name AS party, p.gstin FROM invoices i
               JOIN vouchers v ON v.id=i.voucher_id JOIN ledgers p ON p.id=i.party_id
               WHERE i.kind IN ('Sales','Credit Note') AND v.date>=? AND v.date<=? ORDER BY v.date DESC, v.id DESC""", (start, end)):
        log = b._einv_log(r["id"]) or {}
        einv_problems = build_einvoice(b, r["id"])[1] if r["gstin"] else ["Buyer has no GSTIN: not an e-invoice document."]
        ewb_problems = build_ewb(b, r["id"])[1] if r["kind"] == "Sales" else []
        out.append({"id": r["id"], "date": r["date"], "number": r["ref"] or f"{r['kind']} {r['number']}", "kind": r["kind"],
                    "party": r["party"], "total": r["total"], "irn": log.get("irn", ""), "ack_no": log.get("ack_no", ""),
                    "ack_date": log.get("ack_date", ""), "ewb_no": log.get("ewb_no", ""), "ewb_valid": log.get("ewb_valid", ""),
                    "einv_problems": einv_problems, "ewb_problems": ewb_problems, "ewb_needed": r["kind"] == "Sales" and r["total"] > EWB_LIMIT})
    return out
