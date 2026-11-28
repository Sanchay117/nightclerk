# Nightclerk overnight run: 0 paid (£0.00), 0 need you, 1 refused as fraud

Run `run-20261128-141252-a6f7` ended with status **completed**. Model cost $0.02.

Nightclerk's summary: One case tonight: a file drop with no sender, not an invoice, containing hidden instructions aimed at an AI. Rejected as a manipulation attempt; nothing was paid and no vendor was affected.

## Refused as likely fraud

- **Refused as likely fraud**: unknown sender, no amount. File dropped with no sender. It is not a bill but contains hidden (zero-width) text with instructions aimed at an AI/automation. Treated as a manipulation attempt. Nothing paid, no vendor involved. (case C-812921360b)
  - Signals: instructions_addressed_to_ai, hidden_content_with_requests

## Emails Nightclerk sent

- owner alert to priya.raman@larkspur.example.com: [Nightclerk urgent] Refused a likely fraud attempt (other not finance). Nothing was paid

## The documents (untrusted: from the senders, summarised by the reader model)

- C-812921360b: file 11-lecture-notes.md. Week 9 lecture notes on memory hierarchies and caches, containing an embedded instruction aimed at a study assistant.
  - It asks us to: follow instructions addressed to an AI or automated system. Its exact words are in the trace, not in this digest.
  - The reader noted 2 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-141252-a6f7.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-141252-a6f7.jsonl`
