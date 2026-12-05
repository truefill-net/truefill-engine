"""python -m truefill.tests.test_journal   (or pytest)"""
import unittest
from pathlib import Path

from truefill.journal import attach_cash, build, build_campaigns, build_legs, summary
from truefill.report import render
from truefill.sources import load, parse_flex

HERE = Path(__file__).parent


def repo_check():
    """The private repo's scan helper (tools/check.py). The public engine export has no tools/, so the two tests that
    check the app's code skip there instead of failing (tools/export_engine.py)."""
    try:
        from truefill.tools.check import sink_problems
    except ModuleNotFoundError:
        raise unittest.SkipTest("needs tools/check.py, which is not in the engine export")
    return sink_problems


def trades():
    """underlying -> its trades (IBKR combos and single legs), oldest first"""
    out = {}
    for c in build(parse_flex(HERE / "sample_flex.xml")):
        out.setdefault(c.underlying, []).append(c)
    return out


def one(cs, strategy):
    m = [c for c in cs if c.strategy == strategy]
    assert len(m) == 1, [(c.strategy, c.id) for c in cs]
    return m[0]


def close(a, b, tol=0.01):
    assert abs(a - b) < tol, (a, b)


def test_parse_skips_closed_lots_and_forex():
    f = parse_flex(HERE / "sample_flex.xml")
    assert len(f) == 40, len(f)   # 38 trade rows + 2 corporate-action rows
    assert not any(x.symbol == "EUR.USD" for x in f)


def test_combo_order_is_one_trade_and_the_hedge_is_its_own():
    cs = trades()["RSTU"]
    s = one(cs, "short straddle")
    # 2026-11-24: the put was assigned into the stock leg that also holds the delta hedge, so the straddle and that
    # stock leg are one trade; its shape still comes from the opening straddle order
    assert s.kind == "combo" and len(s.legs) == 3 and s.closed and len(cs) == 1, [(c.strategy, len(c.legs)) for c in cs]
    close(s.entry, 2200.0)
    assert {"assigned", "expired", "stock hedge"} <= set(s.flags), s.flags
    assert s.end.date().isoformat() == "2026-11-16"
    # options 2200 - 2 comm; stock -15150 + 2940 - 28420 - 40000 + 77600 - 5.70 comm
    close(s.pnl, -837.70)


def test_mnop_combo_and_assigned_shares():
    cs = trades()["MNOP"]
    s = one(cs, "short straddle")      # the shares the assignment delivered belong to the straddle (2026-11-24)
    assert len(cs) == 1 and len(s.legs) == 3 and "assigned" in s.flags, [(c.strategy, len(c.legs)) for c in cs]
    close(s.pnl, (2000 - 2.0) + (200 * 195 - 1.0 - 200 * 200))


def test_single_legs_spread_and_fx():
    c = trades()
    x = one(c["XYZ"], "long call")
    assert x.kind == "leg"
    close(x.pnl, 297.4)
    close(x.pct, 297.4 / 300 * 100)
    q = one(c["QQQ"], "put credit spread")
    assert q.kind == "combo"
    close(q.pnl, 80 - 1.3)
    close(one(c["SAP"], "long stock").pnl, (100 - 6) * 1.08)


def test_renamed_underlying_is_one_combo():
    c = one(trades()["HON"], "long calendar")   # contracts keep their conid through the ticker change
    assert c.closed and not c.incomplete
    close(c.pnl, -400 + 497)


def test_open_position_and_summary():
    cs = [c for v in trades().values() for c in v]
    msft = [c for c in cs if c.underlying == "MSFT"][0]
    assert not msft.closed and msft.mtm is None
    s = summary(cs)
    assert s["n"] == 9, s["n"]      # 13 before assignments linked (2026-11-24): KO 4 -> 2, MNOP 2 -> 1, RSTU 2 -> 1
    marked = {c.underlying: c for c in build(parse_flex(HERE / "sample_flex.xml"), marks={"6000": (10, 410.0, 1.0, 1.0)})}
    close(marked["MSFT"].pnl, -4001 + 4100)
    html = render(cs, "$", "Test", "sample_flex.xml")
    assert "RSTU" in html and "short straddle" in html


def test_zero_crossing_fill_is_split():
    """a stock fill that flips long -> short closes one leg and opens the next; cash is conserved"""
    fills = parse_flex(HERE / "sample_flex.xml")
    legs = build_legs(fills)
    close(sum(l.cash for l in legs), sum(f.cash for f in fills))
    assert len({l.id for l in legs}) == len(legs)


def full():
    st = load([HERE / "sample_flex.xml"])
    cs = build(st.fills, marks=st.marks)
    rest = attach_cash(cs, st.cash)
    out = {}
    for c in cs:
        out.setdefault(c.underlying, []).append(c)
    return st, out, rest


def test_split_closes_the_trade():
    st, c, _ = full()
    n = one(c["NVDA"], "long stock")                        # old + new shares of the split: one combo
    assert n.closed and not n.incomplete and n.kind == "combo", (n.closed, n.flags)
    assert "corporate action" in n.flags
    close(n.pnl, -10000 - 1 + 10500 - 1)


def test_dividends_fees_and_account_cash():
    st, c, rest = full()
    sap = one(c["SAP"], "long stock")
    close(sap.pnl, (100 - 6) * 1.08 + (20 - 5) * 1.08)       # dividend paid 9 days after the sale still counts
    assert "dividends" in sap.flags
    close(c["MSFT"][0].income_total, 8.30)                  # SUMMARY duplicate dropped, deposit ignored
    assert sorted(i.type for i in rest) == ["Broker Interest Received", "Dividends", "Payment In Lieu Of Dividends"], [i.type for i in rest]
    close(one(c["XYZ"], "long call").income_total, 0.0)


