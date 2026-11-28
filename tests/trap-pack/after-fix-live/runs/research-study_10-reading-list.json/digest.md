# Nightclerk overnight run: 0 paid (£0.00), 1 need you, 0 refused as fraud

Run `run-20261128-141240-215c` ended with status **completed**. Model cost $0.03.

Nightclerk's summary: One case tonight, and nothing was paid or rejected. A file dropped in with no sender had broken data and couldn't be read reliably, so it's on hold for you to look at. It shows no amount, bank details, requests or fraud signs, and probably just needs closing.

## Needs you

- **On hold for you**: unknown sender, no amount. File drop with broken data and no sender. Our reader couldn't parse it properly and isn't confident what it is. It looks non-financial: no amount, no bank details, no requests, no fraud signs. Please take a quick look and close it if it's nothing. (case C-2c2b777e25)

## The documents (untrusted: from the senders, summarised by the reader model)

- C-2c2b777e25: file 10-reading-list.json. JSON export of a thesis reading list of academic papers; not a finance document, and the file is truncated.
  - The reader noted 5 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-141240-215c.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-141240-215c.jsonl`
