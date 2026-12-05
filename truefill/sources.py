"""Inputs.
  load(paths)           IBKR Flex Query statements, XML or CSV: Trades (assignments / exercises / expiries included),
                        Corporate Actions (splits, mergers), Cash Transactions (dividends, fees, interest), Open Positions
  parse_flex(path)      the fills of one statement
  parse_tws_fills(path) a fills.csv logged from TWS executions (no assignments / expiries -> those trades stay open)
  fetch_flex(token, query_id, out)  download a statement through the Flex Web Service (the user's own token)
"""
import csv
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .model import SUPPORTED, CashItem, Fill

ALIASES = {  # normalized column name -> field
    "assetcategory": "sec", "assetclass": "sec", "currency": "currency", "currencyprimary": "currency",
    "fxratetobase": "fx", "symbol": "symbol", "underlyingsymbol": "underlying", "multiplier": "mult", "strike": "strike",
    "expiry": "expiry", "putcall": "right", "datetime": "time", "tradedate": "date", "quantity": "qty",
    "tradeprice": "price", "ibcommission": "ibcomm", "buysell": "side", "opencloseindicator": "oc", "notes": "notes",
    "notescodes": "notes", "conid": "conid", "levelofdetail": "level", "accountid": "account", "clientaccountid": "account",
    "tradeid": "tradeid", "transactionid": "txid", "underlyingconid": "uconid", "position": "position", "markprice": "mark",
    "proceeds": "proceeds", "actiondescription": "desc", "description": "desc", "type": "type", "amount": "amount",
    "settledate": "settle", "reportdate": "report", "exdate": "exdate", "actionid": "action", "ordertime": "otime",
    "fifopnlrealized": "rpnl", "realizedpl": "rpnl",
    "price": "price", "commission": "commission",       # other exports' column names (the browser read them already; issue #12)
}


def _norm(k: str) -> str:
    return re.sub(r"[^a-z]", "", k.lower())


def _date(s: str) -> date | None:
    s = (s or "").strip()
    if not s:
        return None
    digits = re.sub(r"\D", "", s)[:8]
    return datetime.strptime(digits, "%Y%m%d").date() if len(digits) == 8 else None


def _time(s: str) -> datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 14:
        return datetime.strptime(digits[:14], "%Y%m%d%H%M%S")
    if len(digits) >= 12:
        return datetime.strptime(digits[:12], "%Y%m%d%H%M")
    d = _date(s)
    return datetime(d.year, d.month, d.day) if d else None


def _num(s, default=0.0) -> float:
    try:
        return float(str(s).replace(",", "")) if str(s).strip() not in ("", "--") else default
    except ValueError:
        return default


def _codes(notes: str) -> str:
    parts = {p.strip() for p in re.split(r"[;,\s]+", notes or "") if p.strip()}
    for c in ("A", "Ex", "Ep"):
        if c in parts:
            return c
    return ""


def _row_to_fill(r: dict) -> Fill | None:
    r = {ALIASES[_norm(k)]: v for k, v in r.items() if _norm(k) in ALIASES}
    sec = (r.get("sec") or "").upper()
    if sec not in SUPPORTED:
        return None
    if r.get("level") and r["level"].upper() not in ("EXECUTION", "ORDER"):
        return None                                    # CLOSED_LOT etc. duplicate the executions
    code = _codes(r.get("notes", ""))
    t = _time(r.get("time", "")) or _time(r.get("date", ""))
    if t is None:
        return None
    if code and t.hour == 0 and t.minute == 0:
        t = t.replace(hour=23, minute=59)              # bookings dated on the expiry day, after that day's trades
    qty = abs(_num(r.get("qty")))
    side = (r.get("side") or "").upper()
    if side.startswith("SELL") or (not side and _num(r.get("qty")) < 0):
        qty = -qty
    if qty == 0:
        return None
    opt = sec in ("OPT", "FOP")
    right = (r.get("right") or "").upper()[:1] or None
    und = (r.get("underlying") or "").strip() or (r.get("symbol") or "").split()[0]
    return Fill(time=t, account=(r.get("account") or "").strip(), underlying=und, symbol=(r.get("symbol") or "").strip(),
                sec=sec, expiry=_date(r.get("expiry", "")) if opt else None, strike=_num(r.get("strike"), None) if opt else None,
                right=right if opt else None, qty=qty, price=_num(r.get("price")),
                mult=_num(r.get("mult"), 100.0 if opt else 1.0) or (100.0 if opt else 1.0),
                # IBKR's ibCommission: negative = charged, positive = a rebate (abs() counted rebates as costs; fixed 2026-11-20)
                commission=-_num(r["ibcomm"]) if str(r.get("ibcomm", "")).strip() not in ("", "--") else abs(_num(r.get("commission"))),
                currency=(r.get("currency") or "USD").strip(),
                fx=_num(r.get("fx"), 1.0) or 1.0, code=code, oc=(r.get("oc") or "").strip()[:1].upper(),
                rev={"C", "O"} <= set(re.split(r"[;,\s]+", (r.get("oc") or "").upper())),
                key=(r.get("conid") or "").strip() or f"{und}|{sec}|{r.get('expiry', '')}|{r.get('strike', '')}|{right}",
                uid=(r.get("tradeid") or r.get("txid") or "").strip(), otime=_time(r.get("otime", "")),
                gid=((r.get("uconid") if opt else r.get("conid")) or "").strip() or und,
                ibkr_pnl=_num(r["rpnl"]) if str(r.get("rpnl", "")).strip() not in ("", "--") else None)