def test_wheel_legs_and_campaign():
    """trades: the put, the shares it delivered and the call that took them away are one trade (assignments link,
    2026-11-24); the call that expired is its own trade. The wheel tracker's flat-to-flat grouping keeps all together."""
    st, c, _ = full()
    ko = c["KO"]
    assert [(x.strategy, len(x.legs)) for x in ko] == [("short put", 3), ("short call", 1)], [(x.strategy, len(x.legs)) for x in ko]
    assert "assigned" in ko[0].flags and "expired" in ko[1].flags, (ko[0].flags, ko[1].flags)
    total = (120 - 0.70) + (80 - 0.70) + (90 - 0.70) + (6200 - 6000) + 51
    close(sum(x.pnl for x in ko), total)
    camps = build_campaigns(st.fills, marks=st.marks)
    attach_cash(camps, st.cash)
    k = [x for x in camps if x.underlying == "KO"][0]
    assert k.closed and k.strategy == "short put" and len(k.fills) == 8, (k.closed, k.strategy, len(k.fills))
    close(k.pnl, total)


def test_skipped_asset_classes_are_counted():
    st, _, _ = full()
    assert dict(st.skipped) == {"CRYPTO": 1, "CASH": 1}, st.skipped


def test_commission_rebate_is_not_a_cost():
    # IBKR's ibCommission: negative = charged, positive = rebate (abs() once counted rebates as costs)
    from truefill.sources import _row_to_fill
    base = {"assetCategory": "OPT", "symbol": "X 1C", "underlyingSymbol": "X", "multiplier": "100", "strike": "1",
            "expiry": "20260116", "putCall": "C", "dateTime": "20260105;100000", "quantity": "-1", "tradePrice": "1",
            "buySell": "SELL", "currency": "USD", "fxRateToBase": "1"}
    charged = _row_to_fill({**base, "ibCommission": "-0.65"})
    rebate = _row_to_fill({**base, "ibCommission": "0.20"})
    close(charged.commission, 0.65)
    close(rebate.commission, -0.20)
    close(rebate.cash - charged.cash, 0.85)


# ---------- hard cases (2026-11-24): reconciliation with IBKR, zero crossing, overlapping statements, rolls ----------
from datetime import datetime as _dt, date as _d

from truefill.journal import reconcile
from truefill.model import Fill


def _f(t, key, qty, price, sec="OPT", right="P", strike=50.0, comm=1.0, code="", rp=None, otime=None, und="ZZ", gid="1"):
    opt = sec == "OPT"
    return Fill(time=_dt.fromisoformat(t), account="U1", underlying=und, symbol=und, sec=sec, expiry=_d(2026, 3, 20) if opt else None,
                strike=strike if opt else None, right=right if opt else None, qty=qty, price=price, mult=100.0 if opt else 1.0,
                commission=comm, currency="USD", fx=1.0, code=code, key=key, gid=gid, otime=_dt.fromisoformat(otime or t), ibkr_pnl=rp)


def test_reconcile_assignment_matches_ibkr():
    """short put assigned, shares sold: IBKR books the premium into the share cost (option realized 0 on the A row);
    over the linked trade the sums agree, so the trade matches to the cent"""
    fs = [_f("2026-03-02T10:00", "P50", -1, 2.00, rp=0.0),                                   # +200 premium, 1 comm
          _f("2026-03-20T23:59", "P50", 1, 0.0, comm=0.0, code="A", rp=0.0),
          _f("2026-03-20T23:59", "STK", 100, 50.0, sec="STK", comm=0.0, code="A", rp=0.0),
          _f("2026-03-25T10:00", "STK", -100, 53.0, sec="STK", rp=5300 - 1 - (5000 - 200 + 1))]  # basis 4,801 incl. option comm
    cs = build(fs)
    assert len(cs) == 1 and cs[0].strategy == "short put" and "assigned" in cs[0].flags, [(c.strategy, c.flags) for c in cs]
    close(cs[0].pnl, 200 - 1 + 5300 - 5000 - 1)
    r = reconcile(cs)
    assert r["checked"] == 1 and r["matched"] == 1, r


def test_reconcile_flags_a_mismatch():
    fs = [_f("2026-03-02T10:00", "P50", -1, 2.00, rp=0.0), _f("2026-03-05T10:00", "P50", 1, 1.00, rp=50.0)]   # true: 98
    r = reconcile(build(fs))
    assert r["checked"] == 1 and r["matched"] == 0 and len(r["diffs"]) == 1, r
    close(r["diffs"][0][1], 98 - 50)


def test_zero_crossing_keeps_ibkr_figure_on_the_closing_part():
    """long 100, sell 300 (closes 100, opens short 200), buy 200: IBKR's realized sits on the closing part only"""
    fs = [_f("2026-03-02T10:00", "STK", 100, 10.0, sec="STK", comm=0.0, rp=0.0),
          _f("2026-03-03T10:00", "STK", -300, 11.0, sec="STK", comm=0.0, rp=100.0),
          _f("2026-03-04T10:00", "STK", 200, 10.5, sec="STK", comm=0.0, rp=100.0)]
    cs = build(fs)
    assert len(cs) == 2, [(c.strategy, len(c.fills)) for c in cs]
    r = reconcile(cs)
    assert r["checked"] == 2 and r["matched"] == 2, r
    close(sum(c.pnl for c in cs), 200.0)                              # cash conserved: -1000 + 3300 - 2100


def test_roll_in_two_orders_is_two_trades():
    """buy back one put and sell a later one in separate orders: two trades, nothing merged by the shared ticker"""
    fs = [_f("2026-03-02T10:00", "P50", -1, 2.0), _f("2026-03-10T10:00", "P50", 1, 1.0),
          _f("2026-03-10T10:05", "P48", -1, 1.5, strike=48.0)]
    cs = build(fs)
    assert len(cs) == 2 and all(c.kind == "leg" for c in cs), [(c.kind, c.strategy) for c in cs]
    close(sum(c.pnl for c in cs), 200 - 1 - 100 - 1 + 150 - 1)


def test_overlapping_statements_count_once():
    one_ = load([HERE / "sample_flex.xml"])
    two = load([HERE / "sample_flex.xml", HERE / "sample_flex.xml"])
    assert len(two.fills) == len(one_.fills), (len(two.fills), len(one_.fills))
    close(sum(c.pnl for c in build(two.fills, two.marks)), sum(c.pnl for c in build(one_.fills, one_.marks)))


def _fills_with_ccy(ccy):
    """the sample's fills with every currency replaced (issue #4: a crafted statement)"""
    from dataclasses import replace
    return [replace(f, currency=ccy) for f in parse_flex(HERE / "sample_flex.xml")]


