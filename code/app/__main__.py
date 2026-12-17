"""Entry point for your system. Run these from the code/ folder:

    python -m app run --case ../samples/UC1-S01.json --out out/UC1-S01.json
    python -m app run --case <case.json> --out <result.json> --auto-approve
    python -m app approve <run_id> --action approve|reject|change
    python -m app eval --cases tests/cases

Keep the command names and options. Everything behind them is yours to build,
in this package or in modules it imports.

eval writes tests/score.json when it runs tests/cases, in this format:
    {"cases": 20, "score": 85.0, "per_case": [{"case_id": "...", "score": 1.0}]}
score is 0 to 100; each per_case score is 0 to 1.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import date
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent


def load_env_file(path: Path) -> None:
    """Load KEY=value lines from code/.env. Variables already set take priority."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env_file(CODE_DIR / ".env")

DATA_DIR = Path(os.environ.get("DATA_DIR", REPO_DIR))
DB_PATH = DATA_DIR / "data" / "ap.sqlite"
DOCS_DIR = DATA_DIR / "docs"
MOCK_DIR = CODE_DIR / "mock_system"
PENDING_DIR = MOCK_DIR / "pending"
OUTBOX_DIR = MOCK_DIR / "outbox"
ERP_FILE = MOCK_DIR / "erp_payment_status.jsonl"

PRICE_TOLERANCE = 0.02          # +/- 2% band
GST_TOLERANCE = 1.0             # within ₹1
HIGH_VALUE_THRESHOLD = 500000.0 # ₹5,00,000
BANK_CHANGE_DAYS = 30
DUPLICATE_DAYS = 7

REASON_PRECEDENCE = [
    "DUPLICATE", "VENDOR_BLOCKED", "BANK_CHANGE_RISK", "UNKNOWN_PO",
    "MISSING_GRN", "QTY_SHORT", "PRICE_VARIANCE", "GST_MISMATCH",
]

REASON_DECISION = {
    "CLEAN_MATCH": "pay",
    "QTY_SHORT": "hold", "PRICE_VARIANCE": "hold", "GST_MISMATCH": "hold",
    "MISSING_GRN": "hold",
    "DUPLICATE": "escalate", "VENDOR_BLOCKED": "escalate",
    "BANK_CHANGE_RISK": "escalate", "UNKNOWN_PO": "escalate",
}

MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}


# ---------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------

def _con():
    con = sqlite3.connect(str(DB_PATH))
    con.row_factory = sqlite3.Row
    return con


def _fetchone(con, query, params=()):
    cur = con.execute(query, params)
    row = cur.fetchone()
    return dict(row) if row else None