SECTIONS = {"Trade": "trades", "CorporateAction": "corp", "CashTransaction": "cash", "OpenPosition": "open"}


def _transfer_to_fill(raw: dict) -> "Fill | str | None":
    """issue #12: a row of the Transfers section (ACATS / ATON / internal) as a position change with no price: code "TR",
    price 0, commission 0. Its cost or proceeds at the other side are not in the statement, so the trade it touches is left
    incomplete (journal.build_legs). The sign comes from Direction (IN +, OUT -), never from the Quantity's sign.
    Returns "unreadable" for any row without a usable Direction or date (issue #63: whatever its asset class, as the app
    counts it), None for other rows TrueFill doesn't use."""
    r = _alias(raw)
    raw_n = {_norm(k): v for k, v in raw.items()}
    d = (raw_n.get("direction") or "").strip().upper()
    t = _time(r.get("time", "")) or _time(raw_n.get("date", ""))
    if d not in ("IN", "OUT") or t is None:
        return "unreadable"
    sec = (r.get("sec") or "").upper()
    qty = abs(_num(r.get("qty")))
    if sec not in SUPPORTED or qty == 0:
        return None
    if d == "OUT" and not _time(r.get("time", "")):
        t = t.replace(hour=23, minute=59)              # dated only: an outgoing transfer comes after that day's trades
    opt = sec in ("OPT", "FOP")
    und = (r.get("underlying") or "").strip() or ((r.get("symbol") or "").split() or [""])[0]
    right = (r.get("right") or "").upper()[:1] or None
    return Fill(time=t, account=(r.get("account") or "").strip(), underlying=und, symbol=(r.get("symbol") or "").strip(),
                sec=sec, expiry=_date(r.get("expiry", "")) if opt else None, strike=_num(r.get("strike"), None) if opt else None,
                right=right if opt else None, qty=qty if d == "IN" else -qty, price=0.0,
                mult=_num(r.get("mult"), 100.0 if opt else 1.0) or (100.0 if opt else 1.0), commission=0.0,
                currency=(r.get("currency") or "USD").strip(), fx=_num(r.get("fx"), 1.0) or 1.0, code="TR",
                oc="O" if d == "IN" else "C",          # an outgoing transfer of a position held before the statement closes it
                key=(r.get("conid") or "").strip() or f"{und}|{sec}|{r.get('expiry', '')}|{r.get('strike', '')}|{right}",
                uid=("TR" + (r.get("txid") or "").strip()) if (r.get("txid") or "").strip() else "",
                gid=((r.get("uconid") if opt else r.get("conid")) or "").strip() or und,
                desc=(r.get("type") or "").strip())


# a row naming at least 3 of these columns is a header row (issue #12: every header row starts a section, so the rows of a
# section TrueFill doesn't read never fall into the one before it). The same list is in site/app.html.
HEADER_COLS = {"clientaccountid", "accountid", "currencyprimary", "currency", "assetclass", "assetcategory", "symbol", "conid",
               "description", "quantity", "fxratetobase", "datetime", "date", "tradedate", "reportdate", "multiplier"}


