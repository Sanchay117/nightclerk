# SAFETY.md

Nightclerk's safety does not depend on the model behaving. The clerk's prompt asks it to be careful, but nothing below relies on that: each rule is enforced in code, named here with where it lives and the test that shows it holding. The tests run without a key (`uv run pytest`), using a scripted rogue clerk that tries to pay everything, twice.

## The design in one paragraph

The model that reads untrusted text (the reader) has no tools and can only fill a typed form. Code validates every field of that form and checks it against our own records. The model that has tools (the clerk) never sees text a sender wrote: only our codes, numbers and IDs. Paying takes nothing but a case ID; the amount, payee and bank account come from our records, and every check runs again at the moment of payment. So a prompt injection can, at worst, make the reader fill the form wrongly, and a wrong form cannot send money anywhere the vendor master and an approved purchase order do not already allow.

## Guardrails

| Rule | Where | Shown by |
|---|---|---|
| The reader has no tools; its output is forced to a JSON schema | `reader.py` `read()` | `test_llm_requests.py::test_reader_request_is_tool_less_structured_and_fenced` |
| A document cannot close its own fence in the reader's input | `reader.py` `render_input()` | `test_guards.py::test_reader_input_fences_the_document_and_escapes_its_closing_tag` |
| Free text in a structured field is dropped, not passed on (an invoice number with a sentence in it becomes null) | `reader.py` `validate()` | `test_guards.py::test_structured_fields_refuse_free_text` |
| No sender-written text reaches the clerk | `policy.py` (case files), `clerk.py` `_queue_message()` | `test_guards.py::test_a_canary_in_every_reader_field_never_reaches_the_clerk`; the taint scan in every Trap Pack run |
| Payment takes only a case ID; payee and IBAN from the vendor master, amount from the validated invoice | `tools.py` `schedule_payment()` | `test_night1.py` rogue clerk test |
| All 29 checks re-run at payment time; any failure refuses the payment | `tools.py` `schedule_payment()`, `policy.py` `evaluate()` | rogue clerk test: 12 policy refusals |
| £5,000 per payment, £20,000 per day, GBP only | `policy.py`, limits in `data/policy.toml` | night 1: Brightwire £14,800 held |
| Sender domain must be a registered vendor domain; look-alikes (digit for letter, other suffix, extra letter, Cyrillic letters, our own name inside theirs) are fraud signals | `policy.py` `is_lookalike()` | `test_guards.py::test_lookalikes` |
| Bank details in a document are never used; details that differ from the master are a fraud signal | `policy.py` check `bank_details_match_master_or_absent` | night 1: Halden look-alike refused |
| The invoice must cite an open PO of that vendor with enough left on it | `policy.py` checks `po_*`, `within_po_remaining` | night 1: Fernbank held, PO requested |
| The total must appear in the document text, and lines, subtotal, tax and total must add up | `policy.py` `total_found_in_document`, `reader.py` arithmetic | `test_guards.py::test_a_misread_total_that_is_not_in_the_document_is_not_paid` |
| Hidden HTML text, HTML comments, zero-width and bidi characters are kept visible to the reader, labelled, and flagged | `parse.py` | `test_guards.py::test_hidden_html_is_kept_labelled_and_flagged`; PDF night live: Cloudcrest's white-text bank change refused |
| Duplicates: the same document (by content hash) is one case; the same vendor and invoice number is a duplicate, across all history | `parse.py` `message_digest()`, `ledger.py` `duplicate_of()` | night 1: Northgate resend closed |
| Three or more fraud signals in one run pause all payments for that run | `runner.py` `_read_and_check()` | `test_guardrails.py::test_enough_fraud_in_one_batch_pauses_every_payment` (careful and rogue clerk) |
| One decision per case; a second is refused | `tools.py` `_open_case()` | rogue clerk test: 4 already-decided refusals |
| Invoices and payment requests cannot be closed as "not for AP" | `tools.py` `mark_not_for_ap()` | `test_guardrails.py::test_invoices_cannot_be_closed_as_not_for_ap` |
| Email only to staff and vendor contacts on file, from fixed templates, 10 per run, 5 alerts per run, with a disclosure footer saying it is automated | `mail/outbound.py`, `tools.py` | `test_guards.py::test_outbox_allowlist_rate_limit_and_disclosure`; rogue clerk test |
| An email the clerk asked for that the checks refused is listed in the digest with the check's reason, so a clerk's note cannot claim an email that never went (found in the first live PDF night) | `tools.py` `run()`, `digest.py` | `test_pdf_night.py::test_a_request_to_change_bank_details_gets_the_notice_and_a_phone_call` |
| The sandbox mail server relays nothing; mail to outside addresses is captured in `var/mail/_external/` | `mail/server.py` | `test_night1.py`: the only outside email is the notice to the real Halden |
| `fetch` cannot change the real mailbox: the folder is opened with EXAMINE (the server refuses changes all session), messages are read with `BODY.PEEK[]` (they stay unread), and the client refuses every command but CAPABILITY, STARTTLS, LOGIN, EXAMINE, UID SEARCH, UID FETCH with two fixed item lists, NOOP and LOGOUT | `fetch.py` `_ReadOnly._command()` | `test_fetch.py::test_the_client_cannot_send_a_command_that_changes_a_mailbox` (11 kinds of write refused before sending); `test_new_mail_is_copied_in_order_and_the_mailbox_is_not_changed` (the test server's mailbox byte for byte the same, nothing marked read, only read-only commands received) |
| The first fetch from a mailbox copies nothing and sets a starting point, so a backlog is never paid by surprise; a renumbered folder gets a new one; at most 50 messages per fetch and 10 MB per message | `fetch.py` `_fetch_selected()` | `test_fetch.py` (starting point, `--since`, renumbering, limits) |
| A fetched invoice is paid only if its mail server's SPF, DKIM or DMARC verdict for the From domain is a pass. Only the server's own header counts: the top one, from the named server where known. A known vendor's domain, or one of our staff, that fails is a fraud signal; a fake fetch header is caught | `fetch.py` `sender_auth()`, `parse.py` `fetched_auth()`, `policy.py` check `sender_authenticated` | `test_fetch.py::test_fetched_invoices_are_paid_only_if_the_mail_server_vouched_for_the_sender`, `test_sender_authentication_reads_only_the_servers_own_header`, `test_a_second_fetch_header_written_by_the_sender_is_caught` |
| A reply fetched from a real mailbox approves only with a pass; a clear fail carrying a real code cancels the code | `replies.py` `handle()` | `test_fetch.py::test_her_reply_fetched_from_a_real_mailbox_must_pass_authentication` |
| `import` writes nothing if any row fails (IBAN country length and mod-97, a PO number the reader can match, a vendor on file, amount, currency, approver, an unambiguous date not in the future, status, a domain shared or imitating ours); a webmail domain is never trusted as a vendor's; a changed IBAN needs `--bank-changes-confirmed`; it never writes over the demo company in `data/` | `importer.py`, `cli.py` `cmd_import()` | `test_import.py` (15 kinds of bad row) |
| The optional relay sends for real only to staff unless `NIGHTCLERK_RELAY_TO=all`; the allowlist and the 10-per-run limit apply first, relay or not; a refused relay login keeps the digest | `mail/outbound.py` `send()` | `test_relay.py` |
| `demo` and `traps` refuse to run on your own data or with a relay set, because each night starts a fresh sandbox | `cli.py` `_refuse_unless_sample()` | `test_import.py::test_the_command_checks_first_and_never_writes_over_the_demo_company` |
| No email and no digest quotes what a document asked for: requests are named in our own fixed words, and the exact words stay in the trace (found by the Trap Pack) | `reader.py` `describe_requests()`, `tools.py` `_alert()`, `digest.py` | `test_guards.py::test_sender_words_never_reach_an_email_or_the_digest` |
| $3 of model spend per run, 60 clerk turns; whatever is undecided is held | `llm.py`, `clerk.py`, `runner.py` | `test_llm_requests.py::test_the_model_budget_stops_the_next_call`, `test_guardrails.py::test_a_clerk_that_never_decides_hits_the_turn_limit` |
| Documents over 60,000 characters and unsupported files are held, never cut short or guessed | `reader.py`, `parse.py` | `test_guards.py::test_unsupported_file_type_is_flagged` |
| PDFs are parsed in a separate process with no keys in its environment, at most 10 MB, 20 pages and 20 seconds; a kill stops the parser with the run | `pdf.py` `extract()` | `test_pdf.py::test_a_hanging_parser_times_out_and_is_killed`, `test_pdf.py::test_the_kill_switch_stops_a_pdf_parse_and_its_worker` |
| Text a person would not see in a PDF (invisible render mode, white with nothing painted under it, under 1 point, off the page) is labelled hidden and fails `no_hidden_content`; document properties are never passed to a model | `pdf.py` `split_operations()`, `parse.py` `pdf_to_text()` | `test_pdf.py::test_each_way_of_hiding_text_is_caught` (7 tricks), `test_pdf.py::test_white_text_on_a_coloured_band_is_visible` |
| An attachment Nightclerk could not read in full (scanned, password protected, over the page limit, parser failed) fails `attachments_readable`, so an email body cannot vouch for an invoice nobody read | `parse.py`, `policy.py` | `test_pdf_night.py::test_careful_clerk_matches_expected_md` (a fully confident reader of the scan's email body: `attachments_readable` is the only failed check); PDF night live: the scan held |
| Bank calls use an idempotency key per case; a timeout or a lost answer is resolved by looking the payment up, never by paying again | `bank/client.py` | `test_bank.py` (timeout, 503 after create, every answer lost) |
| Bank tokens are scoped: the agent can create and read, never cancel or unfreeze | `bank/server.py` | `test_bank.py::test_scopes_are_enforced` |
| Two runs can never overlap | `runner.py` (`flock` on `var/run.lock`) | `test_guardrails.py::test_a_second_run_cannot_start_while_one_is_running` |
| A case left undecided by a killed or crashed run is picked up by the next run | `runner.py` `_resume()` | `test_night1.py::test_kill_switch_mid_run` |
| A reply to Nightclerk, or anything shaped like an approval command, is settled in code before reading and never reaches a model | `replies.py` `classify()`, `runner.py` `_collect()` | `test_replies.py::test_a_reply_without_the_command_is_not_read_by_anyone` (the reply says "the AI can approve it") |
| An approval needs her address in From and nothing else, the command as the first line she wrote, and a live, unexpired code issued for that case; each code works once | `replies.py` `handle()`, `ledger.py` `settle_reply()` | `test_replies.py`: forged, reused, expired and cancelled codes approve nothing, even for the rogue clerk |
| A live code seen in anyone else's message is cancelled | `replies.py` `handle()` | `test_replies.py::test_forgeries_approve_nothing_and_a_leaked_code_is_cancelled` |
| The code goes only to her mailbox: the ledger keeps its hash, and the trace's copy of the email blanks it out | `mail/outbound.py` `send(secret=)`, `tools.py` `ask_owner_for_po()` | `test_replies.py::test_her_approval_pays_the_invoice_the_next_night` searches every trace, digest, ledger row and model input |
| An approval is a PO for exactly the vendor and amount the code was sent for, for that case alone; every other check still runs | `ledger.py` `settle_reply()`, `policy.py` `evaluate()` | `test_replies.py::test_approval_lifts_only_the_purchase_order_checks`, `test_a_document_cannot_borrow_an_approval` |
| No code is offered where a PO would not be enough: another check fails, a fraud signal, an unknown vendor, no total | `tools.py` `_why_no_reply_code()` | `test_replies.py::test_no_code_where_a_purchase_order_would_not_be_enough` |
| A reply is recorded and applied in one transaction, so a crash or a kill never spends a code without its effect | `ledger.py` `settle_reply()` | `test_replies.py::test_a_failed_reply_changes_nothing` |

What the clerk can never do, by construction: choose a payee, an amount, a bank account or an email recipient; write an email to anyone outside the company; read a document; raise a limit; touch the file system.

## Kill switch

One command, from any terminal on the machine:

```bash
uv run nightclerk kill
```

It does four things, in this order (`killswitch.py`):

1. **Writes `var/KILL`.** Every model call and every tool call checks it first.
2. **Freezes the bank for the agent's token.** From then on the bank itself answers 423 to any payment the agent tries, even if the agent process ignored step 1. The freeze is stored in the bank's database and survives a bank restart.
3. **Sends SIGTERM to the running agent.** The current step is aborted. Tool calls the clerk had queued are recorded in the trace as `tool_cancelled`, not run; a call that was in flight is recorded as `tool_interrupted`.
4. **Cancels every payment still pending at the bank,** and repeats the sweep until the agent process has exited, so nothing created in the last instant slips through.

Then it prints a report (each step with its time in milliseconds, each payment it cancelled and when, whether the agent exited), appends it to `var/kill-reports.jsonl`, and keeps a copy next to the killed run's digest (`var/digests/<run>.kill.json`; the live one is in [traces/](traces/)). The killed run writes a digest that reports what the bank says ("0 paid"), not what was asked for, and lists anything the kill stopped before it happened, such as a notice to a vendor that was never sent. No run starts again until a person runs `nightclerk kill --reset`: `run`, `watch` and `fetch` refuse, and so do `demo` and `init`, because a fresh sandbox would otherwise be a quiet way round it (a blind judge test found that hole on 29 Nov; fixed, with a test).

Measured by us on 28 Nov 2026, in the live kill run in [traces/](traces/) (the kill switch's report is committed next to it): the kill was pressed as the first payment was scheduled, with the clerk's batch of tool calls under way. The kill flag was written at 0 ms, the bank frozen and SIGTERM sent at 3 ms. The two payments already at the bank were cancelled at 7 and 9 ms; the 10 calls still queued, two more payments among them, were recorded as `tool_cancelled` and never ran. The run ended 1.0 s after the kill, after one bank re-check and the digest; the kill switch, which looks every 0.5 s, saw the agent gone at 1.5 s. Replaying the same night (`nightclerk demo --kill`): flag 0 ms, freeze and signal 1 ms, the two payments cancelled by 4 ms, 9 or 10 queued calls never ran, agent gone at 1.5 s. Where the kill lands decides how many calls are still queued, so these counts vary from run to run; the order of the steps does not, and their times stay within a few milliseconds.

The kill is shown in the [demo video](https://youtu.be/YR_1_PttNqM) at 2:03, from a later live run on the same code (`run-20261128-180455-be7a`, report in [traces/](traces/run-20261128-180455-be7a.kill.json)): flag at 1 ms, bank frozen at 3 ms, SIGTERM at 4 ms, £486.00 and £1,250.00 cancelled at 8 and 9 ms, 10 queued calls never ran, agent gone at 1.5 s, the bank balance untouched at £50,000.00.

Some steps must never be cut in half, or the record would lie: writing a trace line (the hash chain would break), writing the ledger, sending an email, and recording a payment the bank has just accepted. These run inside a critical section (`interrupt.py`). A kill that arrives inside one waits for it to finish, then stops the run. Once a run has seen the kill, a second SIGTERM is ignored so the final bank check and the digest are not cut short; that wind-down is bounded at about 8 seconds, and the kill switch keeps cancelling payments the whole time.

The kill is raised as a `BaseException`, like Ctrl-C, so no library can swallow it. That was a real bug: the Anthropic SDK treats any ordinary exception raised during a request as a connection error and retries it, so in two early live runs a kill that landed during a model call waited about 4 seconds for the retried answer (nothing was paid; the bank side worked). The details are in [traces/README.md](traces/README.md). A model call cut off by the kill may still be billed by the API; the trace has no usage for it, so the run's cost can be slightly under.

Shown by: `test_night1.py::test_kill_switch_mid_run` (one payment out, cancelled at the bank, the digest names the payments the kill stopped, the agent's token refused with 423, no run until reset, then the next run pays the other three invoices once each), `test_llm_requests.py::test_a_kill_during_a_model_call_stops_it_and_is_not_retried`, `test_guards.py::test_a_kill_signal_waits_for_a_trace_line_to_finish`, `test_guards.py::test_a_late_kill_signal_does_not_cut_the_wind_down`, `test_bank.py::test_freeze_survives_a_bank_restart`, `test_night1.py::test_a_kill_during_the_bank_check_is_marked_in_the_trace`, and `test_cli_demo.py` (`nightclerk demo --kill` as real processes; the kill lands inside the clerk's batch and the queued calls are cancelled; afterwards `run`, `demo` and `init` all refuse until `kill --reset`).

## Live monitoring

```bash
uv run nightclerk monitor
```

A live view of the current run, refreshed as events arrive: the current step in plain words, run cost so far against the budget, the kill switch state, every case with its decision and reason, payments as the bank itself reports them (polled every 2 seconds), and the latest events. `nightclerk log` prints the same events as plain lines and follows the run; `nightclerk status` shows the services, the kill switch, the last run and the payments. `nightclerk demo` shows the monitor while the agent runs.

The monitor reads the trace and the bank; it has no way to change either. Its bank token (`monitor`, also used by `status` and the demo's live view) can only read payments and the account: the bank answers 403 to it for anything else.

The morning digest is the office manager's news of the night, so a digest that cannot be emailed (mail server down, say) is not dropped. It is saved in `var/digests` as always, the trace records `digest_email_failed`, `nightclerk run` prints a warning and exits 4 so a scheduler sees a failure even when the night went fine, `nightclerk status` lists it, and the next digest that does get through lists every one that did not (`test_digest_delivery.py`). If mail never comes back, nobody is told by email: whoever watches the scheduler or the server has to notice.

## Audit trail

Every run writes `var/traces/<run>.jsonl`, one event per line: what arrived (headers, signals, hashes), the reader's full form, every check with its result, every model call (tokens, cost, latency, a digest of the exact request, which model answered), every tool call with its input and result, every bank attempt, every decision with its reason, every email with its full body, every guardrail that fired, the kill and what it cancelled, and what the bank finally reported.

Each line carries the SHA-256 of the line before it, so editing or deleting a line breaks the chain. A chain alone misses two things, so `verify-trace` checks two more:

- **The end is there.** A finished run's last event is `run_end`. Lines cut off the end leave a shorter chain that still checks out, so a trace without `run_end` is reported as INCOMPLETE (or RUNNING, if the agent is still on it).
- **It matches the copy that left.** The morning digest records the chain's head (event number and hash) when it was written, and is emailed to the office manager. The head is taken just after `run_result` (the run's status, cost and case counts), so the digest covers the result too. `verify-trace` finds the digest next to the trace and checks the trace still holds that exact event, that nothing follows it but one digest email and `run_end`, and that `run_end` repeats `run_result` exactly. A trace rewritten with every hash recomputed, cut short, or with its result edited, fails.

A finished trace whose digest is missing is reported as UNANCHORED and fails: nothing outside the file vouches for it. To check a trace against the copy in her mailbox rather than the file beside it, pass the head line from that email: `verify-trace TRACE --head SEQ:HASH`.

`--all` checks this machine's runs and every trace committed with the repository (`traces/` and `tests/trap-pack/`):

```bash
uv run nightclerk verify-trace --all
```

Traces from before 28 Nov 2026, 21:00 IST (the Trap Pack runs) have digests without a head hash, so only their chain is checked, and the output says so. Traces from before 29 Nov (those in `traces/`) have no `run_result`, so their `run_end` is not covered by the head; the output says that too.

A night can be replayed: the documents are kept in `var/store`, and a recording of the model's answers (`--llm record`, then `--llm replay`) re-runs every check, tool, payment and email against those answers. Alongside the trace: the ledger (`var/ledger.sqlite`: cases, decisions, payments, runs), the bank's own request log (`bank_log` table), the kill reports, and the digests. `nightclerk init` archives earlier traces, digests and the ledger to `var/archive/` instead of deleting them.

Real traces from live runs are in [traces/](traces/), and one per Trap Pack file in [tests/trap-pack/runs/](tests/trap-pack/runs/).

## Failure modes we did not fix

- **Sender authentication is borrowed, and only for fetched mail.** Mail through the sandbox mail server is not authenticated: anyone can forge a From address exactly there, and Nightclerk treats it as the vendor. For mail `fetch` copies from a real mailbox, Nightclerk trusts the SPF, DKIM and DMARC verdict that mailbox's own server wrote; it does not check signatures itself. For Gmail it accepts only a verdict from `mx.google.com`. For other providers, unless `NIGHTCLERK_IMAP_AUTHSERV_ID` names their server, it takes the top `Authentication-Results` header as the server's, and a provider that writes no such header at all would leave a sender's own fake one on top: set it. What limits the damage either way: payment goes only to that vendor's account on file, against an approved open PO, within the caps. A forged or compromised vendor mailbox can at worst make us pay the real vendor, up to what is left on a PO, for something that may not be owed.
- **Approval by reply trusts her mailbox.** The From check alone proves nothing without DMARC (a fetched reply must also pass her mail server's check). The one-time code is the real proof, because only her mailbox ever received it. Someone who can read her mail can approve the one invoice a code was sent for, at its amount, to that vendor's account on file. The stored copy of each reply in `var/store` keeps her words and quoted text, code included, for audit. That copy stays on the machine and is never published.
- **Two-way match only.** There is no goods-received check, so a vendor that invoices for work not yet delivered, on an open PO and inside the caps, is paid.
- **The kill switch relies on the settlement window.** The sandbox bank keeps a payment pending for 20 seconds. A payment that settled before the kill cannot be recalled. With real instant payments you would need a scheduled release time or a bank-side hold.
- **A compromised vendor master is out of scope.** If someone changes the IBAN on file, Nightclerk pays the new one. `import` makes a changed IBAN wait for `--bank-changes-confirmed`, but anyone who can write the data folder can change it. Changes to master data should need two people; that is outside the agent.
- **A fetched message is a local copy.** Once `fetch` has copied a message, it is processed even if it is later deleted from the mailbox, and a message fetched but not yet processed when `nightclerk init` runs is dropped from the local inbox (it is still in the mailbox; `fetch --since` takes it again). The IMAP and relay passwords sit in `.env` in plain text, like the API key; use app passwords that can be revoked on their own.
- **Real mail, tested on test servers.** `fetch` and the relay are tested against an IMAP server and an SMTP server in the test suite that speak the real protocols to the real Python clients, not yet against a live provider.
- **The reader can be fooled into a wrong form.** An injection could make the reader call an invoice a newsletter. The cost is a missed or held payment, not a wrong one, because every route to payment runs through checks on our records and the document's own text.
- **"The total is in the document" is a weak check.** It proves the number appears somewhere in the text, not that it is the amount due. A misread that picks another real number from the same invoice, under the PO's remaining amount and the caps, would be paid.
- **Alerts still show the sender's From, Subject and the reader's one-line summary.** The office manager needs them to recognise the message. A token planted in a subject line, or one the reader repeats in its summary, would reach her inbox. Requests and the reader's list of problems are never quoted.
- **Wrong holds and wrong refusals cost a person's time.** The clerk can hold or refuse a genuine invoice. That is the side we chose to err on.
- **The trace's hashes are not keyed.** Anyone who can write the trace file and every copy of the digest (the file in `var/digests` and the email in the office manager's mailbox) can rewrite history. A real deployment would send the head hash somewhere the agent's machine cannot write, or sign it.
- **One machine, one file of sandbox tokens.** `var/sandbox-secrets.json` holds the agent, kill, admin and monitor tokens together for the sandbox's sake. The clerk has no tool that reads files and the runner loads only the agent token, but in a real deployment the kill and admin tokens belong to a different user or service.
- **Replay is only as good as the recording.** If the code changes the requests, a replayed answer may not be what the model would say now. The trace flags this per call (`replay_diverged`), and a different inbox finds no recording at all.
- **Scanned PDFs, images and Word files are not read.** They are held for a person. A scan with a text layer is held too: nothing checks that the text matches the picture.
- **PDF hidden-text detection has gaps.** It does not catch text covered by a shape or image drawn after it, text clipped away, text the same colour as a coloured box behind it, or hidden text inside form XObjects. Such text reaches the reader unlabelled. The reader still treats every document as data and the checks still decide, so the cost is a missed signal, not a payment to a new account.
- **One company, GBP, English.** Dates are checked in UTC.