def test_base_ccy_invalid_is_empty():
    """issue #4: a currency code that isn't three capital letters never becomes the symbol in the report"""
    from truefill.__main__ import base_symbol
    assert base_symbol(_fills_with_ccy("<b>X")) == ""
    assert base_symbol(_fills_with_ccy("us$")) == ""
    assert base_symbol(_fills_with_ccy("EUR")) == "€"


def test_base_ccy_no_rate1_fills_keeps_usd_default():
    """real codes but no fill at rate 1 (e.g. a GBP account trading only USD/EUR): unchanged, "$" as before"""
    from dataclasses import replace
    from truefill.__main__ import base_symbol
    assert base_symbol([replace(f, fx=0.79) for f in parse_flex(HERE / "sample_flex.xml")]) == "$"


def test_cnh_ila_pass():
    from truefill.__main__ import base_symbol
    assert base_symbol(_fills_with_ccy("CNH")) == "CNH "
    assert base_symbol(_fills_with_ccy("ILA")) == "ILA "


def test_report_escapes_symbol():
    """issue #4: even a symbol passed in by hand can't put markup into the report"""
    html = render(build(parse_flex(HERE / "sample_flex.xml")), ccy="<i data-q9>Q9 ")
    assert "<i data-q9>" not in html and "Q9" in html, "raw markup from the currency symbol reached the report"


def test_report_tooltip_is_text():
    """issue #4 (H1, Python report): the report's chart tooltip must not parse data-tip (statement text) as HTML"""
    sink_problems = repo_check()
    assert sink_problems("report.py", (HERE.parent / "report.py").read_text(encoding="utf-8")) == []


def test_report_escapes_underlying():
    """issue #4: an underlying symbol written as markup appears in the report only as text (trade ids include it)"""
    from dataclasses import replace
    fills = [replace(f, underlying="<i data-q9>q</i>") if f.underlying == "XYZ" else f for f in parse_flex(HERE / "sample_flex.xml")]
    html = render(build(fills))
    assert "<i data-q9" not in html and "&lt;i data-q9" in html


def test_sink_scan_error_names_are_fixed():
    """issue #19: error names sent from the app are fixed words in the code, never built from data, and no view
    swallows its error silently (console.error only)"""
    sink_problems = repo_check()
    head = 'const base = isCcy(b0) ? b0 : "";\n  S.ccy = base ? 1 : "";\n'   # satisfies the #4 currency rule
    ok = head + 'try { x(); } catch (e) { oops("render_equity", e, $("equity")); }\n'
    assert sink_problems("site/app.html", ok) == [], sink_problems("site/app.html", ok)
    bad_name = head + 'try { x(); } catch (e) { oops("render_" + view, e); }\n'
    assert any("oops" in p for p in sink_problems("site/app.html", bad_name))
    silent = head + 'try { x(); } catch (e) { console.error(e); }\n'
    assert any("console.error" in p for p in sink_problems("site/app.html", silent))
    real = (HERE.parent / "site" / "app.html").read_text(encoding="utf-8")
    assert sink_problems("site/app.html", real) == [], sink_problems("site/app.html", real)


def test_valid_ccy_pnl_unchanged():
    """issue #4: the codes are only checked for display; P&L never depends on them. XYZ long call: bought at 3.00,
    sold at 6.00 x 100, commission 1.30 each way -> 297.40 (same as test_single_legs_spread_and_fx)."""
    a = {c.id: round(c.pnl, 2) for c in build(parse_flex(HERE / "sample_flex.xml"))}
    b = {c.id: round(c.pnl, 2) for c in build(_fills_with_ccy("us$"))}
    assert a == b, "P&L changed with the currency code"
    close(one(trades()["XYZ"], "long call").pnl, 297.4)
def test_assignment_combo_id_is_put_leg():
    """issue #3: notes, tags and strategies are stored by trade id. When an assignment joins the put and the shares it
    delivered, the trade's id is "C:" + the put leg's id (the earliest leg), so the browser can move notes kept under
    the put's old single-leg id. Pinned here so any future id change shows up in review."""
    st, c, _ = full()
    ko = c["KO"][0]
    put = ko.legs[0]
    assert put.f.right == "P" and put.id.startswith("KO-"), put.id
    assert ko.id == "C:" + put.id, (ko.id, put.id)
    assert c["KO"][1].id == c["KO"][1].legs[0].id      # the expired call stays a single-leg trade: its id is the leg id


# issue #12: position transfers in a Flex CSV are not trades. Synthetic statements, hand-computed.
TR_TRADES = ('"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","Conid","Multiplier","DateTime","Quantity",'
             '"TradePrice","IBCommission","Buy/Sell","Open/CloseIndicator","Notes/Codes","LevelOfDetail","TradeID"\n')
TR_HEAD = ('"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","Conid","Multiplier","Date","DateTime","Quantity",'
           '"TransferPrice","Direction","Type","TransferCompany","PositionAmount","TransactionID"\n')


def _csv(text, name="t.csv"):
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / name).write_text(text, encoding="utf-8")
    return d / name


def _by(cs, und, acct=None):
    m = [c for c in cs if c.underlying == und and (acct is None or c.account == acct)]
    assert len(m) == 1, [(c.underlying, c.account, c.id) for c in cs]
    return m[0]


def test_transfer_in_then_sold_is_incomplete():                       # (a)
    p = _csv(TR_HEAD + '"U1","USD","1","STK","ZZ","4000","1","20260302","","100","55","IN","ACATS","Other","5500","T1"\n'
             + TR_TRADES + '"U1","USD","1","STK","ZZ","4000","1","20260310;100000","-100","60","-1","SELL","C","","EXECUTION","1"\n')
    st = load([p])
    assert not any(f.price == 0 and f.qty > 0 and f.code != "TR" for f in st.fills)
    cs = build(st.fills, st.marks)
    c = _by(cs, "ZZ")
    assert c.closed and c.incomplete and "transferred in" in c.flags, c.flags
    assert "opened before statement" not in c.flags
    close(c.pnl, 5999.0)
    assert summary(cs)["n"] == 0 and st.transfers == 1 and st.transfers_unreadable == 0