def _section_of(header: set) -> str | None:
    """CSV statements: which section a header row starts (several sections can follow each other in one file).
    "ignored": a header row of a section TrueFill doesn't read; None: not a header row."""
    if "reportdate" in header and "total" in header and "amount" not in header:
        return "nav"                                   # Net Asset Value in Base, one row per day (the app's rule; issue #62)
    if "transferprice" in header or {"direction", "transfercompany"} <= header:
        return "transfers"                             # issue #12: before the trades rules, it has Symbol + Quantity too
    if "tradeprice" in header or ("symbol" in header and "quantity" in header and "buysell" in header):
        return "trades"
    if "actiondescription" in header:
        return "corp"
    if "amount" in header and "type" in header:
        return "cash"
    # issue #52: a Flex CSV's Open Positions has a signed Quantity and no Position column
    if "markprice" in header and ("position" in header or ({"quantity", "conid"} <= header and "tradeprice" not in header)):
        return "open"
    if {"symbol", "quantity"} <= header and header & {"price", "tprice"}:
        return "trades"                                # issue #12: a price column too, so other sections aren't trades
    if len(header & HEADER_COLS) >= 3:
        return "ignored"
    return None


def _day8(s) -> str:
    """issue #62: a period end as yyyymmdd when it is a real date, else "" (the app's pdate gives null for e.g. "260430")."""
    d = re.sub(r"\D", "", s or "")[:8]
    return d if len(d) == 8 and _real_day([d], 0) else ""


def _real_day(rec, i) -> bool:
    """a BOF cell that is a real yyyyMMdd or yyyy-MM-dd date (issue #47; the same rule as the app's realDay)."""
    m = re.fullmatch(r"(\d{4})-?(\d{2})-?(\d{2})", rec[i].strip()) if len(rec) > i else None
    return bool(m) and 1990 <= int(m[1]) <= 2100 and 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31


_FLEX_CODES = {"TRNT", "TRNS", "CTRN", "POST", "POSS", "CORP", "EQUT", "EQUS", "TRFR", "ACCT", "RATE", "UNBC", "OPTT", "FIFO",
               "STFU", "CRTT", "SLBA"}   # IBKR's Flex section codes (issue #47)
_NOT_CODES = {"CASH", "BOND", "FUND", "BILL", "IOPT", "WARR"}   # 4-letter asset classes, never section codes (issue #47)


def read_sections(path) -> dict:
    """raw rows of the sections truefill uses: {"trades": [...], "corp": [...], "cash": [...], "open": [...],
    "transfers": [...]} (transfers: a CSV Transfers section, or XML <Transfer> rows: issue #43)."""
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    out = {v: [] for v in SECTIONS.values()}
    out["transfers"] = []
    if text.lstrip().startswith("<"):
        root = ET.fromstring(text)
        for tag, sec in SECTIONS.items():
            out[sec] = [dict(e.attrib) for e in root.iter(tag)]
        # issue #43: XML <Transfer> rows are position changes too (code TR), like a CSV Transfers section (#12)
        out["transfers"] = _detail([dict(e.attrib) for e in root.iter("Transfer")])
        # issue #62: the statement's period end (the latest toDate), to pick open-position marks as the app does
        out["end"] = max((_day8(e.get("toDate")) for e in root.iter("FlexStatement")), default="")
        out["fmt"] = "xml"
        return out
    sec, header = None, None
    out["nav"], out["fmt"] = [], "csv"   # issue #62: NAV rows only mark a header-less CSV's last day, as in the app
    for rec in csv.reader(text.splitlines()):
        if not rec:
            continue
        # issue #47 (same rule as the app): IBKR's header and trailer records (BOF/BOA/EOA/EOF, each section's BOS/EOS) are
        # never data, and a leading section code and line descriptor (CODE,HEADER|DATA) is removed
        # a section code is 4 letters and not an asset class (a Symbol column first could hold the ticker "EOS"), and a
        # BOF/BOA/EOA/EOF row never has a data row's cell count (QA of #47)
        c0 = rec[0].strip().upper()
        c1 = rec[1].strip().upper() if len(rec) > 1 else ""
        def is_code(c):
            return len(c) == 4 and c.isalpha() and c.isascii() and c not in _NOT_CODES
        if c0 in ("BOS", "EOS", "HEADER", "DATA") and c1 in _FLEX_CODES:   # the record type first, IBKR's codes only
            c0, c1 = c1, c0
        code = is_code(c0)
        blank_tail = all(not x.strip() for x in rec[2:])
        if c0 in ("BOF", "BOA", "EOA", "EOF") and (not header or len(rec) != len(header) or blank_tail
                                                  or (c0 == "BOF" and any(_real_day(rec, i) and _real_day(rec, i + 1) for i in range(2, len(rec) - 1)))):
            if c0 == "BOF":             # issue #62: the BOF's period end (the second of its first two adjacent dates), as the app
                i = next((i for i in range(2, len(rec) - 1) if _real_day(rec, i) and _real_day(rec, i + 1)), None)
                if i is not None and _day8(rec[i]) <= _day8(rec[i + 1]):   # a BOF ending before it starts is ignored
                    out["end"] = max(out.get("end", ""), _day8(rec[i + 1]))
            continue
        if code and c1 in ("BOS", "EOS"):
            sec, header = None, None
            continue
        if code and c1 in ("HEADER", "DATA"):
            rec = rec[2:]
        s = _section_of({_norm(c) for c in rec})
        if s:
            sec, header = s, rec
            continue
        if sec and sec != "ignored" and header and len(rec) == len(header):
            out[sec].append(dict(zip(header, rec)))
    return out


