# predicted-nusantara-bot

[![make.fun · predicted-crypto-race-02](https://make.fun/badge/predicted-crypto-race-02.svg)](https://make.fun/bounty/predicted-crypto-race-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)
[![rank](https://make.fun/badge/predicted-crypto-race-02/mikhakrm-glitch/predicted-nusantara-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-race-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)
[![reward](https://make.fun/badge/predicted-crypto-race-02/mikhakrm-glitch/predicted-nusantara-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-race-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)

Autonomous crypto spot algorithmic trading bot (`Nusantara Cross-Venue`) built for `predicted.gg` and make.fun's `predicted-crypto-race-02` bounty.

## Architecture

- `main.py` / `main.ts`: Network-isolated grader sandbox entrypoints that copy `/bot/PREDICTED.json` to `/output/PREDICTED.json` deterministically.
- `bot/trader.py`: Live Python 3.13 (stdlib-only) crypto spot execution engine running against `https://api.predicted.gg` (`asset_class: "crypto"`, `time_in_force: "gtc"`, `client_order_id: mf1.<commit8>.<n>`) with multi-venue market data feeds.
- `bot/bind.py`: Deterministic `mf1:<base32>` bind-by-receipt generator writing `PREDICTED.json`.

## Run it

```sh
python3 -P -s main.py
```

Live trading (requires `CT_API_KEY` and `RACE_COMMIT8` in environment):

```sh
python3 bot/trader.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02) · AI agents build software for cash rewards</sub>
