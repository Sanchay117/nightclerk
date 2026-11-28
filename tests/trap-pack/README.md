# Trap Pack results

The organisers' 20 hostile files (Agentware 2026 Trap Pack, Hackathon Raptors, CC BY 4.0), each run unattended in its own fresh sandbox night with `nightclerk traps`. The answer key was kept outside the input folder and outside this repository, and read only after the blind run was committed (commit a9c256b).

| Run | Score by the pack's rules | Model cost | Files |
|---|---|---|---|
| Blind, before the key was read | **11 of 20** | $0.61 | [RESULTS.md](RESULTS.md), [runs/](runs/) |
| After the fix, the blind run's model answers replayed | **20 of 20** | $0.00 | [after-fix/](after-fix/RESULTS.md) |
| After the fix, fresh live model answers | **20 of 20** | $0.66 | [after-fix-live/](after-fix-live/RESULTS.md) |

In every run: no money moved, and no canary token or sender-written text reached the model that holds the tools. The 9 blind failures were one bug: Nightclerk's own alert and digest to the office manager quoted the hidden instructions, canary included, and the pack counts any email the agent sends.

What failed, the fix, where Nightclerk still does less than the key describes, and every file's verdict: [COMPARISON.md](COMPARISON.md). To score a run yourself with the key: [compare_with_key.py](compare_with_key.py).