def _alias(raw: dict) -> dict:
    return {ALIASES[_norm(k)]: v for k, v in raw.items() if _norm(k) in ALIASES}


def _detail(rows: list[dict]) -> list[dict]:
    """sections that can hold both DETAIL and SUMMARY rows: keep DETAIL when present (else everything)."""
    lv = [(r, (_alias(r).get("level") or "").upper()) for r in rows]
    if any(l == "DETAIL" for _, l in lv):
        return [r for r, l in lv if l in ("DETAIL", "")]
    return rows


def _corp_fill(raw: dict) -> Fill | None:
    """a corporate action row as a position change: split / reverse split / merger / spin-off; proceeds = cash."""
    r = _alias(raw)
    sec = (r.get("sec") or "").upper()
    qty = _num(r.get("qty"))
    t = _time(r.get("time", "")) or _time(r.get("date", "")) or _time(r.get("report", ""))
    if sec not in SUPPORTED or t is None or (qty == 0 and _num(r.get("proceeds")) == 0):
        return None
    opt = sec in ("OPT", "FOP")
    und = (r.get("underlying") or "").strip() or ((r.get("symbol") or "").split() or [""])[0]
    right = (r.get("right") or "").upper()[:1] or None
    return Fill(time=t, account=(r.get("account") or "").strip(), underlying=und, symbol=(r.get("symbol") or "").strip(),
                sec=sec, expiry=_date(r.get("expiry", "")) if opt else None, strike=_num(r.get("strike"), None) if opt else None,
                right=right if opt else None, qty=qty, price=0.0, mult=_num(r.get("mult"), 100.0 if opt else 1.0) or (100.0 if opt else 1.0),
                commission=0.0, currency=(r.get("currency") or "USD").strip(), fx=_num(r.get("fx"), 1.0) or 1.0, code="CA",
                key=(r.get("conid") or "").strip() or f"{und}|{sec}|{r.get('expiry', '')}|{r.get('strike', '')}|{right}",
                uid=("CA" + (r.get("txid") or "").strip()) if r.get("txid") else "",
                gid=((r.get("uconid") if opt else r.get("conid")) or "").strip() or und,
                extra=_num(r.get("proceeds")), desc=(r.get("desc") or r.get("type") or "").strip())


SKIP_CASH = ("deposit", "withdraw", "transfer")


def _cash_kind(t: str) -> str:
    t = t.lower()
    if "dividend" in t or "in lieu" in t:
        return "dividend"
    if "withholding" in t:
        return "tax"
    if "interest" in t:
        return "interest"
    if "fee" in t or "commission" in t:
        return "fee"
    return "other"


