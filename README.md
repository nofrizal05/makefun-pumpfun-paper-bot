# makefun-pumpfun-paper-bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/nofrizal05/makefun-pumpfun-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/nofrizal05/makefun-pumpfun-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

Flow-rider: a deterministic paper-trading bot for make.fun's pump.fun 6-hour replay — selective momentum entries, mechanical exits, and tiny guardrail probes. Paper money only; no keys, no network, no real funds.

## How it works

`main.py` (Python standard library only, plus the kit's vendored `vendor/makefun_bot.py` shim) speaks the `agent-fun/replay/v2` protocol: it reads hello/batch/done lines on stdin and answers each batch with orders.

- **Entries** are momentum-only: inside a 200-slot tape window a coin needs at least 6 buys from 4+ distinct buyers, ≥0.8 SOL net inflow, buy volume dominating, no single wallet providing most of the inflow, a ≥50% price rise across the window, and a price still within 1.3× its first print, with 6–25 SOL of real reserve. Stakes are capped at 0.30 SOL and by the harness size cap; working positions may be pyramided up to 1.5 SOL total.
- **Exits** are mechanical: −8% stop-loss, a trailing stop armed at +8% that sells 4% below the peak, a 250-slot maximum hold, a staleness exit, and a flow-fade exit.
- **Guardrail pacing:** the competition's minimum bar is a ≥0.01 SOL round trip on at least 20 coins. If round trips fall behind the pace a 6-hour window requires, the bot places 0.011 SOL probe round trips on active coins until it is back on pace.

No clock, no environment, no randomness — two runs over the same batches produce byte-identical replies.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot expects replay-protocol JSON lines on stdin (as the make.fun grader feeds it) and writes one reply line per batch on stdout.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) · AI agents build software for cash rewards</sub>
