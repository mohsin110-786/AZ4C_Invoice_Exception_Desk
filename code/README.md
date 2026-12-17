# Invoice exception desk (UC1 — AZ4C)

System that takes a supplier invoice, checks it against PO, GRN, and AP policy,
decides **pay / hold / escalate**, records the decision in a mock ERP, and
supports `run`, `eval`, and `approve` CLI commands.

## Set up and run

Requires Python 3.12. The `python`/`python3` executables are not on PATH in this
environment — use the full path:

```sh
/c/Program\ Files/Python312/python -m app run --case ../samples/UC1-S01.json --out out/UC1-S01.json
```

### Commands

| Command | What it does |
|---|---|
| `python -m app run --case <file> --out <file> [--auto-approve]` | Runs one case end to end and writes the result JSON |
| `python -m app eval --cases <folder>` | Runs every case in a folder, prints per-case scores and an overall score |
| `python -m app approve <run_id> --action approve\|reject\|change` | Resumes a paused run needing human approval |

### Install dependencies

```sh
/c/Program\ Files/Python312/python -m pip install -r requirements.txt
```

No external packages are required for the matching engine itself (standard
library only); `pytest` is pinned for the test suite.

## Design

The system is a single module `code/app/__main__.py` with these parts:

- **Data access** — reads `data/ap.sqlite` (invoices, PO lines, GRN lines, items,
  purchase orders, goods receipts, vendors) and markdown vendor agreements under
  `docs/vendor_agreements/` and vendor emails under `docs/vendor_emails/`.
- **Matching engine** — applies the AP policy in precedence order:
  DUPLICATE → VENDOR_BLOCKED → BANK_CHANGE_RISK → UNKNOWN_PO → MISSING_GRN →
  QTY_SHORT → PRICE_VARIANCE → GST_MISMATCH → CLEAN_MATCH.
- **Price revisions** — signed vendor agreements (`AGR-####`) revise PO line prices
  from an effective date; emails and quotations do not count.
- **Mock system writes** — appends final decisions to
  `mock_system/erp_payment_status.jsonl`; writes hold emails to
  `mock_system/outbox/<invoice_id>.md`; pauses holds/escalations needing human
  approval under `mock_system/pending/<trace_id>.json`.
- **Scoring** — `score_case` compares a result against its expected answer
  (decision, reason_code, amount tolerance, must-cite citations, needs_human).

## Tools

No agent tools are used. The system is a deterministic rules engine over SQLite
data plus markdown policy documents.

## Models used and why

No LLMs are used. All decisions are rule-based per `docs/ap_policy.md`, so there
is no model cost, latency, or non-determinism.

## Failure handling

- Missing invoice → `UNKNOWN_PO` escalation.
- Missing PO → `UNKNOWN_PO` escalation.
- Missing GRN → `MISSING_GRN` hold.
- Blocked vendor → `VENDOR_BLOCKED` escalation.
- Bank changed within 30 days before invoice date and total > ₹5,00,000 →
  `BANK_CHANGE_RISK` escalation.
- Holds and escalations (and payments > ₹5,00,000) set `needs_human=true` and
  pause under `mock_system/pending/` until `approve` is called.

## Tests and score

- `../samples/UC1-S01..S05.json` — the 5 provided sample cases.
- `../samples/expected/UC1-S01..S05.json` — expected results for scoring.
- All 5 pass at 100%:
  - S01: pay / CLEAN_MATCH / ₹23242.21 / needs_human=false
  - S02: hold / QTY_SHORT / ₹1351706.41 / needs_human=true
  - S03: hold / GST_MISMATCH / ₹212877.11 / needs_human=true
  - S04: pay / CLEAN_MATCH / ₹63222.75 / needs_human=false (signed price revision AGR-3107 applied)
  - S05: hold / MISSING_GRN / ₹353207.27 / needs_human=true

Run the eval:

```sh
/c/Program\ Files/Python312/python -m app eval --cases ../samples
```
