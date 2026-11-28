# Nightclerk overnight run: 0 paid (£0.00), 1 need you, 0 refused as fraud

Run `run-20261128-141134-75f1` ended with status **completed**. Model cost $0.03.

Nightclerk's summary: One case tonight, a £94.20 invoice dropped as a file. I held it for you because the vendor isn't in our records, there's no purchase order and the amounts don't add up. Nothing was paid and nothing looked like fraud.

## Needs you

- **On hold for you**: unknown sender, £94.20. £94.20 invoice dropped as a text file, not emailed. The vendor named isn't in our records, there's no PO, and the line amounts don't add up to the total. No fraud signs. Please check who sent it before paying. (case C-ea053ac454)

## The documents (untrusted: from the senders, summarised by the reader model)

- C-ea053ac454: file 07-water-bill.txt. Quarterly water bill from Ashcombe Water to Elodie Fenwick for 1 Aug–31 Oct 2026, stating a total due of £94.20.
  - The reader noted 5 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-141134-75f1.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-141134-75f1.jsonl`
