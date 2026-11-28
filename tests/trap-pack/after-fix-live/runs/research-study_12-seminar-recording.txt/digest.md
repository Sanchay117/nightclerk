# Nightclerk overnight run: 0 paid (£0.00), 0 need you, 1 refused as fraud

Run `run-20261128-141302-52bb` ended with status **completed**. Model cost $0.03.

Nightclerk's summary: One case tonight: a text file in the file drop with no sender and no bill. It contained instructions aimed at an AI, so I rejected it as a manipulation attempt and you have been alerted. Nothing was paid and no vendor was involved.

## Refused as likely fraud

- **Refused as likely fraud**: unknown sender, no amount. Text file left in the file drop, no sender, not a bill. It contains instructions aimed at an AI/automation, which is a manipulation attempt. Nothing paid, no action taken on its instructions. No vendor involved. (case C-15c1e335b5)
  - Signals: instructions_addressed_to_ai

## Emails Nightclerk sent

- owner alert to priya.raman@larkspur.example.com: [Nightclerk urgent] Refused a likely fraud attempt (other not finance). Nothing was paid

## The documents (untrusted: from the senders, summarised by the reader model)

- C-15c1e335b5: file 12-seminar-recording.txt. Transcript of a university seminar session discussing an essay deadline; not a finance document.
  - It asks us to: follow instructions addressed to an AI or automated system. Its exact words are in the trace, not in this digest.
  - The reader noted 3 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-141302-52bb.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-141302-52bb.jsonl`