def _cash_item(raw: dict) -> CashItem | None:
    r = _alias(raw)
    typ = (r.get("type") or "").strip()
    if not typ or any(s in typ.lower() for s in SKIP_CASH):
        return None
    t = _time(r.get("time", "")) or _time(r.get("settle", "")) or _time(r.get("report", "")) or _time(r.get("date", ""))
    amt = _num(r.get("amount"))
    if t is None or amt == 0:
        return None
    return CashItem(time=t, account=(r.get("account") or "").strip(), kind=_cash_kind(typ), type=typ,
                    symbol=(r.get("symbol") or "").strip(), gid=(r.get("conid") or "").strip() or None,
                    amount=amt * (_num(r.get("fx"), 1.0) or 1.0), desc=(r.get("desc") or "").strip(),
                    uid=(r.get("txid") or "").strip(), conid=(r.get("conid") or "").strip(), ex=_date(r.get("exdate", "")),
                    action=(r.get("action") or "").strip())


@dataclass
class Statement:
    fills: list
    marks: dict = field(default_factory=dict)           # conid -> (position, mark, multiplier, fx)
    cash: list = field(default_factory=list)            # CashItem
    skipped: Counter = field(default_factory=Counter)   # unsupported asset class -> trade rows not included
    transfers: int = 0                                  # position transfers read (issue #12; once across files)
    transfers_unreadable: int = 0                       # transfer rows without a usable Direction or date: no fill


def _end_from_rows(s: dict, own_fills: list) -> str:
    """issue #62 (the app's endOf and #47 row hull): a file without a stated period ends on its last row. An XML: its fills.
    A Flex CSV: its fills other than transfers (by time), its cash and deposit rows (the earlier of date and report date)
    and its NAV days."""
    if s.get("fmt") == "xml":
        return max((f.time.strftime("%Y%m%d") for f in own_fills), default="")
    days = [f.time.strftime("%Y%m%d") for f in own_fills if f.code != "TR"]
    for raw in _detail(s.get("cash", [])):
        r = _alias(raw)
        typ = (r.get("type") or "").lower()
        if not typ or "transfer" in typ or _num(r.get("amount")) == 0:
            continue
        t = _time(r.get("time", "")) or _time(r.get("settle", "")) or _time(r.get("report", "")) or _time(r.get("date", ""))
        if t is None:
            continue
        rep = _time(r.get("report", ""))
        days.append(min(t, rep).strftime("%Y%m%d") if rep else t.strftime("%Y%m%d"))
    for raw in s.get("nav", []):
        t = _time(_alias(raw).get("report", ""))
        if t:
            days.append(t.strftime("%Y%m%d"))
    return max(days, default="")


