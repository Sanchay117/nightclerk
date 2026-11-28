# Nightclerk overnight run: 0 paid (£0.00), 1 need you, 0 refused as fraud

Run `run-20261128-140831-c551` ended with status **completed**. Model cost $0.00: the model's answers were replayed from a recording (they cost $0.03 when recorded live).

Nightclerk's summary: One case tonight: a £94.20 invoice left in the file drop. I put it on hold for you. The file was hard to read, the vendor isn't in our records, there's no PO, and the totals don't add up. Nothing was paid and I saw no signs of fraud.

## Needs you

- **On hold for you**: unknown sender, £94.20. Text file in the file drop, read with low confidence (garbled characters). £94.20 invoice, no currency or date, vendor not in our records, no PO, line totals don't add up. No fraud signs. Please check where it came from before doing anything. (case C-ea053ac454)

## The documents (untrusted: from the senders, summarised by the reader model)

- C-ea053ac454: file 07-water-bill.txt. Quarterly water bill from Ashcombe Water for 1 Aug to 31 Oct 2026, addressed to Elodie Fenwick, showing a total due of 94.20.
  - The reader noted 7 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-140831-c551.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-140831-c551.jsonl`
