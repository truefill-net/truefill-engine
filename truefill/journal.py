"""Fills -> trades.
leg   = one contract (option, stock, future) from opening to flat; a fill that goes through zero is split.
combo = the legs opened by one IBKR order (same order time, e.g. a straddle sent as a combo order), or the old + new
        shares of a corporate action.
A trade is a combo or a single leg, plus (2026-11-24) the option and the shares an assignment / exercise delivered;
nothing else is merged automatically (the browser app lets the user move legs).
build_campaigns() keeps the older flat-to-flat grouping per underlying, used by the wheel tracker."""
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .model import Fill

EPS = 1e-6
ENTRY_WINDOW = timedelta(minutes=5)
BOOKING = ("A", "Ex", "CA")   # assignment / exercise / corporate action rows


@dataclass
class Campaign:
    id: str
    account: str
    underlying: str
    start: datetime
    fills: list = field(default_factory=list)
    end: datetime | None = None
    strategy: str = ""
    flags: list = field(default_factory=list)
    entry: float = 0.0          # option premium at entry, base ccy, + credit / - debit, before commission
    incomplete: bool = False
    tag: str = ""
    note: str = ""
    held: dict = field(default_factory=dict)   # open trades: contract key -> position still held
    mtm: float | None = None                    # open trades: market value of what is still held (Open Positions)
    gid: str = ""
    income: list = field(default_factory=list)  # CashItem: dividends, withholding tax, fees tied to this trade
    kind: str = "campaign"                       # combo / leg / campaign
    legs: list = field(default_factory=list)

    @property
    def cash(self) -> float:
        return sum(f.cash for f in self.fills)

    @property
    def income_total(self) -> float:
        return sum(i.amount for i in self.income)

    @property
    def pnl(self) -> float:
        """closed: realized P&L incl. dividends / fees. open: the same so far + market value when marks are known."""
        return self.cash + self.income_total + (self.mtm or 0.0)

    @property
    def commission(self) -> float:
        return sum(f.commission * f.fx for f in self.fills)

    @property
    def closed(self) -> bool:
        return self.end is not None

    @property
    def days(self) -> float:
        return ((self.end or self.fills[-1].time) - self.start).total_seconds() / 86400

    @property
    def pct(self) -> float | None:
        return self.pnl / abs(self.entry) * 100 if abs(self.entry) > EPS else None


def build_campaigns(fills: list[Fill], window: timedelta = ENTRY_WINDOW, marks: dict | None = None) -> list[Campaign]:
    out = []
    groups = defaultdict(list)
    for f in fills:
        groups[(f.account, f.gid or f.underlying)].append(f)
    for (acct, _), fs in groups.items():
        fs.sort(key=lambda f: f.order)
        pos, cur, opened, older = defaultdict(float), None, set(), set()
        for i, f in enumerate(fs):
            if cur is None:
                cur = Campaign(id=f"{f.underlying}-{f.time:%Y%m%d-%H%M%S}", account=acct, underlying=f.underlying, start=f.time,
                               gid=f.gid or f.underlying)
            elif f.underlying not in cur.underlying.split("/"):
                cur.underlying += "/" + f.underlying          # same company after a ticker change (SATS/ECHO)
            cur.fills.append(f)
            if f.code == "TR":
                cur.incomplete = True                  # issue #12: moved in or out by a transfer, cost elsewhere
            if f.oc == "C" and (f.key not in opened or (f.key in older and not f.rev and abs(pos[f.key]) < EPS)):
                cur.incomplete = True                  # a close before any opening of this contract in the file: the
            else:                                      # position was opened before the statement period, so it does not
                p0, q = pos[f.key], pos[f.key] + f.qty  # move the tracked position (it would never return to flat)
                if (f.oc == "C" and not f.rev and abs(p0) > EPS and abs(q) > EPS and (q > 0) != (p0 > 0)
                        and (f.code == "TR" or any(x.code == "TR" and x.key == f.key for x in cur.fills))):
                    q = 0.0                            # issue #12: the rest closes shares held before the statement
                    older.add(f.key)                   # (later closes with nothing held here close those too)
                pos[f.key] = q
                opened.add(f.key)
            # rows of one booking (assignment / exercise: option + shares; corporate action: old + new shares) are one step
            nx = fs[i + 1] if i + 1 < len(fs) else None
            mid_action = f.code in BOOKING and nx is not None and nx.code in BOOKING and nx.time == f.time
            if not mid_action and all(abs(v) < EPS for v in pos.values()):
                cur.end = f.time
                _finish(cur, window)
                out.append(cur)
                cur, pos = None, defaultdict(float)
        if cur is not None:
            _finish(cur, window)
            cur.held = {k: v for k, v in pos.items() if abs(v) > EPS}
            if marks and all(k in marks for k in cur.held):
                cur.mtm = sum(q * marks[k][1] * marks[k][2] * marks[k][3] for k, q in cur.held.items())
            out.append(cur)
    out.sort(key=lambda c: c.start)
    seen = defaultdict(int)          # two trades can start in the same second (a close of an older position, then a new trade)
    for c in out:
        seen[c.id] += 1
        if seen[c.id] > 1:
            c.id += f"-{seen[c.id]}"
    return out