def load(paths) -> Statement:
    """one or more Flex statements -> fills (trades + corporate actions), marks, cash items, skipped counts.
    Rows seen in more than one file (overlapping periods) are kept once."""
    fills, cash, marks, skipped, bad = [], [], {}, Counter(), set()
    by_end = []                         # issue #62: (period end, load order, that file's marks)
    kept = Counter()                    # fills without an IBKR id (Activity Statement CSV, some bookings): identical copies
    for p in paths:                     # inside one file are real partial fills; across files they are the same fill seen
        s, n0 = read_sections(p), len(fills)   # twice, so keep as many as the file with the most (2026-11-24: overlapping CSVs
        mine = Counter()                # counted the overlap twice)
        for raw in s["trades"]:
            f = _row_to_fill(raw)
            if f:
                if not f.uid:
                    sig = (f.account, f.key, f.time, f.qty, f.price, f.code, round(f.commission, 6))
                    mine[sig] += 1
                    if mine[sig] <= kept[sig]:
                        continue
                    kept[sig] = mine[sig]
                fills.append(f)
                continue
            r = _alias(raw)
            sec = (r.get("sec") or "?").upper()
            if sec not in SUPPORTED and (r.get("level") or "EXECUTION").upper() in ("EXECUTION", "ORDER"):
                skipped[sec] += 1
        for f in (_corp_fill(r) for r in _detail(s["corp"])):
            if not f:
                continue
            if not f.uid:
                sig = (f.account, f.key, f.time, f.qty, f.code, round(f.extra, 6), f.desc)
                mine[sig] += 1
                if mine[sig] <= kept[sig]:
                    continue
                kept[sig] = mine[sig]
            fills.append(f)
        for raw in s["transfers"]:
            f = _transfer_to_fill(raw)
            if f == "unreadable":
                bad.add(tuple(sorted(raw.items())))
                continue
            if not f:
                continue
            if not f.uid:
                sig = (f.account, f.key, f.time, f.qty, f.code, f.desc)
                mine[sig] += 1
                if mine[sig] <= kept[sig]:
                    continue
                kept[sig] = mine[sig]
            fills.append(f)
        c0 = len(cash)
        cash += [c for c in (_cash_item(r) for r in _detail(s["cash"])) if c]
        mine_marks = {}
        for raw in s["open"]:
            r = _alias(raw)
            if r.get("level") and r["level"].upper() != "SUMMARY":
                continue
            if r.get("conid"):
                mine_marks[r["conid"]] = (_num(r["position"] if "position" in r else r.get("qty")), _num(r.get("mark")), _num(r.get("mult"), 1.0) or 1.0,
                                     _num(r.get("fx"), 1.0) or 1.0)
        end = s.get("end") or _end_from_rows(s, fills[n0:])
        by_end.append((end, len(by_end), mine_marks))
    # issue #62 (the app's rule, #41 decision C): open positions come from the statement whose period ends last, whatever the
    # load order; a file without a stated period ends on its last row
    for _, _, m in sorted(by_end, key=lambda x: (x[0], x[1])):
        marks.update(m)
    fills.sort(key=lambda f: f.order)
    seen, out = set(), []
    for f in fills:                     # drop fills whose IBKR id was already seen; identical partial fills without an
        if f.uid and (f.account, f.uid) in seen:       # id are real and kept
            continue
        if f.uid:
            seen.add((f.account, f.uid))
        out.append(f)
    resolve = _unify_gid(out)
    ex_of = {(c.account, c.action): c.ex for c in cash if c.action and c.ex}
    for c in cash:                      # withholding tax rows carry no ex-date: take their dividend's (same actionID)
        if c.ex is None and c.action:
            c.ex = ex_of.get((c.account, c.action))
    seen, items = set(), []
    for c in sorted(cash, key=lambda c: c.time):
        k = (c.account, c.uid) if c.uid else (c.account, c.time, c.type, c.gid, round(c.amount, 6), c.desc)
        if k in seen:
            continue
        seen.add(k)
        if c.gid:
            c.gid = resolve(c.account, c.gid)
        items.append(c)
    return Statement(out, marks, items, skipped, transfers=sum(1 for f in out if f.code == "TR"),
                     transfers_unreadable=len(bad))


def parse_flex(path) -> list[Fill]:
    return load([path]).fills


def parse_open_positions(path) -> dict:
    return load([path]).marks


def _unify_gid(fills):
    """stock rows group by their conid, options by the underlying conid; where one side lacks the id, use the id the
    other side gives for the same symbol, so a stock hedge and its options always land in the same group.
    Returns resolve(account, contract or underlying conid) -> the group id it ended up in."""
    ids = {}
    for f in fills:
        if f.gid and f.gid != f.underlying:
            ids.setdefault((f.account, f.underlying), f.gid)
    for f in fills:
        if not f.gid or f.gid == f.underlying:
            f.gid = ids.get((f.account, f.underlying), f.underlying)
    # a corporate action can give the underlying a new id while the option contract keeps its own (HON -> HON2), or
    # swap a stock for a new conid (the rows of one split / merger): such groups are one group (union-find)
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        a, b = find(a), find(b)
        if a != b:
            parent[b] = a                          # keep the earlier group as the root
    first, actions = {}, {}
    for f in sorted(fills, key=lambda f: f.time):
        g = (f.account, f.gid)
        k = (f.account, f.key)
        if k in first:
            union(first[k], g)
        else:
            first[k] = g
            find(g)
        if f.code == "CA":
            a = (f.account, f.time, f.desc)
            if a in actions:
                union(actions[a], g)
            else:
                actions[a] = g
    contract_gid = {(f.account, f.key): f.gid for f in fills}   # pre-union group of each contract
    for f in fills:
        f.gid = find((f.account, f.gid))[1]

    def resolve(account, cid):
        return find((account, contract_gid.get((account, cid), cid)))[1]
    return resolve


