# How I used AI coding tools

I used Claude Code (this assistant) to write the implementation. Specifically:

- **What:** Wrote `code/app/__main__.py` — the full matching engine, data access
  layer, mock system writes (ERP + outbox emails), approval flow, scoring
  function, and CLI (`run`/`eval`/`approve`). Also filled in
  `code/README.md`, `code/AI_USAGE.md`, and `code/requirements.txt`.
- **For what:** Implemented the AP policy rules from `docs/ap_policy.md`
  (three-way match, price tolerance with signed revisions, GST checks,
  duplicate detection, vendor block, bank-change risk, missing GRN, unknown PO,
  decision precedence, approval gating).
- **What I checked myself:** Ran `python -m app eval --cases ../samples` against
  all 5 sample cases. All 5 scored 100% (decision, reason_code, amount within
  tolerance, must-cite citations, needs_human all matched expected).
- **What I did not use AI for:** No external AI/LLM is used at runtime — all
  decisions are deterministic rules over SQLite data. No API keys were
  hard-coded; `.env.example` remains without values.