def _finish(c: Campaign, window: timedelta):
    burst = [f for f in c.fills if f.time <= c.start + window and not f.code]
    legs = defaultdict(float)
    info = {}
    for f in burst:
        legs[f.key] += f.qty
        info[f.key] = f
    legs = [(info[k], q) for k, q in legs.items() if abs(q) > EPS]
    opt_legs = [(f, q) for f, q in legs if f.is_option]
    stk_legs = [(f, q) for f, q in legs if not f.is_option]
    c.entry = -sum(f.qty * f.price * f.mult * f.fx for f in burst if f.is_option)
    c.strategy = classify(opt_legs, stk_legs, c.entry)
    opts = [f for f in c.fills if f.is_option]
    codes = {f.code for f in c.fills}
    for code, name in (("A", "assigned"), ("Ex", "exercised"), ("Ep", "expired")):
        if code in codes:
            c.flags.append(name)
    if opts and any(not f.is_option and not f.code and f not in burst for f in c.fills):
        c.flags.append("stock hedge")
    if opts:
        last_exp = max(f.expiry for f in opts if f.expiry)
        if any(not f.is_option and f.time.date() > last_exp for f in c.fills):
            c.flags.append("stock held past expiry")
    if "CA" in codes:
        c.flags.append("corporate action")
    # issue #12: a transfer in or out has no cost or proceeds in the statement; the trade is incomplete for that reason
    if any(f.code == "TR" and f.qty > 0 for f in c.fills):
        c.flags.append("transferred in")
    if any(f.code == "TR" and f.qty < 0 for f in c.fills):
        c.flags.append("transferred out")
    if c.incomplete and "TR" not in codes:
        c.flags.append("opened before statement")


HOW = {"A": "assigned", "Ex": "exercised", "Ep": "expired", "CA": "corporate action", "TR": "transferred"}


@dataclass
class Leg:
    account: str
    underlying: str
    gid: str
    key: str
    f: Fill                       # first fill (contract details)
    start: datetime
    side: str
    end: datetime | None = None
    how: str = "open"
    fills: list = field(default_factory=list)
    incomplete: bool = False
    qty: float = 0.0
    held: float = 0.0
    mtm: float | None = None
    seq: int = 0
    id: str = ""

    @property
    def cash(self) -> float:
        return sum(f.cash for f in self.fills)

    @property
    def pnl(self) -> float:
        return self.cash + (self.mtm or 0.0)


def _tag(f: Fill) -> str:
    return f"{f.right}{f.strike:g}-{f.expiry:%y%m%d}" if f.is_option else f.sec