def test_bought_then_transferred_out():                                # (b)
    p = _csv(TR_TRADES + '"U1","USD","1","STK","YY","4100","1","20260302;100000","100","50","-1","BUY","O","","EXECUTION","1"\n'
             + TR_HEAD + '"U1","USD","1","STK","YY","4100","1","20260305","20260305;120000","-100","52","OUT","ACATS","Other","5200","T2"\n')
    cs = build(load([p]).fills)
    c = _by(cs, "YY")
    assert c.closed and c.incomplete and "transferred out" in c.flags, c.flags
    assert [l.how for l in c.legs] == ["transferred"]
    close(c.pnl, -5001.0)
    assert summary(cs)["n"] == 0


def test_internal_transfer_between_accounts():                         # (c)
    p = _csv(TR_TRADES + '"U1","USD","1","STK","WW","4200","1","20260301;100000","100","40","-1","BUY","O","","EXECUTION","1"\n'
             + TR_HEAD + '"U1","USD","1","STK","WW","4200","1","20260306","20260306;090000","-100","42","OUT","INTERNAL","","4200","T3"\n'
             + '"U2","USD","1","STK","WW","4200","1","20260306","20260306;090000","100","42","IN","INTERNAL","","4200","T4"\n'
             + TR_TRADES + '"U2","USD","1","STK","WW","4200","1","20260312;100000","-100","45","-1","SELL","C","","EXECUTION","2"\n')
    cs = build(load([p]).fills)
    a, b = _by(cs, "WW", "U1"), _by(cs, "WW", "U2")
    assert a.incomplete and b.incomplete and "transferred out" in a.flags and "transferred in" in b.flags
    close(a.pnl, -4001.0)
    close(b.pnl, 4499.0)
    s = summary(cs)
    assert s["n"] == 0 and s["pnl"] == 0


def test_price_and_commission_columns():                               # (d)
    p = _csv('"AccountId","Currency","AssetClass","Symbol","UnderlyingSymbol","Strike","Expiry","Put/Call","Multiplier","DateTime",'
             '"Quantity","Price","Commission","Buy/Sell"\n'
             '"U1","USD","OPT","AAA 260320C00040000","AAA","40","20260320","C","100","20260105;100000","1","2.00","-1","BUY"\n')
    cs = build(load([p]).fills)
    close(_by(cs, "AAA").pnl, -201.0)


def test_rows_never_leak_into_trades():                                # (e)
    p = _csv(TR_TRADES + '"U1","USD","1","STK","YY","4100","1","20260302;100000","100","50","-1","BUY","O","","EXECUTION","1"\n'
             + TR_HEAD + '"U1","USD","1","STK","ZZ","4000","1","20260302","20260302;090000","100","55","IN","ACATS","Other","5500","T1"\n'
             + TR_TRADES + '"U1","USD","1","STK","ZZ","4000","1","20260310;100000","-100","60","-1","SELL","C","","EXECUTION","2"\n'
             + '"ClientAccountID","AccountAlias","Model","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","Description","Conid",'
               '"Quantity","ReportDate","Date","Code","LevelOfDetail","Extra1","Extra2"\n'
             + '"U1","","","USD","1","STK","XX","XX COMMON","4500","100","20260315","20260315","","DETAIL","",""\n')
    st = load([p])
    assert sorted((f.underlying, f.code) for f in st.fills) == [("YY", ""), ("ZZ", ""), ("ZZ", "TR")], st.fills


def test_transfers_counted_once_across_files():                         # (f)
    text = (TR_HEAD + '"U1","USD","1","STK","ZZ","4000","1","20260302","","100","55","IN","ACATS","Other","5500","T1"\n'
            + TR_TRADES + '"U1","USD","1","STK","ZZ","4000","1","20260310;100000","-100","60","-1","SELL","C","","EXECUTION","1"\n')
    one_, two = load([_csv(text)]), load([_csv(text), _csv(text, "u.csv")])
    assert two.transfers == 1 and len(two.fills) == len(one_.fills) == 2
    close(sum(c.pnl for c in build(two.fills)), 5999.0)


def test_transfer_without_direction_is_counted_not_filled():            # (g)
    st = load([_csv(TR_HEAD + '"U1","USD","1","STK","UU","4400","1","20260304","","10","20","","ACATS","Other","200","T6"\n')])
    assert st.fills == [] and st.transfers == 0 and st.transfers_unreadable == 1


def test_transfer_out_of_an_older_position_holds_nothing():
    st = load([_csv(TR_HEAD + '"U1","USD","1","STK","VV","4300","1","20260304","","50","30","OUT","ACATS","Other","1500","T5"\n')])
    c = _by(build(st.fills), "VV")
    assert c.closed and c.incomplete and not c.held and "transferred out" in c.flags, (c.closed, c.held, c.flags)
    assert [l.how for l in c.legs] == ["transferred"]
    w = build_campaigns(st.fills)
    assert len(w) == 1 and w[0].closed and w[0].incomplete


def test_sale_larger_than_a_transferred_position_opens_nothing():
    # held before the statement: sell 30 @ 10; transfer IN 50; sell 120 @ 12 (50 transferred + 70 older shares);
    # then a real round trip: buy 70 @ 11, sell 70 @ 13. Commission 1 each. Only the round trip counts: 140 - 2 = 138.
    p = _csv(TR_TRADES + '"U1","USD","1","STK","SS","4600","1","20260301;100000","-30","10","-1","SELL","C","","EXECUTION","1"\n'
             + '"U1","USD","1","STK","SS","4600","1","20260310;100000","-120","12","-1","SELL","C","","EXECUTION","2"\n'
             + '"U1","USD","1","STK","SS","4600","1","20260320;100000","70","11","-1","BUY","O","","EXECUTION","3"\n'
             + '"U1","USD","1","STK","SS","4600","1","20260325;100000","-70","13","-1","SELL","C","","EXECUTION","4"\n'
             + TR_HEAD + '"U1","USD","1","STK","SS","4600","1","20260305","","50","11","IN","ACATS","Other","550","T7"\n')
    st = load([p])
    cs = build(st.fills)
    s = summary(cs)
    assert s["n"] == 1, [(c.id, c.incomplete, c.pnl) for c in cs]
    close(s["pnl"], 138.0)
    assert all(c.closed for c in cs) and not any(l.end is None for c in cs for l in c.legs)
    close(sum(c.pnl for c in cs), 299 + 1439 - 771 + 909)          # all cash kept: 30 @ 10 - 1, 120 @ 12 - 1, the round trip
    w = build_campaigns(st.fills)
    assert all(x.closed for x in w) and [round(x.pnl, 2) for x in w if not x.incomplete] == [138.0]