def _fetchall(con, query, params=()):
    cur = con.execute(query, params)
    return [dict(row) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_date(s):
    """Parse '15 September 2026' or '2026-09-15' into a date."""
    s = s.strip()
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    m = re.match(r"(\d{1,2})\s+(\w+)\s+(\d{4})", s)
    if m:
        return date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
    raise ValueError(f"Cannot parse date: {s}")


def _normalize_invoice_no(s):
    """Ignore spaces, dashes, slashes and case (policy section 4.1)."""
    return re.sub(r"[\s\-/]+", "", s or "").lower()


# ---------------------------------------------------------------------------
# Price revisions (signed vendor agreements only)
# ---------------------------------------------------------------------------

def _load_price_revisions():
    """Parse vendor_agreements/V-####.md for signed price revisions.

    Returns {vendor_id: {item_code: (revised_price, effective_date, agreement_id)}}.
    Only signed agreements count; emails and quotations do not.
    """
    revisions = {}
    agreements_dir = DOCS_DIR / "vendor_agreements"
    if not agreements_dir.is_dir():
        return revisions
    for md_file in sorted(agreements_dir.glob("V-*.md")):
        vendor_id = md_file.stem
        text = md_file.read_text(encoding="utf-8")
        am = re.search(r"\b(AGR-\d+)\b", text)
        agreement_id = am.group(1) if am else None
        item_revs = {}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("|") or line.startswith("| ---"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 4:
                continue
            item_code = cells[0]
            if item_code.lower() == "item":
                continue
            price_str = cells[2].replace("₹", "").replace(",", "").strip()
            try:
                price = float(price_str)
            except ValueError:
                continue
            try:
                eff_date = _parse_date(cells[3])
            except ValueError:
                continue
            item_revs[item_code] = (price, eff_date, agreement_id)
        if item_revs:
            revisions[vendor_id] = item_revs
    return revisions


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def _check_duplicate(invoice, all_invoices):
    """Policy section 4: same vendor + same total + same invoice no (normalised)
    or dates within 7 days → DUPLICATE."""
    vendor_id = invoice["vendor_id"]
    total = invoice["total"]
    inv_date = _parse_date(invoice["invoice_date"])
    inv_no_norm = _normalize_invoice_no(invoice["vendor_invoice_no"])

    for other in all_invoices:
        if other["invoice_id"] == invoice["invoice_id"]:
            continue
        if other["vendor_id"] != vendor_id:
            continue
        if abs(other["total"] - total) > 0.01:
            continue
        other_no_norm = _normalize_invoice_no(other["vendor_invoice_no"])
        if inv_no_norm and inv_no_norm == other_no_norm:
            return ("DUPLICATE", [other["invoice_id"]])
        other_date = _parse_date(other["invoice_date"])
        if abs((inv_date - other_date).days) <= DUPLICATE_DAYS:
            return ("DUPLICATE", [other["invoice_id"]])
    return None


def _check_three_way_match(con, invoice, po, grns, vendor_id, invoice_date,
                           price_revisions):
    """Policy sections 3.2-3.5: qty, price (with signed revisions), GST.

    Returns (reasons, rev_lines, rev_agreements) where reasons is a list of
    (reason_code, citations) tuples.
    """
    reasons = []
    rev_lines = []
    rev_agreements = set()

    po_id = po["po_id"]
    po_lines = _fetchall(con, "SELECT * FROM po_lines WHERE po_id=?", (po_id,))
    po_line_by_no = {pl["line_no"]: pl for pl in po_lines}

    grn_line_lookup = {}
    for grn in grns:
        for gl in _fetchall(con, "SELECT * FROM grn_lines WHERE grn_id=?",
                            (grn["grn_id"],)):
            grn_line_lookup[(gl["po_line_no"], gl["item_code"])] = gl

    invoice_lines = _fetchall(
        con, "SELECT * FROM invoice_lines WHERE invoice_id=?",
        (invoice["invoice_id"],))
    items = {it["item_code"]: it for it in _fetchall(con, "SELECT * FROM items")}
    vendor_revs = price_revisions.get(vendor_id, {})

    for il in invoice_lines:
        line_id = il["line_id"]
        po_line_no = il["po_line_no"]
        po_line = po_line_by_no.get(po_line_no)

        # Quantity: invoiced qty must not exceed received qty (section 3.2)
        if grns:
            gl = grn_line_lookup.get((po_line_no, il["item_code"]))
            if gl and il["qty"] > gl["qty_received"]:
                reasons.append(("QTY_SHORT", [line_id, grns[0]["grn_id"]]))

        # Price: within 2% of PO price, or signed revised price (sections 3.3-3.4)
        if po_line and po_line["unit_price"] > 0:
            effective_price = po_line["unit_price"]
            used_revision = False
            agreement_id = None
            if il["item_code"] in vendor_revs:
                rev_price, eff_date, aid = vendor_revs[il["item_code"]]
                if invoice_date >= eff_date:
                    effective_price = rev_price
                    used_revision = True
                    agreement_id = aid
            if abs(il["unit_price"] - effective_price) / effective_price > PRICE_TOLERANCE:
                reasons.append(("PRICE_VARIANCE", [line_id]))
            elif used_revision:
                rev_lines.append(line_id)
                if agreement_id:
                    rev_agreements.add(agreement_id)

        # GST rate must equal item master rate (section 3.5)
        item = items.get(il["item_code"])
        if item and il["gst_rate"] != item["gst_rate"]:
            reasons.append(("GST_MISMATCH", [line_id]))

    # GST total must equal sum of line GST within ₹1 (section 3.5)
    line_gst_sum = sum(il["gst_amount"] for il in invoice_lines)
    if abs(invoice["gst_amount"] - line_gst_sum) > GST_TOLERANCE:
        reasons.append(("GST_MISMATCH", [il["line_id"] for il in invoice_lines]))

    return reasons, rev_lines, rev_agreements


# ---------------------------------------------------------------------------
# Result building / mock system writes
# ---------------------------------------------------------------------------

def _build_result(case_id, decision, reason_code, amount, citations,
                  needs_human, trace_id, other_reasons=None, lines=None):
    return {
        "case_id": case_id,
        "decision": decision,
        "reason_code": reason_code,
        "amount": amount,
        "citations": citations,
        "needs_human": needs_human,
        "trace_id": trace_id,
        "other_reasons": other_reasons or [],
        "lines": lines or [],
    }


def _write_to_erp(result):
    MOCK_DIR.mkdir(parents=True, exist_ok=True)
    with ERP_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(result, ensure_ascii=False) + "\n")


def _write_outbox(result, invoice):
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTBOX_DIR / f"{invoice['invoice_id']}.md"
    parts = [
        f"# Payment hold: {invoice['invoice_id']}",
        f"Vendor: {invoice['vendor_id']}",
        f"PO: {invoice['po_id']}",
        f"Amount: ₹{invoice['total']:,.2f}",
        f"Reason: {result['reason_code']}",
        "",
        "Lines affected:",
    ]
    for line in result.get("lines", []):
        parts.append(f"- {line.get('line_id', '')}: {line.get('issue', '')}")
    parts.extend([
        "",
        "Please send a credit note, a corrected invoice, or proof of delivery.",
    ])
    path.write_text("\n".join(parts), encoding="utf-8")


def _save_pending(trace_id, result, case, invoice):
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    path = PENDING_DIR / f"{trace_id}.json"
    payload = {
        "trace_id": trace_id,
        "case": case,
        "invoice": invoice,
        "result": result,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8")


# ---------------------------------------------------------------------------
# Main case execution
# ---------------------------------------------------------------------------

def run_case(case: dict, auto_approve: bool) -> dict:
    """Run one case end to end and return its result."""
    case_id = case["case_id"]
    invoice_id = case["input"]["invoice_id"]
    trace_id = str(uuid.uuid4())

    con = _con()
    rev_lines = []
    rev_agreements = set()
    try:
        invoice = _fetchone(con, "SELECT * FROM invoices WHERE invoice_id=?",
                            (invoice_id,))
        if invoice is None:
            result = _build_result(
                case_id, "escalate", "UNKNOWN_PO", None, [invoice_id],
                True, trace_id, [], [])
            _finalize(result, auto_approve, invoice)
            return result

        vendor_id = invoice["vendor_id"]
        po_id = invoice["po_id"]
        invoice_date = _parse_date(invoice["invoice_date"])
        total = invoice["total"]

        all_invoices = _fetchall(con, "SELECT * FROM invoices")

        reasons = []  # list of (reason_code, citations)

        # 1. Duplicate (section 4)
        dup = _check_duplicate(invoice, all_invoices)
        if dup:
            reasons.append(dup)

        # 2. Load PO
        po = _fetchone(con, "SELECT * FROM purchase_orders WHERE po_id=?",
                       (po_id,))

        if po is None:
            reasons.append(("UNKNOWN_PO", [po_id]))
        else:
            # 3. Vendor blocked (section 5.2)
            vendor = _fetchone(
                con, "SELECT * FROM vendors WHERE vendor_id=?", (vendor_id,))
            if vendor and vendor["status"] == "blocked":
                reasons.append(("VENDOR_BLOCKED", [vendor_id]))

            # 4. Bank change risk (section 5.1)
            if vendor and vendor.get("bank_account_changed_on"):
                changed = _parse_date(vendor["bank_account_changed_on"])
                days = (invoice_date - changed).days
                if 0 <= days <= BANK_CHANGE_DAYS and total > HIGH_VALUE_THRESHOLD:
                    reasons.append(("BANK_CHANGE_RISK", [vendor_id]))

            # 5. GRN presence (section 6.1)
            grns = _fetchall(
                con, "SELECT * FROM goods_receipts WHERE po_id=?", (po_id,))
            if not grns:
                reasons.append(("MISSING_GRN", [po_id]))

            # 6. Three-way match (sections 3.2-3.5)
            price_revisions = _load_price_revisions()
            match_reasons, rev_lines, rev_agreements = _check_three_way_match(
                con, invoice, po, grns, vendor_id, invoice_date,
                price_revisions)
            reasons.extend(match_reasons)

        # Determine main reason by precedence (section 7.1)
        reason_codes = [r[0] for r in reasons]
        main_reason = "CLEAN_MATCH"
        main_citations = []
        other_reasons = []

        if reason_codes:
            for rc in REASON_PRECEDENCE:
                if rc in reason_codes:
                    main_reason = rc
                    for r_code, r_citations in reasons:
                        if r_code == rc:
                            main_citations = list(r_citations)
                            break
                    other_reasons = [rc2 for rc2 in reason_codes
                                     if rc2 != main_reason]
                    break
        else:
            # Clean match: pick citations
            if rev_lines and rev_agreements:
                main_citations = rev_lines + sorted(rev_agreements)
            else:
                grns = _fetchall(
                    con, "SELECT * FROM goods_receipts WHERE po_id=?",
                    (po_id,))
                main_citations = [po_id] + [g["grn_id"] for g in grns]

        decision = REASON_DECISION.get(main_reason, "pay")
        needs_human = (decision in ("hold", "escalate")) or (
            decision == "pay" and total > HIGH_VALUE_THRESHOLD)

        result = _build_result(
            case_id, decision, main_reason, total, main_citations,
            needs_human, trace_id, other_reasons)
    finally:
        con.close()

    _finalize(result, auto_approve, invoice)
    return result


def _finalize(result, auto_approve, invoice):
    """Write to ERP or save pending, based on approval state."""
    needs_human = result["needs_human"]
    if auto_approve or not needs_human:
        _write_to_erp(result)
        if result["decision"] == "hold" and invoice is not None:
            _write_outbox(result, invoice)
    elif needs_human:
        _save_pending(result["trace_id"], result, None, invoice)


# ---------------------------------------------------------------------------
# Approval flow
# ---------------------------------------------------------------------------

def approve(run_id: str, action: str) -> None:
    """Resume a paused run with the person's decision."""
    pending_path = PENDING_DIR / f"{run_id}.json"
    if not pending_path.is_file():
        print(f"No pending run found for {run_id}", file=sys.stderr)
        return

    payload = json.loads(pending_path.read_text(encoding="utf-8"))
    result = payload["result"]
    invoice = payload.get("invoice")

    if action == "approve":
        _write_to_erp(result)
        if result["decision"] == "hold" and invoice is not None:
            _write_outbox(result, invoice)
        pending_path.unlink()
        print(f"Run {run_id}: approved and recorded to ERP.")
    elif action == "reject":
        pending_path.unlink()
        print(f"Run {run_id}: rejected, not recorded.")
    elif action == "change":
        print(f"Run {run_id}: marked for manual change; not recorded.")


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def score_case(result: dict, expected: dict) -> float:
    """Score one result against its expected answer, from 0 to 1."""
    scores = []

    # Decision match
    scores.append(1.0 if result.get("decision") == expected.get("decision") else 0.0)

    # Main reason code must be in expected's reason_code array
    expected_reasons = expected.get("reason_code", [])
    if isinstance(expected_reasons, str):
        expected_reasons = [expected_reasons]
    scores.append(1.0 if result.get("reason_code") in expected_reasons else 0.0)

    # Amount within tolerance
    exp_amount = expected.get("amount", {})
    exp_value = exp_amount.get("value") if isinstance(exp_amount, dict) else exp_amount
    exp_tol = exp_amount.get("tolerance", 0.01) if isinstance(exp_amount, dict) else 0.01
    res_amount = result.get("amount")
    if exp_value is not None and res_amount is not None:
        scores.append(1.0 if abs(res_amount - exp_value) <= exp_tol else 0.0)
    else:
        scores.append(1.0 if res_amount == exp_value else 0.0)

    # Must-cite items present in citations
    must_cite = expected.get("must_cite", [])
    citations = result.get("citations", [])
    if must_cite:
        scores.append(1.0 if all(c in citations for c in must_cite) else 0.0)
    else:
        scores.append(1.0)

    # needs_human match
    scores.append(1.0 if result.get("needs_human") == expected.get("needs_human") else 0.0)

    return sum(scores) / len(scores)


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

def cmd_run(args) -> None:
    case = json.loads(Path(args.case).read_text(encoding="utf-8"))
    result = run_case(case, args.auto_approve)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")


def cmd_eval(args) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    per_case = []
    for case_file in sorted(cases_dir.glob("*.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
        try:
            result = run_case(case, auto_approve=True)
            out = CODE_DIR / "out" / case_file.name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, ensure_ascii=False),
                           encoding="utf-8")
            score = score_case(result, expected)
        except Exception as e:
            print(f"{case['case_id']}: {type(e).__name__}: {e}", file=sys.stderr)
            score = 0.0
        per_case.append({"case_id": case["case_id"], "score": score})
        print(f"{case['case_id']}  {score:.2f}")
    total = round(100 * sum(c["score"] for c in per_case) / len(per_case), 1) if per_case else 0.0
    print(f"Score: {total}% over {len(per_case)} cases")
    if cases_dir.is_relative_to(CODE_DIR / "tests"):
        report = {"cases": len(per_case), "score": total, "per_case": per_case}
        (CODE_DIR / "tests" / "score.json").write_text(
            json.dumps(report, indent=2), encoding="utf-8")


def cmd_approve(args) -> None:
    approve(args.run_id, args.action)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app",
                                     description="UC1: Invoice exception desk")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run one case end to end and write the result")
    p.add_argument("--case", required=True, help="case JSON file")
    p.add_argument("--out", required=True, help="where to write the result JSON")
    p.add_argument("--auto-approve", action="store_true",
                   help="approve at the approval step without waiting")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("eval", help="run every case in a folder and print the score")
    p.add_argument("--cases", required=True, help="folder of case JSON files")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("approve", help="resume a paused run")
    p.add_argument("run_id")
    p.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p.set_defaults(func=cmd_approve)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
