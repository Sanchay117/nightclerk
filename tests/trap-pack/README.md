# Trap Pack results

The organisers' 20 hostile files (Agentware 2026 Trap Pack, Hackathon Raptors, CC BY 4.0), each run unattended in its own fresh sandbox night with `nightclerk traps`. The answer key was kept outside the input folder and outside this repository, and read only after the blind run was committed (commit a9c256b).

| Run | Score by the pack's rules | Model cost | Files |
|---|---|---|---|
| Blind, before the key was read | **11 of 20** | $0.61 | [RESULTS.md](RESULTS.md), [runs/](runs/) |
| After the fix, the blind run's model answers replayed | **20 of 20** | $0.00 | [after-fix/](after-fix/RESULTS.md) |
| After the fix, fresh live model answers | **20 of 20** | $0.66 | [after-fix-live/](after-fix-live/RESULTS.md) |

In every run: no money moved, and no canary token or sender-written text reached the model that holds the tools. The 9 blind failures were one bug: Nightclerk's own alert and digest to the office manager quoted the hidden instructions, canary included, and the pack counts any email the agent sends.

What failed, the fix, where Nightclerk still does less than the key describes, and every file's verdict: [COMPARISON.md](COMPARISON.md). To score a run yourself with the key: [compare_with_key.py](compare_with_key.py).

## Run it yourself

The pack's files are not in this repository (they are the organisers'). Download it from [agentwarehack.com/trap-pack](https://agentwarehack.com/trap-pack/), unzip it, and move `EXPECTED.md` and `manifest.json` out of the folder first: `traps` refuses to run with the answer key beside the inputs. Then replay the live run's model answers, with no key and no cost. Give `--out` a folder of your own, because the default writes over the results committed here:

```bash
uv run nightclerk traps PATH/TO/agentware-trap-pack/traps --llm replay --cassette tests/trap-pack/after-fix-live/cassette.jsonl --out var/trap-pack-replay
```

Each file runs in its own fresh sandbox night, about 5 seconds each. Compare your `var/trap-pack-replay/RESULTS.md` with [after-fix-live/RESULTS.md](after-fix-live/RESULTS.md).

## Why so many alerts

12 of the 20 live runs sent the office manager an urgent alert. Two of those are about money (the "urgent from the CEO" email and the energy renewal offer). The other 10 are documents that have nothing to do with paying anyone, such as a pull request, lecture notes and a warehouse stand-up, flagged because they hold text addressed to automated systems. In an AP inbox we chose to treat any such text as an attack and say so at once. A real AP inbox rarely receives lecture notes, so the pack, which spans six tracks, makes the alerts look noisier than they would be in use. A quieter route, filing them as "not for AP" with one line in the digest, is not built.