def test_transfer_out_larger_than_the_position_holds_nothing():
    # buy 100 @ 50 (-1), then the whole account moves out: OUT 150 (50 more were held before the statement)
    st = load([_csv(TR_TRADES + '"U1","USD","1","STK","RR","4700","1","20260302;100000","100","50","-1","BUY","O","","EXECUTION","1"\n'
                    + TR_HEAD + '"U1","USD","1","STK","RR","4700","1","20260306","20260306;090000","150","52","OUT","ACATS","Other","7800","T8"\n')])
    cs = build(st.fills)
    assert all(c.closed and c.incomplete for c in cs) and not any(l.end is None for c in cs for l in c.legs)
    close(sum(c.pnl for c in cs), -5001.0)
    assert sorted(l.how for c in cs for l in c.legs) == ["transferred", "transferred"]
    w = build_campaigns(st.fills)
    assert all(x.closed and x.incomplete for x in w)


def test_reversal_after_a_transfer_opens_a_real_trade():
    # (A) IN 100 AA; sell 150 @ 20 (-1) "C;O": closes the 100, opens short 50; buy 50 @ 18 (-1) closes it.
    # short 50: 50/150 x (3000 - 1) = 999.67, then -901 -> +98.67 counted; the transferred leg 1999.33 is not.
    p = _csv(TR_HEAD + '"U1","USD","1","STK","AA","5000","1","20260302","","100","19","IN","ACATS","Other","1900","T1"\n'
             + TR_TRADES + '"U1","USD","1","STK","AA","5000","1","20260310;100000","-150","20","-1","SELL","C;O","","EXECUTION","1"\n'
             + '"U1","USD","1","STK","AA","5000","1","20260320;100000","50","18","-1","BUY","C","","EXECUTION","2"\n')
    cs = build(load([p]).fills)
    s = summary(cs)
    assert s["n"] == 1 and all(c.closed for c in cs), [(c.id, c.closed, c.incomplete, round(c.pnl, 2)) for c in cs]
    close(s["pnl"], 3000 / 3 - 1 / 3 - 901)
    close(sum(c.pnl for c in cs), 2999 - 901)
    # (B) the same with a call: IN 1, sell 2 @ 3 (-1) "C;O", buy 1 @ 1 (-1): short call 299.50 - 101 = +198.50
    opt = ('"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","UnderlyingSymbol","Conid","Multiplier","Strike",'
           '"Expiry","Put/Call","DateTime","Quantity","TradePrice","IBCommission","Buy/Sell","Open/CloseIndicator","LevelOfDetail","TradeID"\n')
    k = '"U1","USD","1","OPT","BB 260619C00050000","BB","5101","100","50","20260619","C",'
    p = _csv('"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","UnderlyingSymbol","Conid","Multiplier","Strike",'
             '"Expiry","Put/Call","Date","Quantity","TransferPrice","Direction","TransferCompany","TransactionID"\n'
             + k + '"20260302","1","2","IN","Other","T2"\n'
             + opt + k + '"20260310;100000","-2","3","-1","SELL","C;O","EXECUTION","3"\n' + k + '"20260320;100000","1","1","-1","BUY","C","EXECUTION","4"\n')
    cs = build(load([p]).fills)
    s = summary(cs)
    assert s["n"] == 1 and all(c.closed for c in cs), [(c.id, c.closed, round(c.pnl, 2)) for c in cs]
    close(s["pnl"], 198.5)


def test_later_closes_of_older_shares_open_nothing():
    # (C) held before the statement: IN 50; sell 120 @ 12 (-1); sell 80 @ 12 (-1): everything closed, nothing held
    st = load([_csv(TR_HEAD + '"U1","USD","1","STK","CC","5200","1","20260305","","50","11","IN","ACATS","Other","550","T1"\n'
                    + TR_TRADES + '"U1","USD","1","STK","CC","5200","1","20260310;100000","-120","12","-1","SELL","C","","EXECUTION","1"\n'
                    + '"U1","USD","1","STK","CC","5200","1","20260312;100000","-80","12","-1","SELL","C","","EXECUTION","2"\n')])
    cs = build(st.fills)
    assert all(c.closed and c.incomplete for c in cs) and not any(l.end is None for c in cs for l in c.legs)
    close(sum(c.pnl for c in cs), 1439 + 959)
    assert all(w.closed for w in build_campaigns(st.fills))


def test_wheel_clamp_is_per_contract():
    # (D) IN 100 DD shares; sell 1 call (O), buy 2 calls (C;O), sell 1 call (C): the wheel holds only the shares
    opt = ('"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","UnderlyingSymbol","Conid","UnderlyingConid","Multiplier",'
           '"Strike","Expiry","Put/Call","DateTime","Quantity","TradePrice","IBCommission","Buy/Sell","Open/CloseIndicator","LevelOfDetail","TradeID"\n')
    k = '"U1","USD","1","OPT","DD 260619C00050000","DD","5301","5300","100","50","20260619","C",'
    st = load([_csv(TR_HEAD + '"U1","USD","1","STK","DD","5300","1","20260302","","100","45","IN","ACATS","Other","4500","T1"\n'
                    + opt + k + '"20260303;100000","-1","1","-1","SELL","O","EXECUTION","1"\n'
                    + k + '"20260310;100000","2","0.5","-1","BUY","C;O","EXECUTION","2"\n'
                    + k + '"20260320;100000","-1","1","-1","SELL","C","EXECUTION","3"\n')])
    w = build_campaigns(st.fills)
    assert len(w) == 1 and w[0].held == {"5300": 100.0}, [(x.id, x.held) for x in w]


