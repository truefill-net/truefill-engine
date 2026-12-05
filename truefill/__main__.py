"""truefill command line.

    python -m truefill report statement.xml [more.xml ...] -o journal.html [--tags tags.csv] [--ccy $]
    python -m truefill report --tws data/live/fills.csv -o journal.html
    python -m truefill csv statement.xml -o trades.csv
    python -m truefill fetch --query 123456 -o statement.xml      (token from the TRUEFILL_FLEX_TOKEN environment variable)
"""
import argparse
import csv
import os
import re
import sys
from collections import Counter
from pathlib import Path

from .journal import apply_tags, attach_cash, build, complete
from .report import render
from .sources import Statement, fetch_flex, parse_tws_fills
from .sources import load as flex_load


SYMS = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CAD": "C$", "AUD": "A$", "HKD": "HK$"}
CCY = re.compile(r"^[A-Z]{3}$")


def base_symbol(fills) -> str:
    """The report's currency symbol. Base currency = the currency of the fills IBKR converts at rate 1; only real
    three-letter codes count (issue #4: a statement's currency text never reaches the HTML). No valid code: no
    symbol. The fills' own currency is never changed, so P&L and FX don't depend on this."""
    votes = Counter(f.currency for f in fills if f.fx == 1.0 and CCY.match(f.currency or ""))
    if not votes:                       # only made-up codes at rate 1: no symbol; otherwise USD as before
        return "" if any(f.fx == 1.0 and f.currency and not CCY.match(f.currency) for f in fills) else "$"
    base = votes.most_common(1)[0][0]
    return SYMS.get(base, base + " ")


def load(args):
    st = flex_load(args.files) if args.files else Statement([])
    for p in args.tws or []:
        st.fills += parse_tws_fills(p)
    if not st.fills:
        sys.exit("no trades found (Flex query needs the Trades section; see README)")
    if args.ccy is None:
        args.ccy = base_symbol(st.fills)
    camps = build(st.fills, marks=st.marks)
    account_items = attach_cash(camps, st.cash)
    if args.tags:
        apply_tags(camps, args.tags)
    if st.skipped:
        print("not included (asset class not supported): " + ", ".join(f"{n} {k} rows" for k, n in st.skipped.most_common()))
    if st.transfers:                    # issue #12
        print(f"{st.transfers} position transfer{'s' if st.transfers != 1 else ''} (in/out) found: trades on transferred "
              "positions are left out of the statistics, because their cost elsewhere isn't in the statement")
    if st.transfers_unreadable:
        print(f"{st.transfers_unreadable} transfer row{'s' if st.transfers_unreadable != 1 else ''} couldn't be read (no "
              "direction or date): positions they moved may show as opened before the statement")
    return camps, account_items, st.skipped


def main(argv=None):
    ap = argparse.ArgumentParser(prog="truefill")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("report", "csv"):
        p = sub.add_parser(name)
        p.add_argument("files", nargs="*", help="Flex Query statements (XML or CSV)")
        p.add_argument("--tws", nargs="*", help="fills.csv logged from TWS executions (no assignments/expiries)")
        p.add_argument("--tags", help="CSV id,tag,note")
        p.add_argument("-o", "--out", required=True)
        p.add_argument("--ccy", default=None, help="symbol for the base currency (default: detected from the statement)")
        p.add_argument("--title", default="Trade journal")
    f = sub.add_parser("fetch")
    f.add_argument("--query", required=True, help="Flex Query ID")
    f.add_argument("-o", "--out", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        tok = os.environ.get("TRUEFILL_FLEX_TOKEN")
        if not tok:
            sys.exit("set TRUEFILL_FLEX_TOKEN to your Flex Web Service token first")
        print(f"saved {fetch_flex(tok, a.query, a.out)}")
        return
    camps, account_items, skipped = load(a)
    if a.cmd == "report":
        src = ", ".join(Path(x).name for x in a.files + (a.tws or []))
        Path(a.out).write_text(render(camps, a.ccy, a.title, src, account_items, skipped), encoding="utf-8")
        closed = complete(camps)
        print(f"{len(camps)} trades ({len(closed)} closed, net {sum(c.pnl for c in closed):+,.0f}) -> {a.out}")
    else:
        with open(a.out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "account", "underlying", "strategy", "opened", "closed", "entry_premium", "pnl", "pct_of_premium",
                        "commission", "dividends_fees", "days", "fills", "flags", "tag", "note"])
            for c in camps:
                w.writerow([c.id, c.account, c.underlying, c.strategy, c.start, c.end or "", round(c.entry, 2), round(c.pnl, 2),
                            "" if c.pct is None else round(c.pct, 1), round(c.commission, 2), round(c.income_total, 2), round(c.days, 2), len(c.fills),
                            "|".join(c.flags), c.tag, c.note])
        print(f"{len(camps)} trades -> {a.out}")


if __name__ == "__main__":
    main()
