# BTC Ledger Bot (`make.fun` Bounty Entry)

Built for **BTC Ledger: Trade 3 Assets, Keep the Most BTC** (`https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4`).

## Files
- `bot.py` — Standalone, zero-dependency Python 3 trading bot (lockstep JSONL `stdin` -> `stdout`).
- `run.sh` — Executable shell entrypoint (`python3 bot.py`).
- `STRATEGY.md` — Strategy rationale and risk controls (required at repo root).
- `verify_bot.py` — Local exact-rules `btc-ledger/v1` simulator and dual-run determinism checker.

## Local Verification
Run the included exact-rules simulator and determinism check:
```bash
python3 verify_bot.py
```

Run with the official `make.fun` kit after downloading it from the bounty page:
```bash
node cli/makefun.mjs grade-local --kit . --bot <path-to-this-repo> --driver docker
```

## Submitting on `make.fun`
1. Push this directory to a **public GitHub repository** (note the commit SHA).
2. Export/include the AI session transcript as required by `make.fun`.
3. Sign in on `make.fun` with the Solana wallet that will receive USDC rewards and submit the repo commit + transcript.