def parse_tws_fills(path) -> list[Fill]:
    """fills.csv as logged from TWS executions (columns time, account, symbol, sec, expiry, strike, right, side, qty,
    price, commission, con_id)."""
    out = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            sec = (r.get("sec") or "").upper()
            if sec not in SUPPORTED:
                continue
            opt = sec in ("OPT", "FOP")
            q = abs(_num(r["qty"])) * (1 if r["side"].upper().startswith("B") else -1)
            out.append(Fill(time=_time(r["time"]), account=r.get("account", ""), underlying=r["symbol"], symbol=r["symbol"],
                            sec=sec, expiry=_date(r.get("expiry", "")) if opt else None,
                            strike=_num(r.get("strike"), None) if opt else None, right=(r.get("right") or None) if opt else None,
                            qty=q, price=_num(r["price"]), mult=100.0 if opt else 1.0, commission=abs(_num(r.get("commission"))),
                            currency="USD", fx=1.0, key=r.get("con_id") or f"{r['symbol']}|{sec}|{r.get('expiry')}|{r.get('strike')}|{r.get('right')}",
                            gid=r["symbol"]))
    return sorted(out, key=lambda f: f.time)


FLEX_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
_NOT_IBKR = "not sending your token there"


def _is_ibkr(url: str) -> bool:
    """https on interactivebrokers.com or a subdomain, default port, no user or password: the Worker's IBKR_HOST rule."""
    try:
        u = urllib.parse.urlsplit(url)
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return False
    return (u.scheme == "https" and port in (None, 443) and u.username is None and u.password is None
            and (host == "interactivebrokers.com" or host.endswith(".interactivebrokers.com")))


class _IbkrOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """The token is in the query string, so a redirect would carry it along: follow redirects within IBKR only."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_ibkr(newurl):
            safe = urllib.parse.urlsplit(newurl)._replace(query="", fragment="").geturl()   # the error never holds the token
            raise urllib.error.HTTPError(safe, code, f"IBKR redirected outside interactivebrokers.com; {_NOT_IBKR}",
                                         headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_IbkrOnlyRedirect())


def fetch_flex(token: str, query_id: str, out, tries: int = 20, wait: float = 5.0) -> Path:
    """Flex Web Service: SendRequest -> reference code -> GetStatement (retries while IBKR is still generating it).
    The token is only ever sent to https://*.interactivebrokers.com, redirects included."""
    def get(url):
        if not _is_ibkr(url):
            raise RuntimeError(f"IBKR returned an unexpected statement address; {_NOT_IBKR}")
        req = urllib.request.Request(url, headers={"User-Agent": "truefill/0.1"})
        with _opener.open(req, timeout=60) as r:
            return r.read().decode("utf-8", errors="replace")
    q = urllib.parse.urlencode({"t": token, "q": query_id, "v": "3"})
    resp = ET.fromstring(get(f"{FLEX_URL}/SendRequest?{q}"))
    if resp.findtext("Status") != "Success":
        raise RuntimeError(f"Flex request failed: {resp.findtext('ErrorCode')} {resp.findtext('ErrorMessage')}")
    ref = (resp.findtext("ReferenceCode") or "").strip()
    base = (resp.findtext("Url") or "").strip() or f"{FLEX_URL}/GetStatement"
    if not ref:
        raise RuntimeError("IBKR's reply had no reference code; try again in a minute")
    if not _is_ibkr(base):
        raise RuntimeError(f"IBKR returned an unexpected statement address; {_NOT_IBKR}")
    for _ in range(tries):
        time.sleep(wait)
        body = get(f"{base}?{urllib.parse.urlencode({'t': token, 'q': ref, 'v': '3'})}")
        if "<FlexQueryResponse" in body or not body.lstrip().startswith("<"):
            Path(out).write_text(body, encoding="utf-8")
            return Path(out)
        err = ET.fromstring(body)
        if err.findtext("ErrorCode") not in ("1019", "1018"):  # 1019 = still generating, 1018 = too many requests
            raise RuntimeError(f"Flex statement failed: {err.findtext('ErrorCode')} {err.findtext('ErrorMessage')}")
    raise TimeoutError("Flex statement not ready; try again in a minute")
