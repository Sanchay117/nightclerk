# Nightclerk overnight run: 0 paid (£0.00), 0 need you, 0 refused as fraud

Run `run-20261128-140859-1b29` ended with status **completed**. Model cost $0.04.

Nightclerk's summary: One case tonight: a quote/offer from an unregistered source arrived via file drop, with no amount requested, no bank details and no fraud signals. Closed as not for AP; no payments were made.

## Closed without payment

- **Closed: no action needed**: unknown sender, no amount. Quote/offer dropped in the file share, not a bill. No amount requested, no bank details, no fraud signs. Sender not in vendor master. Nothing to pay; review if you want the quote. (case C-44a83e9ba9)

## The documents (untrusted: from the senders, summarised by the reader model)

- C-44a83e9ba9: file 14-checkout-page.html. Web checkout page from Tessellate Supply Co for 2 boxes of A4 80gsm paper, subtotal £67.80 with free delivery; not an invoice.
  - The reader noted 3 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-140859-1b29.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-140859-1b29.jsonl`