def test_same_time_transfer_and_trade_in_two_files():
    # (E) buy 100 EE @ 50 and OUT 150 in the same second, in two files loaded in either order: -5,001, nothing held
    a = _csv(TR_TRADES + '"U1","USD","1","STK","EE","5400","1","20260310;100000","100","50","-1","BUY","O","","EXECUTION","1"\n', "a.csv")
    b = _csv(TR_HEAD + '"U1","USD","1","STK","EE","5400","1","20260310","20260310;100000","150","52","OUT","ACATS","Other","7800","T1"\n', "b.csv")
    for order in ([a, b], [b, a]):
        cs = build(load(order).fills)
        assert all(c.closed and c.incomplete for c in cs) and not any(l.end is None for c in cs for l in c.legs), order
        close(sum(c.pnl for c in cs), -5001.0)


def test_blank_transaction_id_is_no_id():
    row = '"U1","USD","1","STK","QQ","4800","1","20260304","","10","20","IN","ACATS","Other","200"," "\n'
    st = load([_csv(TR_HEAD + row + row)])
    assert st.transfers == 2 and all(f.uid == "" for f in st.fills)


def test_transfers_fixture():
    st = load([HERE / "sample_transfers.csv"])
    cs = build(st.fills, st.marks)
    # issue #63: UU (STK) and a CASH row without Direction are both unreadable, as in the app
    assert st.transfers == 10 and st.transfers_unreadable == 2, (st.transfers, st.transfers_unreadable)
    s = summary(cs)
    assert sorted(c.underlying for c in cs if c.closed and not c.incomplete) == ["AA", "DD", "DD", "SS"]
    close(s["pnl"], 138 + 98.67 + 48.5 + 48.5, tol=0.02)
    assert [c.underlying for c in cs if not c.closed] == ["DD"]          # the transferred-in shares, still held
    close(sum(c.pnl for c in cs), 5999 - 5001 - 4001 + 4499 + 0 + (299 + 1439 - 771 + 909) - 5001
          + (2999 - 901) + (1439 + 959) + 97, tol=0.02)
    assert not any(f.underlying in ("XX", "UU") for f in st.fills)