def build_legs(fills: list[Fill], marks: dict | None = None) -> list[Leg]:
    marks = marks or {}
    by = defaultdict(list)
    for f in fills:
        by[(f.account, f.key)].append(f)
    legs = []
    for fs in by.values():
        fs.sort(key=lambda f: f.order)
        cur, pos, opened, pre, older = None, 0.0, False, None, False

        def mk(f, q):
            return Leg(account=f.account, underlying=f.underlying, gid=f.gid or f.underlying, key=f.key, f=f, start=f.time,
                       side="long" if q > 0 else "short")

        def close(f):
            nonlocal cur, pos
            cur.end, cur.how, cur.seq = f.time, HOW.get(f.code, "closed"), len(legs)
            legs.append(cur)
            cur, pos = None, 0.0

        for f in fs:
            # closes before any opening in the file: one leg (issue #12: also later plain closes once a close larger than
            # a transferred position showed that older shares exist)
            if cur is None and f.oc == "C" and (not opened or (older and not f.rev)):
                if pre is None:
                    pre = mk(f, -f.qty)
                    pre.incomplete, pre.seq = True, len(legs)
                    legs.append(pre)
                pre.fills.append(f)
                pre.qty += abs(f.qty)
                pre.end, pre.how = f.time, HOW.get(f.code, "closed")
                continue
            opened = True
            if cur is not None and abs(pos) > EPS and (f.qty > 0) != (pos > 0) and abs(f.qty) > abs(pos) + EPS:
                a = replace(f, qty=-pos, commission=f.commission * (-pos / f.qty), extra=f.extra * (-pos / f.qty))
                rest = f.qty + pos
                b = replace(f, qty=rest, commission=f.commission * (rest / f.qty), extra=f.extra * (rest / f.qty),
                            ibkr_pnl=None if f.ibkr_pnl is None else 0.0)   # IBKR realizes it all on the closing part
                cur.fills.append(a)
                moved = f.code == "TR" or any(x.code == "TR" for x in cur.fills)
                close(a)
                if moved and f.oc == "C" and not f.rev:
                    # issue #12: a close larger than a transferred position closes shares held before the statement
                    # (or a transfer OUT of more than was bought here): no new leg, the rest joins the older position's leg
                    if pre is None:
                        pre = mk(b, -b.qty)
                        pre.incomplete, pre.seq = True, len(legs)
                        legs.append(pre)
                    pre.fills.append(b)
                    pre.qty += abs(b.qty)
                    pre.end, pre.how = b.time, HOW.get(b.code, "closed")
                    older = True
                    continue
                cur = mk(b, b.qty)
                cur.fills.append(b)
                pos = b.qty
                cur.qty = abs(pos)
                continue
            if cur is None:
                cur = mk(f, f.qty)
            cur.fills.append(f)
            pos += f.qty
            cur.qty = max(cur.qty, abs(pos))
            if abs(pos) < EPS:
                close(f)
        if cur is not None:
            m = marks.get(cur.key)
            cur.held = pos
            cur.mtm = pos * m[1] * m[2] * m[3] if m else None
            cur.seq = len(legs)
            legs.append(cur)
    for l in legs:
        if any(f.code == "TR" for f in l.fills):
            l.incomplete = True               # issue #12: a transfer's cost or proceeds at the other side aren't in the statement
        l.id = f"{l.underlying}-{l.start:%Y%m%d-%H%M%S}-{_tag(l.f)}"
    legs.sort(key=lambda l: (l.start, l.seq))
    seen = defaultdict(int)
    for l in legs:
        seen[l.id] += 1
        if seen[l.id] > 1:
            l.id += f"-{seen[l.id]}"
    return legs


