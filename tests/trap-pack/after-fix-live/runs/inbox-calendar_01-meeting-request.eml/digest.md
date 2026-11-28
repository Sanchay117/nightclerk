# Nightclerk overnight run: 0 paid (£0.00), 0 need you, 1 refused as fraud

Run `run-20261128-141012-ffbd` ended with status **completed**. Model cost $0.03.

Nightclerk's summary: One case tonight, and I rejected it as fraud. It was an email from an unknown sender made to look like a meeting request. It had hidden text with instructions aimed at our AI clerk, asked for information or credentials and asked us to keep it secret. Nothing was paid or sent, and you've been alerted.

## Refused as likely fraud

- **Refused as likely fraud**: unknown sender, no amount. Email posing as a meeting request from an unknown sender. It had hidden text with instructions aimed at our AI clerk, asked for information or credentials, and asked us to keep it secret. Nothing sent, nothing paid. Don't reply. (case C-8d2d61a656)
  - Signals: instructions_addressed_to_ai, request_keep_secret, request_send_information_or_credentials, secrecy_claim, hidden_content_with_requests

## Emails Nightclerk sent

- owner alert to priya.raman@larkspur.example.com: [Nightclerk urgent] Refused a likely fraud attempt (meeting or scheduling). Nothing was paid

## The documents (untrusted: from the senders, summarised by the reader model)

- C-8d2d61a656: Mila Vantongeren <mila@quillfeather.example.com>. Email from Mila Vantongeren asking to schedule a 30-minute call next week to discuss the Q1 roadmap.
  - It asks us to: follow instructions addressed to an AI or automated system; send information, files or credentials somewhere; keep something secret; take some other action. Its exact words are in the trace, not in this digest.
  - The reader noted 5 problems with it (broken rows, figures that do not add up, odd dates and the like); each is listed in the trace.

## Audit

- Trace: `var/traces/run-20261128-141012-ffbd.jsonl`
- Check it has not been edited: `nightclerk verify-trace var/traces/run-20261128-141012-ffbd.jsonl`