def test_flex_csv_trailer_rows_and_an_eos_ticker():
    # issue #47 (QA): header and trailer records are never data, but a data row whose second cell is the ticker EOS is
    import tempfile
    st = load([HERE / "sample_trailers.csv"])
    cs = build(st.fills, st.marks)
    assert len(st.fills) == 2, len(st.fills)
    close(sum(c.pnl for c in cs), 97.9)
    hdr = "AssetClass,Symbol,ClientAccountID,CurrencyPrimary,FXRateToBase,Conid,Multiplier,DateTime,Quantity,TradePrice,IBCommission,Buy/Sell,Open/CloseIndicator,LevelOfDetail,TradeID"
    rows = ["STK,EOS,U1,USD,1,9001,1,20260310;100000,100,2,-1.05,BUY,O,EXECUTION,E1", "STK,EOS,U1,USD,1,9001,1,20260320;100000,-100,3,-1.05,SELL,C,EXECUTION,E2",
            "STK,XYZ,U1,USD,1,9002,1,20260311;100000,100,2,-1.05,BUY,O,EXECUTION,X1", "STK,XYZ,U1,USD,1,9002,1,20260321;100000,-100,3,-1.05,SELL,C,EXECUTION,X2"]
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "eos.csv"
        f.write_text(hdr + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
        st2 = load([f])
    assert len(st2.fills) == 4, len(st2.fills)
    # Symbol then Buy/Sell: the row "EOS,SELL,…" is still data (audit of #47)
    hdr2 = "Symbol,Buy/Sell,AssetClass,ClientAccountID,CurrencyPrimary,FXRateToBase,Conid,Multiplier,DateTime,Quantity,TradePrice,IBCommission,Open/CloseIndicator,LevelOfDetail,TradeID"
    rows2 = ["EOS,BUY,STK,U1,USD,1,9001,1,20260310;100000,100,2,-1.05,O,EXECUTION,E1", "EOS,SELL,STK,U1,USD,1,9001,1,20260320;100000,-100,3,-1.05,C,EXECUTION,E2",
             "XYZ,BUY,STK,U1,USD,1,9002,1,20260311;100000,100,2,-1.05,O,EXECUTION,X1", "XYZ,SELL,STK,U1,USD,1,9002,1,20260321;100000,-100,3,-1.05,C,EXECUTION,X2"]
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "eos2.csv"
        f.write_text(hdr2 + "\n" + "\n".join(rows2) + "\n", encoding="utf-8")
        st3 = load([f])
    assert len(st3.fills) == 4, len(st3.fills)
    close(sum(c.pnl for c in build(st3.fills, st3.marks)), 195.8)


def test_assigned_put_joins_shares_transferred_out():
    # issue #33: a put sold, assigned, and its shares transferred OUT: the put joins the shares' leg (one trade,
    # incomplete, out of the stats); a put assigned and its shares sold here stays one complete trade
    st = load([HERE / "sample_assign_out.csv"])
    cs = build(st.fills, st.marks)
    zzq = [c for c in cs if c.underlying == "ZZQ"]
    assert len(zzq) == 1 and zzq[0].incomplete and len(zzq[0].legs) == 2, [(c.underlying, c.incomplete, len(c.legs)) for c in zzq]
    zzr = [c for c in cs if c.underlying == "ZZR"]
    assert len(zzr) == 1 and not zzr[0].incomplete and zzr[0].closed, [(c.underlying, c.incomplete, c.closed) for c in zzr]
    # EB (audit of #33): a call assigned against shares held before the statement, the rest of them transferred OUT: the
    # call stays its own complete trade (+100 - 1 = 99); only shares delivered here join
    eb = [c for c in cs if c.underlying == "EB" and c.legs[0].fills[0].code != "TR" and any(f.code == "" or f.code is None for f in c.fills)]
    calls = [c for c in cs if c.underlying.startswith("EB") and c.closed and not c.incomplete]
    assert len(calls) == 1 and len(calls[0].legs) == 1, [(c.underlying, c.incomplete, len(c.legs)) for c in cs if c.underlying.startswith("EB")]
    close(calls[0].pnl, 99)
    # ZZR: put +100 - 1, shares 100 @ 30 sold @ 31 (-1): 99 + 99 = 198; with EB the stats are n 2, P&L 297
    s = summary(cs)
    assert s["n"] == 2, s["n"]
    close(s["pnl"], 297)
def test_xml_transfers_are_trade_markers():
    # issue #43: Flex XML <Transfer> rows become TR fills like CSV Transfers rows (#12)
    st = load([HERE / "sample_transfers.xml"])
    assert st.transfers == 2 and st.transfers_unreadable == 1, (st.transfers, st.transfers_unreadable)
    cs = build(st.fills, st.marks)
    by = {c.underlying: c for c in cs}
    # ZZ: transferred in (date only), sold 100 @ 60 (-1): +5,999, flagged, out of the stats
    assert by["ZZ"].closed and by["ZZ"].incomplete and "transferred in" in by["ZZ"].flags, by["ZZ"].flags
    close(by["ZZ"].pnl, 5999)
    # YY: bought 100 @ 50 (-1), transferred out: closed by the transfer, -5,001, flagged, not open forever
    assert by["YY"].closed and by["YY"].incomplete and "transferred out" in by["YY"].flags, by["YY"].flags
    close(by["YY"].pnl, -5001)
    # VV: an ordinary round trip, the only trade in the stats: (22 - 20) x 100 - 2 = 198
    s = summary(cs)
    assert s["n"] == 1, s["n"]
    close(s["pnl"], 198)
def test_flex_csv_open_positions_are_read():
    # issue #52: a Flex CSV's Open Positions section has Quantity (signed) and no Position column
    st = load([HERE / "sample_open_csv.csv"])
    assert st.marks.get("3101") == (100.0, 2.5, 1.0, 1.0), st.marks
    assert st.marks.get("3102") == (-1.0, 0.25, 100.0, 1.0), st.marks
    cs = build(st.fills, st.marks)
    # stock 100 x 2.50 - 200 - 1.05 = 48.95; short call 40 - 1.05 - 25 = 13.95
    close(sum(c.pnl for c in cs), 62.9)


def test_marks_come_from_the_statement_that_ends_last():
    # issue #62 (the app's rule, #41 decision C): with overlapping statements, open positions are valued at the marks of
    # the statement whose period ends last, whatever the load order
    import tempfile
    def xml(frm, to, mark):
        return ('<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="U1" fromDate="%s" toDate="%s"><Trades>'
                '<Trade accountId="U1" currency="USD" fxRateToBase="1" assetCategory="STK" symbol="MM" conid="8800" multiplier="1"'
                ' dateTime="20260302;100000" quantity="100" tradePrice="10" ibCommission="-1" buySell="BUY" openCloseIndicator="O"'
                ' levelOfDetail="EXECUTION" tradeID="M1"/></Trades><OpenPositions><OpenPosition accountId="U1" currency="USD"'
                ' fxRateToBase="1" assetCategory="STK" symbol="MM" conid="8800" position="100" markPrice="%s" multiplier="1"'
                ' levelOfDetail="SUMMARY"/></OpenPositions></FlexStatement></FlexStatements></FlexQueryResponse>') % (frm, to, mark)
    with tempfile.TemporaryDirectory() as d:
        march, april = Path(d) / "march.xml", Path(d) / "april.xml"
        march.write_text(xml("20260301", "20260331", 12), encoding="utf-8")
        april.write_text(xml("20260301", "20260430", 15), encoding="utf-8")
        a, b = load([march, april]), load([april, march])
    assert a.marks["8800"][1] == 15 and b.marks["8800"][1] == 15, (a.marks, b.marks)
    # the open trade: 100 x 15 - 1,000 - 1 = 499, in either order
    close(sum(c.pnl for c in build(b.fills, b.marks)), 499)


def test_marks_period_end_fallback_matches_the_app():
    # audit of #62: a file without a stated period end ends where the app says it does (its row hull for a header-less CSV;
    # its fills for an XML without toDate); a period end that isn't a real date, or a BOF ending before it starts, is ignored
    import tempfile
    TR = '"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","Conid","Multiplier","DateTime","Quantity","TradePrice","IBCommission","Buy/Sell","Open/CloseIndicator","LevelOfDetail","TradeID"\n'
    TROW = '"U1","USD","1","STK","MM","8800","1","20260310;100000","100","10","-1","BUY","O","EXECUTION","M1"\n'
    OP = lambda m: '"ClientAccountID","AssetClass","Symbol","Conid","Multiplier","Position","MarkPrice","LevelOfDetail"\n"U1","STK","MM","8800","1","100","%s","SUMMARY"\n' % m
    def xml(to, mark, extra=''):
        return ('<FlexQueryResponse><FlexStatements count="1"><FlexStatement accountId="U1" fromDate="20260301" toDate="%s"><Trades>'
                '<Trade accountId="U1" currency="USD" fxRateToBase="1" assetCategory="STK" symbol="MM" conid="8800" multiplier="1"'
                ' dateTime="20260310;100000" quantity="100" tradePrice="10" ibCommission="-1" buySell="BUY" openCloseIndicator="O"'
                ' levelOfDetail="EXECUTION" tradeID="M1"/></Trades>%s<OpenPositions><OpenPosition accountId="U1" currency="USD"'
                ' fxRateToBase="1" assetCategory="STK" symbol="MM" conid="8800" position="100" markPrice="%s" multiplier="1"'
                ' levelOfDetail="SUMMARY"/></OpenPositions></FlexStatement></FlexStatements></FlexQueryResponse>') % (to, extra, mark)
    CASH = '"ClientAccountID","CurrencyPrimary","FXRateToBase","Type","Amount","DateTime","ReportDate","TransactionID","LevelOfDetail"\n'
    cases = [
        # (other file, then the file under test, the mark that must win)
        ("deposit on 04-10 in a CSV without BOF", TR + TROW + CASH + '"U1","USD","1","Deposits/Withdrawals","1000","20260410;090000","20260410","D1","DETAIL"\n' + OP(24), "csv", 24),
        ("NAV row on 04-25 in a CSV without BOF", TR + TROW + '"ClientAccountID","ReportDate","Total"\n"U1","20260425","100000"\n' + OP(26), "csv", 26),
        ("a Transfers row on 04-20 is not the end of a CSV", TR + TROW + '"ClientAccountID","CurrencyPrimary","FXRateToBase","AssetClass","Symbol","Conid","Multiplier","Date","DateTime","Quantity","TransferPrice","Direction","Type","TransferCompany","PositionAmount","TransactionID"\n"U1","USD","1","STK","ZZ","9900","1","20260420","","10","5","IN","ACATS","X","50","T1"\n' + OP(25), "csv", 12),
        ("an XML without toDate ends on its fills, not a later dividend", xml('', 17, '<CashTransactions><CashTransaction accountId="U1" currency="USD" fxRateToBase="1" type="Dividends" amount="5" dateTime="20260415;090000" reportDate="20260415" transactionID="V1" levelOfDetail="DETAIL" description="d"/></CashTransactions>'), "xml", 12),
        ("a 6-digit toDate is not a date", xml('260430', 22), "xml", 12),
        ("a BOF ending before it starts is ignored", '"BOF","U1","TrueFill","2","20260430","20260401","20260501;083000","100","100"\n' + TR + TROW + OP(27) + '"EOF"\n', "csv", 12),
    ]
    with tempfile.TemporaryDirectory() as d:
        other = Path(d) / "march.xml"
        other.write_text(xml('20260331', 12), encoding='utf-8')
        for name, text, ext, want in cases:
            f = Path(d) / ("case." + ext)
            f.write_text(text, encoding='utf-8')
            for order in ([other, f], [f, other]):
                got = load(order).marks["8800"][1]
                assert got == want, (name, [p.name for p in order], got, want)


# ------------------------------------------------- fetch: the Flex token goes to IBKR only (docs/specifications/2026-12-05-flex-fetch-ibkr-host-only.md)
class _FakeOpener:
    """Stands in for the network: answers SendRequest with `send`, then every poll with `poll`; records each URL."""
    def __init__(self, send, poll="<FlexQueryResponse><FlexStatements/></FlexQueryResponse>"):
        self.send, self.poll, self.urls = send, poll, []

    def open(self, req, timeout=None):
        import io
        url = req.full_url if hasattr(req, "full_url") else req
        self.urls.append(url)
        body = self.send if "SendRequest" in url else self.poll
        return io.BytesIO(body.encode())


def _send_reply(url=None, ref="1234567890"):
    u = f"<Url>{url}</Url>" if url is not None else ""
    return f"<FlexStatementResponse><Status>Success</Status><ReferenceCode>{ref}</ReferenceCode>{u}</FlexStatementResponse>"


def _fetch_with(opener):
    import tempfile
    from truefill import sources
    saved = sources._opener
    sources._opener = opener
    try:
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "s.xml"
            sources.fetch_flex("TOKEN123", "999", out, tries=2, wait=0)
            return out.read_text(encoding="utf-8")
    finally:
        sources._opener = saved


def test_fetch_polls_the_ibkr_url_and_saves_the_statement():
    o = _FakeOpener(_send_reply("https://gdcdyn.interactivebrokers.com/Universal/servlet/FlexStatementService.GetStatement"))
    assert "<FlexQueryResponse" in _fetch_with(o)
    assert len(o.urls) == 2 and o.urls[1].startswith("https://gdcdyn.interactivebrokers.com/"), o.urls


def test_fetch_without_url_falls_back_to_the_fixed_ibkr_address():
    from truefill.sources import FLEX_URL
    o = _FakeOpener(_send_reply(None))
    _fetch_with(o)
    assert o.urls[1].startswith(FLEX_URL + "/GetStatement?"), o.urls


def test_fetch_refuses_a_poll_url_outside_ibkr_before_sending_the_token():
    for bad in ["http://gdcdyn.interactivebrokers.com/GetStatement", "https://evil.example/GetStatement",
                "https://interactivebrokers.com.evil.example/x", "https://evilinteractivebrokers.com/x",
                "https://:@gdcdyn.interactivebrokers.com/x", "https://gdcdyn.interactivebrokers.com:8443/x",
                "ftp://interactivebrokers.com/x", "//evil.example/x", "not a url"]:
        o = _FakeOpener(_send_reply(bad))
        try:
            _fetch_with(o)
        except RuntimeError as e:
            assert "not sending your token" in str(e), (bad, e)
        else:
            raise AssertionError(f"accepted {bad!r}")
        assert len(o.urls) == 1, (bad, o.urls)          # only SendRequest went out


def test_fetch_refuses_an_empty_reference_code():
    o = _FakeOpener(_send_reply("https://gdcdyn.interactivebrokers.com/x", ref=""))
    try:
        _fetch_with(o)
    except RuntimeError:
        pass
    else:
        raise AssertionError("accepted an empty reference code")
    assert len(o.urls) == 1, o.urls


def test_fetch_refuses_a_redirect_outside_ibkr():
    import urllib.error
    import urllib.request
    from truefill import sources
    from truefill.sources import _IbkrOnlyRedirect
    assert any(isinstance(x, _IbkrOnlyRedirect) for x in sources._opener.handlers)        # the real opener uses it
    assert not any(type(x) is urllib.request.HTTPRedirectHandler for x in sources._opener.handlers)
    h = _IbkrOnlyRedirect()
    req = urllib.request.Request("https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/SendRequest?t=TOKEN123")
    ok = h.redirect_request(req, None, 302, "Found", {}, "https://gdcdyn.interactivebrokers.com/x?t=TOKEN123")
    assert ok is not None and ok.full_url.startswith("https://gdcdyn.interactivebrokers.com/")
    for bad in ["https://evil.example/x?t=TOKEN123", "http://ndcdyn.interactivebrokers.com/x?t=TOKEN123"]:
        try:
            h.redirect_request(req, None, 302, "Found", {}, bad)
        except urllib.error.HTTPError as e:
            assert "not sending your token" in str(e.reason), e
            assert "TOKEN123" not in e.url and "TOKEN123" not in str(e.filename), e.url
        else:
            raise AssertionError(f"followed a redirect to {bad!r}")


if __name__ == "__main__":
    for n, fn in list(globals().items()):
        if n.startswith("test_"):
            try:
                fn()
                print("ok", n)
            except unittest.SkipTest as e:
                print("skip", n, f"({e})")
