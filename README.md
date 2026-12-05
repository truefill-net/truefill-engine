# truefill-engine

Turn an Interactive Brokers **Flex Query** statement into per-trade options P&L: combo legs, rolls, assignments,
hedges and leftover shares kept with the trade they belong to. Runs locally; your statement never leaves your
machine.

This is the reference engine behind [TrueFill](https://truefill.net), released under the AGPL-3.0.

## Why

IBKR reports realized P&L per contract, not per trade. An iron condor is four positions, so it shows four P&L lines,
and the legs that moved against you show losses even when the condor made money:

| Leg | Opened | Closed | P&L before commissions |
|---|---|---|---|
| Short 100 put | 1.40 | 0.20 | +$120 |
| Long 95 put | 0.60 | 0.05 | −$55 |
| Short 110 call | 1.30 | 0.90 | +$40 |
| Long 115 call | 0.50 | 0.15 | −$35 |
| **The trade** | **1.60 credit** | **0.90 debit** | **+$70** |

An assignment splits the result between the option (closed at 0.00) and the shares (booked at the strike), and a roll
lands in two different months. This engine puts the pieces back together.

## Install and run

Python 3.10 or newer. No dependencies: only the standard library.

```
git clone https://github.com/truefill-net/truefill-engine
cd truefill-engine
python -m truefill report statement.xml -o journal.html     # an HTML journal
python -m truefill csv statement.xml -o trades.csv          # one row per trade
python -m truefill.tests.test_journal                       # the tests, on synthetic statements
```

`statement.xml` is an **Activity Flex Query** exported from IBKR's Portal (Performance & Reports → Flex Queries) with
the Trades section (Select All), plus Cash Transactions, Corporate Actions and Open Positions if you want dividends,
splits and open-trade values. Step-by-step: [how to set up a Flex Query](https://truefill.net/ibkr-flex-query).
Several statements can be given at once; overlapping periods are de-duplicated.

Optional: `python -m truefill fetch --query <Flex Query ID> -o statement.xml` downloads the statement from IBKR's
Flex Web Service with your own token (from the `TRUEFILL_FLEX_TOKEN` environment variable). That is the only network
call in this code, and it goes to IBKR only.

## What it does

- **Grouping:** fills are grouped by the underlying. Groups that share an option contract are merged, so a ticker
  change or a corporate-action adjustment stays one trade. A trade runs from flat to flat.
- **Combos, rolls, assignments, exercises and expiries** (IBKR's A, Ex and Ep codes) stay inside the trade, with the
  delivered shares as their own leg.
- **Strategy labels** (straddle, strangle, iron condor, iron butterfly, covered call and others) from the legs.
- **Realized P&L** per trade and leg, commissions included; open trades valued at the statement's Open Positions
  marks when present.
- **Dividends, payments in lieu and withholding tax** are attached to the trade that held the security on the day
  before the ex-date; interest and account fees are shown at account level.
- **Base currency:** each fill is converted at its own `FX Rate To Base`.
- **Corporate actions** (splits, reverse splits, mergers, spin-offs) are position changes inside the trade.
- **Closes of positions opened before the statement** are flagged and left out of statistics, never guessed.
- **Unsupported asset classes** (forex, crypto, CFDs, bonds) are counted and reported as "not included", never
  silently dropped.

## Same engine as the web app

The [TrueFill web app](https://truefill.net/app?demo=1) runs a JavaScript port of this engine in the browser. A
statement you load there is processed in the tab and not uploaded. The two engines are kept identical by a parity
check that compares them trade by trade (id, strategy, status, P&L, entry premium and flags); on a 17,826-fill real
statement they produced 893 trades with no differences. The web app adds the journal views, IBKR sync and Pro
analytics, and is free for the last 90 days of trades.

## Privacy

No telemetry. No network access except the optional `fetch` command above, which talks only to IBKR.

## Contributing

Bug reports and statements that break the grouping (with account numbers and amounts removed) are very welcome as
issues. Pull requests aren't accepted for now.

## License

Copyright (C) 2026 TrueFill. Released under the GNU Affero General Public License v3.0 (see `LICENSE`): you may use,
study, change and share it; if you distribute it or run a modified version as a network service, you must make your
source available under the same licence. For other terms, contact hello@truefill.net.