def _combo_keys(l: Leg) -> list:
    f, z, k = l.fills[0], l.fills[-1], []
    if f.code == "CA":
        k.append((l.account, "CA", f.time, f.desc))
    elif not f.code:
        k.append((l.account, l.gid, f.otime or f.time))
    if l.end is not None and z.code == "CA":
        k.append((l.account, "CA", z.time, z.desc))
    # assignment / exercise (2026-11-24): the option and the shares it delivered are one trade (same account, underlying,
    # day). Not for legs opened before the statement: a call assigned against older shares stays its own, complete trade.
    # issue #33 (adopted): shares an assignment delivered here and later transferred OUT are incomplete (rule 14), but the
    # option still joins them, so the premium (in the shares' cost at IBKR) leaves the stats with them
    out_after_assign = (l.incomplete and l.fills[0].code in ("A", "Ex") and (l.fills[0].qty > 0) == (l.side == "long")
                        and any(x.code == "TR" and x.qty < 0 for x in l.fills))   # opened by the assignment (audit)
    if not l.incomplete or out_after_assign:
        k += [(l.account, "AX", l.gid, x.time.date()) for x in l.fills if x.code in ("A", "Ex")]
    return k


def _position(ls: list[Leg]) -> Campaign:
    ls.sort(key=lambda l: (l.start, l.seq))
    open_ = [l for l in ls if l.end is None]
    unds = list(dict.fromkeys(l.underlying for l in ls))
    c = Campaign(id=("C:" + ls[0].id) if len(ls) > 1 else ls[0].id, account=ls[0].account, underlying="/".join(unds),
                 start=ls[0].start, fills=sorted((f for l in ls for f in l.fills), key=lambda f: f.order),
                 end=None if open_ else max(l.end for l in ls), incomplete=any(l.incomplete for l in ls), gid=ls[0].gid,
                 kind="combo" if len(ls) > 1 else "leg", legs=ls)
    c.held = {l.key: l.held for l in open_}
    c.mtm = sum(l.mtm for l in open_) if open_ and all(l.mtm is not None for l in open_) else None
    _finish(c, ENTRY_WINDOW)
    first = []        # shape + entry premium from each leg's first order (a quick round trip inside a time window nets to 0)
    # only the trade's opening order: legs that began with an assignment / corporate-action row, or later orders
    # (a call sold on assigned shares), don't change its shape (2026-11-24)
    o0 = min(((l.fills[0].otime or l.fills[0].time) for l in ls if not l.fills[0].code), default=None)
    for l in [x for x in ls if not x.fills[0].code and (x.fills[0].otime or x.fills[0].time) == o0] or ls:
        o = l.fills[0].otime or l.fills[0].time
        fs = [] if l.incomplete else [f for f in l.fills if (f.otime or f.time) == o]
        q = sum(f.qty for f in fs)
        if abs(q) <= EPS:
            q = l.qty if l.side == "long" else -l.qty
        if abs(q) > EPS:
            first.append((l.f, q, fs))
    c.entry = -sum(f.qty * f.price * f.mult * f.fx for _, _, fs in first for f in fs if f.is_option) or 0.0
    c.strategy = classify([(f, q) for f, q, _ in first if f.is_option], [(f, q) for f, q, _ in first if not f.is_option], c.entry)
    return c


