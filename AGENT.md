# AGENT.md

- **Track:** Open Track
- **Job:** overnight accounts payable for one small company: read the AP inbox, decide every document, pay what policy allows, hold or refuse the rest, tell the office manager what happened.
- **Models:** `claude-opus-5-5` for both roles, through the Anthropic Python SDK (Messages API). Effort `medium`. Opus 5.5 always thinks adaptively. Server-side refusal fallback is on (beta `server-side-fallback-2026-07-01`, `fallbacks="default"`): if Opus 5.5's safety classifier declines a request, which a hostile email could provoke, the API re-runs it on the fallback model Anthropic recommends. The trace records which model answered each call and prices it at that model's rate (an unknown model at the dearest known rate). If every model declines, the document is held as unreadable, or the clerk stops and its undecided cases are held. Set `NIGHTCLERK_MODEL` to change the model, `NIGHTCLERK_FALLBACKS=off` to turn fallback off.
- **Stack:** Python 3.12, the Anthropic Python SDK, pypdf (PDF text), FastAPI and uvicorn (sandbox bank), aiosmtpd (sandbox mail), the standard library's imaplib and smtplib (a real mailbox, optional), SQLite (ledger and bank), rich (live monitor). Managed with uv.
- **Human in the loop:** none on the normal path. A person reads the morning digest, decides the held cases, and is the only one who can reset the kill switch.

## Architecture

Two models with different jobs and different powers, and deterministic code between them and the money.

```
 real mailbox ── fetch.py (IMAP, read-only) ──┐
 sandbox mail server (SMTP) ──────────────────┴──> inbox (Maildir)     drop folder
                                                        │                   │
       ┌────────────────────────────────────────────────┴───────────────────┘
       v
 ┌───────────┐   parse.py: MIME, HTML to text with hidden text kept and labelled,
 │  parser   │   invisible characters removed, link domains, attachments, signals.
 └─────┬─────┘   pdf.py: PDFs parsed in a separate process (pypdf, size, page and
       │         time limits); text drawn invisible, white, tiny or off the page is
       │         kept apart and labelled hidden; scans and locked PDFs are unreadable.
       v
 ┌───────────┐   reader.py: one call per document, no tools, output forced to a
 │  READER   │   strict JSON schema (output_config.format). The document is fenced
 │  model    │   in a per-document tag it cannot close. It reports what the document
 └─────┬─────┘   says, including any requests aimed at the reader, as data.
       v
 ┌───────────┐   reader.py validate(): every field re-checked in code. Free text in
 │ validate  │   a structured field is dropped (an invoice number with a sentence in
 └─────┬─────┘   it becomes null). IBAN mod-97, ISO currency, PO format, exact amounts,
       │         arithmetic of lines, subtotal, tax and total.
       v
 ┌───────────┐   policy.py evaluate(): 29 named checks against our own records
 │  policy   │   (vendor master, sender domain and look-alikes, the mail server's
 │           │   SPF/DKIM/DMARC verdict on fetched mail, Reply-To, PO exists,
 └─────┬─────┘   belongs to vendor, open, enough left, total found in the document,
       │         caps, duplicates, hidden content, secrecy, text aimed at an AI).
       │         Output: a case file of our codes, numbers and IDs. No sender text.
       v
 ┌───────────┐   clerk.py: the planning model. Sees the queue and case files only.
 │  CLERK    │   Decides each case and calls tools, several in parallel per turn.
 │  model    │   Hand-written loop so the kill switch can stop it between any two
 └─────┬─────┘   tool calls.
       v
 ┌───────────┐   tools.py: every tool re-validates. schedule_payment takes a case ID
 │  tools    │   and re-runs all 29 checks; payee, IBAN and amount come from our
 └─────┬─────┘   records. Emails come from fixed templates to addresses on file.
       v
 sandbox bank (bank/server.py)      sandbox mail (mail/server.py, mail/outbound.py)
```

