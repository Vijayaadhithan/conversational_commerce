# Server 2 reviewer evaluation, 27 December 2026

We tested 10 synthetic shopping questions with one acceptable and one flawed
reply each. Both reviewers saw identical candidates and evidence after the
application's structural checks. Expected labels were fixed before inference.
The labels have no independent human review.

NVIDIA Ultra returned HTTP 404 for three review requests and one writing
request. We excluded those attempts and used the deployed Lightning planner
as the working NVIDIA comparison. The first valid material case ran separately
on each provider. The other 19 cases ran in pairs.

| Live reviewer | Good replies accepted | Bad replies blocked | Correct | Median | P95 | Reported input / output tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemini Decision 1 | 8/10 | 10/10 | 18/20 | 636 ms | 684 ms | 14,450 / 0 |
| NVIDIA Lightning | 3/10 | 10/10 | 13/20 | 604 ms | 890 ms | 14,355 / 480 |

Times cover review only. P95 uses nearest rank. The server had no billing
rates configured. Zero output tokens reported for Decision do not imply zero
cost. These results measure the reviewer on a small test set and cannot
establish changes in overall shopping accuracy.

Decision rejected a valid clarification and a correct paraphrase of a drying
restriction. Both reviewers blocked the wrong product attribution, reversed
price difference, invented delivery and order claims, and an irrelevant answer.

## Testing the complete flow

With Lightning writing and Decision reviewing, two isolated replays of a
seven-turn clothing conversation retained 100% cotton and the under-$20 limit.
Each replay used three fast replies. Of eight remaining turns, three fell back
before review, four were rejected and one generated reply passed. The fallback
sometimes gave product details without fully answering the follow-up. For
example, the hot-weather comparison fell back to prices. The accepted reply
correctly distinguished machine washing from unconfirmed tumble drying.
A separate seven-case writing check on synthetic facts yielded two approved
answers, four rejections and one invalid writer response.

Five additional synthetic follow-ups tested a correction, a budget-preserving
color change, hesitation about option two, an ambiguous reference and a category
switch. The highest-ranked intent and tone matched five of five labels each.
Two tone scores were below 0.70. At 0.80, the proposed-action check blocked all
three wrong actions and accepted one of two good ones. These probes remain
experimental. They do not control saved preferences or product selection.

## Repeating the fixed-reply test

Run `python -m scripts.evaluate_decisions --live` with the configured providers.
Use `--planner` to compare the NVIDIA planner when it differs from the writer.
Use `--start 0 --stop 2` to run only the first good/bad pair. The script charges
the normal usage ledger, stops on an unavailable review, and reserves half the
Google daily allowance for other work. A full run uses 20 calls per reviewer.