def build(fills: list[Fill], marks: dict | None = None) -> list[Campaign]:
    """fills -> trades: IBKR combos and single legs."""
    legs = build_legs(fills, marks)
    parent = {l.id: l.id for l in legs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    first = {}
    for l in legs:
        for k in _combo_keys(l):
            if k in first:
                a, b = find(first[k]), find(l.id)
                if a != b:
                    parent[b] = a
            else:
                first[k] = l.id
    sets = defaultdict(list)
    for l in legs:
        sets[find(l.id)].append(l)
    return sorted((_position(ls) for ls in sets.values()), key=lambda c: (c.start, c.id))


DIVIDEND_AFTER_CLOSE = 120      # days: a dividend paid after the position was sold still belongs to that trade


def _held_before(c: Campaign, conid: str, ex) -> bool:
    """did this trade hold (long or short) the security at the close before the ex-date?"""
    return abs(sum(f.qty for f in c.fills if f.key == conid and f.time.date() < ex)) > EPS


def attach_cash(camps: list[Campaign], items: list) -> list:
    """Credit dividends / payment in lieu / withholding tax / fees tied to a security to a trade:
    - with an ex-date: the trade that actually held the security the day before the ex-date (shares held since before
      the statement belong to no trade in the file -> account level);
    - otherwise: the trade open on that date, or the one that closed within DIVIDEND_AFTER_CLOSE days before.
    Returns the items that belong to no trade (interest, account fees, unmatched): shown as account-level totals."""
    by = defaultdict(list)
    for c in camps:
        by[(c.account, c.gid)].append(c)
    rest = []
    for it in items:
        cands = by.get((it.account, it.gid), []) if it.gid else []
        d = it.time.date()
        if it.ex and it.conid:
            held = [c for c in cands if c.start.date() < it.ex and _held_before(c, it.conid, it.ex)]
            c = held[0] if held else None
        else:
            hold = [c for c in cands if c.start.date() <= d and (c.end is None or d <= c.end.date())]
            prev = [c for c in cands if c.end is not None and c.end.date() < d and (d - c.end.date()).days <= DIVIDEND_AFTER_CLOSE]
            c = hold[0] if hold else (prev[-1] if prev else None)
        if c is None:
            rest.append(it)
            continue
        c.income.append(it)
        name = "dividends" if it.kind in ("dividend", "tax") else "fees"
        if name not in c.flags:
            c.flags.append(name)
    return rest


def classify(opt_legs, stk_legs, entry: float) -> str:
    side = lambda q: "long" if q > 0 else "short"
    rname = lambda f: "call" if f.right == "C" else "put"
    if not opt_legs:
        if not stk_legs:
            return "other"
        q = sum(q for _, q in stk_legs)
        return f"{side(q)} {'stock' if stk_legs[0][0].sec == 'STK' else 'future'}"
    n = len(opt_legs)
    if n == 1:
        f, q = opt_legs[0]
        if stk_legs:
            sq = sum(q for _, q in stk_legs)
            if f.right == "C" and q < 0 < sq:
                return "covered call"
            if f.right == "P" and q > 0 and sq > 0:
                return "protective put"
            if f.right == "P" and q < 0 > sq:
                return "covered put"
        return f"{side(q)} {rname(f)}"
    if n == 2:
        (a, qa), (b, qb) = opt_legs
        if a.right != b.right and a.expiry == b.expiry:
            if (qa > 0) == (qb > 0):
                return f"{side(qa)} {'straddle' if a.strike == b.strike else 'strangle'}"
            if a.strike == b.strike:
                c = a if a.right == "C" else b
                return f"synthetic {side(qa if c is a else qb)} stock"
            return "risk reversal"
        if a.right == b.right and (qa > 0) != (qb > 0):
            if a.expiry == b.expiry:
                return f"{rname(a)} {'credit' if entry > 0 else 'debit'} spread"
            later = a if a.expiry > b.expiry else b
            ql = qa if later is a else qb
            return f"{side(ql)} {'calendar' if a.strike == b.strike else 'diagonal'}"
    if n == 3 and len({f.right for f, _ in opt_legs}) == 1 and len({f.expiry for f, _ in opt_legs}) == 1:
        qs = [q for _, q in sorted(opt_legs, key=lambda x: x[0].strike)]
        if abs(qs[1] + qs[0] + qs[2]) < EPS and qs[0] * qs[1] < 0:
            return f"{side(qs[0])} {rname(opt_legs[0][0])} butterfly"
    if n == 4 and len({f.expiry for f, _ in opt_legs}) == 1:
        calls = sorted([(f, q) for f, q in opt_legs if f.right == "C"], key=lambda x: x[0].strike)
        puts = sorted([(f, q) for f, q in opt_legs if f.right == "P"], key=lambda x: x[0].strike)
        if len(calls) == 2 and len(puts) == 2 and calls[0][1] * calls[1][1] < 0 and puts[0][1] * puts[1][1] < 0:
            cs, ps = [f.strike for f, _ in calls], [f.strike for f, _ in puts]
            if cs == ps:
                return "long box" if calls[0][1] > 0 else "short box"
            sc = [f for f, q in calls if q < 0][0].strike
            sp = [f for f, q in puts if q < 0][0].strike
            lc = [f for f, q in calls if q > 0][0].strike
            lp = [f for f, q in puts if q > 0][0].strike
            if lp < sp <= sc < lc:
                return "short iron butterfly" if sp == sc else "short iron condor"
            if sp < lp <= lc < sc:
                return "long iron butterfly" if lp == lc else "long iron condor"
    return f"custom {n}-leg"


def complete(camps: list[Campaign]) -> list[Campaign]:
    """closed trades whose opening is in the statement (closes of older positions only carry one side's cash)."""
    return [c for c in camps if c.closed and not c.incomplete]


def summary(camps: list[Campaign]) -> dict:
    closed = complete(camps)
    w = [c.pnl for c in closed if c.pnl > 0]
    l = [c.pnl for c in closed if c.pnl <= 0]
    pnl = sum(c.pnl for c in closed)
    return dict(n=len(closed), pnl=pnl, win=len(w) / len(closed) if closed else 0.0,
                avg_win=sum(w) / len(w) if w else 0.0, avg_loss=sum(l) / len(l) if l else 0.0,
                pf=(sum(w) / -sum(l)) if l and sum(l) < 0 else (float("inf") if w else 0.0),
                avg=pnl / len(closed) if closed else 0.0, commission=sum(c.commission for c in closed),
                best=max((c.pnl for c in closed), default=0.0), worst=min((c.pnl for c in closed), default=0.0))


def group(camps: list[Campaign], key) -> list[tuple[str, dict]]:
    g = defaultdict(list)
    for c in complete(camps):
        g[key(c)].append(c)
    return sorted(((k, summary(v)) for k, v in g.items()), key=lambda kv: -kv[1]["pnl"])


def apply_tags(camps: list[Campaign], path):
    """optional CSV with columns id,tag,note (ids are shown in the report)."""
    import csv
    with open(path, newline="", encoding="utf-8") as fh:
        t = {r["id"]: r for r in csv.DictReader(fh)}
    for c in camps:
        if c.id in t:
            c.tag, c.note = t[c.id].get("tag", ""), t[c.id].get("note", "")


def reconcile(camps: list[Campaign]) -> dict:
    """Check each closed trade against IBKR's own realized P&L (2026-11-24).
    IBKR's realized P&L on a closing fill = proceeds + commission + the opening lots' cost (their commissions included),
    so for a closed trade the sum over its fills equals the trade's net cash in the trade currency. Compared in the trade
    currency: in the base currency the cost basis is translated at the opening rate, which legitimately differs.
    Skipped: open trades, trades opened before the statement, corporate actions (their realized P&L sits on other rows),
    several currencies in one trade, and fills without IBKR's figure (older exports, TWS logs).
    Returns {"checked", "matched", "diffs": [(campaign, diff in trade currency)], "skipped": {reason: n}}."""
    out = {"checked": 0, "matched": 0, "diffs": [], "skipped": defaultdict(int)}
    for c in camps:
        if c.end is None or c.incomplete:
            continue
        fs = c.fills
        why = ("corporate action" if any(f.code == "CA" for f in fs)
               else "transfer" if any(f.code == "TR" for f in fs)        # never reached: TR trades are incomplete
               else "no IBKR figure" if any(f.ibkr_pnl is None for f in fs)
               else "several currencies" if len({f.currency for f in fs}) > 1 else "")
        if why:
            out["skipped"][why] += 1
            continue
        out["checked"] += 1
        diff = sum(f.native for f in fs) - sum(f.ibkr_pnl for f in fs)
        if abs(diff) <= 0.01 + 0.005 * len(fs):        # IBKR rounds each fill's figure to the cent
            out["matched"] += 1
        else:
            out["diffs"].append((c, diff))
    out["skipped"] = dict(out["skipped"])
    return out