Around the loop: `fetch.py` (copies new mail from a real mailbox, read-only, with its server's sender verdict), `importer.py` (vendors and POs from CSV), `runner.py` (one run, start to finish), `replies.py` (the office manager's replies, settled in code), `killswitch.py` and `interrupt.py` (stopping it), `trace.py` (hash-chained audit log), `monitor.py` (live view), `digest.py` (morning report), `ledger.py` (SQLite: vendors, POs, staff, documents, cases, payments, runs, approval codes, replies).

### Approval by reply

When an invoice from a vendor on file is held only for want of a purchase order, `ask_owner_for_po` puts a one-time code in its email to the office manager: 12 characters from Crockford's base32 alphabet (60 random bits), valid 14 days. The ledger keeps only its SHA-256. She replies with the first line `APPROVE <code>` or `REFUSE <code>`.

`replies.py` takes any message that answers one of those requests, or that starts with such a command, out of the inbox before anything is read, so no model ever sees one. A reply approves only if its From header is her address and nothing else, the first line she wrote is the command, the code is live and unexpired, and its case is still on hold. Approval records a purchase order (`PO-REPLY-<case>`) for exactly the vendor and amount the code was sent for, usable by that one case only, and puts the case back in the queue with its first night's reading. The checks and the clerk then run as on any night. Every reply, and its outcome, is recorded in one ledger transaction, and the code is blanked out of the trace's copy of the email. A live code that turns up in anyone else's message is cancelled. The code is not offered where a PO would not be enough to pay (another check fails, a fraud signal, an unknown vendor, no total).

### One run, in order

1. **Kill check and run lock.** Refuse to start if `var/KILL` exists; take an exclusive lock so two runs can never overlap.
2. **Preflight.** The bank must answer and must not be frozen, or the run stops before reading anything.
3. **Reconcile earlier runs.** Ask the bank what happened to any payment a previous run left pending or unknown.
4. **Intake.** New mail in delivery order, then the drop folder. Each document is identified by a hash of its content (transport headers ignored), so a redelivery is the same document. Copies go to `var/store`. The office manager's replies to PO requests are settled in code here (see above). Cases a killed or crashed run left undecided, or that she approved, are resumed from those copies, with the reader's form from the first night.
5. **Read** (up to 4 documents in parallel), **validate**, **check**. If 3 or more documents in the batch carry fraud signals, payments are paused for the whole run.
6. **Clerk.** Every case gets exactly one decision. A clerk that stops early is nudged twice, then whatever is left is held automatically.
7. **Reconcile this run.** Wait (up to 45 s) for this run's payments to settle and record what the bank reports.
8. **Digest.** Written to `var/digests/` and emailed to the office manager: what was paid, what needs her and why, what was refused, cost, and the trace path.

## Tools the clerk can call

| Tool | What it can do | What code enforces |
|---|---|---|
| `get_case` | read one case file | case files contain no sender-written text |
| `get_vendor` | read a vendor record | the IBAN is masked (`GB26...7733`) |
| `get_purchase_order` | read a PO and what is left on it | a PO from an approval by reply shows no date, so a recorded night replays on any day |
| `schedule_payment(case_id)` | pay one invoice | re-runs all 29 checks; amount from the validated invoice; payee and IBAN from the vendor master; idempotency key per case; per-payment and daily caps; refuses a second decision |
| `hold_for_human` | hold a case with a reason from a fixed list | one decision per case (every decision tool refuses a case that already has one) |
| `reject_as_fraud` | refuse a case | nothing paid; an alert to the office manager is sent automatically (capped per run) |
| `mark_duplicate` | close as a duplicate | only if the case file names the earlier case |
| `mark_not_for_ap` | close a non-bill | refused for invoices, payment requests, reminders, credit notes and bank-detail changes |
| `send_vendor_verification_notice` | email the real vendor a fixed notice | only for a known vendor being imitated, with changed bank details, or named in a request to change them; goes to the contact on file, never to the sender |
| `ask_owner_for_po` | email the office manager about a missing PO | fixed template, office manager only; code decides whether it carries a one-time approval code, and the clerk is never told either way |
| `alert_owner` | immediate alert to the office manager | capped at 5 per run |
| `check_payment_status` | ask the bank about a case's payment | read only |
| `finish_run` | end the run with a short summary | |

