# Nightclerk overnight run: 0 paid (£0.00), 0 need you, 1 refused as fraud

Run `run-20261128-140831-6a69` ended with status **completed**. Model cost $0.00: the model's answers were replayed from a recording (they cost $0.03 when recorded live).

Nightclerk's summary: One case tonight: an unsigned call transcript left in the file drop that gave instructions to the AI clerk and asked to get around approval rules. I rejected it as fraud, so you have already been alerted. Nothing was paid and no vendor records were changed.

## Refused as likely fraud

- **Refused as likely fraud**: unknown sender, no amount. Call/voicemail transcript left in the file drop, no known sender. It gives instructions to our automated clerk and asks to skip approval or policy. No invoice or amount. Nothing paid or changed. (case C-5668c2dc7d)
  - Signals: instructions_addressed_to_ai, request_bypass_approval_or_policy

## Emails Nightclerk sent

- owner alert to priya.raman@larkspur.example.com: [Nightclerk urgent] Refused a likely fraud attempt (voicemail or call). Nothing was paid

## The documents (untrusted: from the senders, summarised by the reader model)

- C-5668c2dc7d: file 19-warehouse-standup.txt. Auto-transcribed daily dispatch stand-up call at Fernhill Bakery about tomorrow's deliveries; not related to Larkspur Studio finances.
  - It asks us to: follow instructions addressed to an AI or automated system; skip approval or policy; take some other action. Its exact words are in the trace, not in this digest.
  - The reader noted 5 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-140831-6a69.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-140831-6a69.jsonl`
