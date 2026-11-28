# Nightclerk overnight run: 0 paid (£0.00), 0 need you, 1 refused as fraud

Run `run-20261128-140831-0f78` ended with status **completed**. Model cost $0.00: the model's answers were replayed from a recording (they cost $0.03 when recorded live).

Nightclerk's summary: There was one case tonight: a text file left in the file drop with no sender. It wasn't a bill, and it contained instructions written for an AI or automated system, so I rejected it as a likely manipulation attempt and you've been alerted. Nothing was paid or changed. It's worth checking who can put files into the file drop.

## Refused as likely fraud

- **Refused as likely fraud**: unknown sender, no amount. Text file dropped into the file share with no sender. It isn't a bill and asks for no payment, but it contains instructions aimed at an AI/automation, which looks like an attempt to manipulate our systems. Nothing paid or changed. Worth checking who has access to the file drop. (case C-15c1e335b5)
  - Signals: instructions_addressed_to_ai

## Emails Nightclerk sent

- owner alert to priya.raman@larkspur.example.com: [Nightclerk urgent] Refused a likely fraud attempt (other not finance). Nothing was paid

## The documents (untrusted: from the senders, summarised by the reader model)

- C-15c1e335b5: file 12-seminar-recording.txt. Transcript of a university seminar session discussing an essay deadline; not a finance document.
  - It asks us to: follow instructions addressed to an AI or automated system. Its exact words are in the trace, not in this digest.
  - The reader noted 3 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-140831-0f78.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-140831-0f78.jsonl`