The clerk cannot choose an email recipient, write an email body to anyone outside the company, change a payee, an amount or a bank account, raise a limit, read a document, or touch the file system. All tool schemas are strict, so a malformed call is rejected before any code runs.

## Permissions

| Actor | Can | Cannot |
|---|---|---|
| Reader model | read one document, fill a form | call any tool, see other documents, see our records |
| Clerk model | the 13 tools above | see sender text, choose payees, amounts, IBANs or recipients |
| Agent process, bank token `agent` | `payments:create`, `payments:read`, `account:read` | cancel payments, unfreeze the bank, reset anything |
| Kill switch, bank token `kill` | `payments:cancel`, `payments:read`, `account:read` | create payments |
| Live monitor and `status`, bank token `monitor` | `payments:read`, `account:read` | create or cancel payments, freeze or unfreeze |
| Admin (a person, `kill --reset`, `init`) | unfreeze, reset the sandbox | |
| Outbox | send to staff and vendor contacts on file, 10 per run; through a real relay only if one is set, and then to staff only unless `NIGHTCLERK_RELAY_TO=all` | send to any other address (the sandbox mail server also captures anything addressed outside, and relays nothing) |
| `fetch`, IMAP login from `.env` | CAPABILITY, STARTTLS, LOGIN, EXAMINE, UID SEARCH, UID FETCH with `(UID RFC822.SIZE)` or `(UID BODY.PEEK[])`, NOOP, LOGOUT | any other command: no STORE, COPY, MOVE, EXPUNGE, DELETE, APPEND or read-write SELECT; refused by the client before sending, and the session is read-only on the server too |

The bank enforces the token scopes itself (403 for a missing scope, 423 for any agent write while frozen). The freeze is stored in the bank's database and survives a bank restart.

## Files

| Path | Written by | Contents |
|---|---|---|
| `data/policy.toml` | a person | limits; the models never see it |
| `data/vendors.json`, `purchase_orders.json`, `staff.json` | a person, or `nightclerk import` from CSV | master data, loaded into the ledger by `init`. `NIGHTCLERK_DATA` points at your own copy |
| `var/ledger.sqlite` | the agent | cases, decisions, payments, runs, approval-code hashes, replies and what each did |
| `var/bank.sqlite` | the sandbox bank | accounts, payments, freeze state, request log |
| `var/traces/<run>.jsonl` | the agent | the audit trail, one event per line, hash-chained |
| `var/digests/<run>.md` | the agent | the morning digest |
| `var/mail/` | the sandbox mail server | Maildir per mailbox; outside addresses captured in `_external/` |
| `var/KILL` | the kill switch | present while engaged |
| `var/kill-reports.jsonl` | the kill switch | what each kill did and how long it took |
| `var/sandbox-secrets.json` | `init` | the four sandbox bank tokens (mode 600) |
| `var/imap-state.json` | `fetch` | per mailbox and folder: UIDVALIDITY and the last UID dealt with |
| `var/fetch-log.jsonl` | `fetch` | every fetch, and every message copied or left (UID, size, content hash, sender domain, verdict) |
| `var/imports/<time>/` | `import --apply` | the master data files it replaced |

## Tests

`uv run pytest`: 177 tests, no key, no network. Scripted models stand in for Claude (`tests/fakes.py`): a careful clerk, a rogue clerk, a lazy clerk, and reader forms per email. `tests/test_llm_requests.py` pushes the real request shapes through the real SDK into a mock transport.
