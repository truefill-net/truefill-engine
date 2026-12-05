"""Self-contained HTML report (no external files; opens offline)."""
import html
import re
from collections import defaultdict
from datetime import datetime

from .journal import complete, group, summary

CSS = """
:root{--bg:#fafaf8;--card:#fff;--ink:#1d1d1b;--ink2:#5c5c58;--ink3:#8a8a85;--line:#e6e5e0;--grid:#eeede8;
--pos:#2f6fb0;--neg:#c25a1c;--accent:#2f6fb0;--chip:#f1f0ec}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#161615;--card:#1f1f1d;--ink:#ecebe6;--ink2:#b0afa8;
--ink3:#85847e;--line:#33332f;--grid:#2a2a27;--pos:#6aa6e0;--neg:#e58a4f;--accent:#6aa6e0;--chip:#2a2a27}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px 64px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:32px 0 10px}
.sub{color:var(--ink2);margin:0 0 20px}.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}.kpi b{display:block;font-size:20px;font-variant-numeric:tabular-nums}
.kpi span{color:var(--ink2);font-size:12px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th{color:var(--ink2);font-weight:600;font-size:12px;cursor:pointer;user-select:none}th:first-child,td:first-child,td.l,th.l{text-align:left}
.pos{color:var(--pos)}.neg{color:var(--neg)}.chip{display:inline-block;background:var(--chip);border-radius:6px;padding:1px 6px;margin:0 3px 0 0;font-size:11px;color:var(--ink2)}
.chip.warn{color:var(--neg)}details summary{cursor:pointer;list-style:none}details summary::-webkit-details-marker{display:none}
.fills td{font-size:12px;color:var(--ink2)}.bar{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 10px}
input,select{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font:inherit}
svg text{fill:var(--ink3);font-size:11px}.two{display:grid;grid-template-columns:1fr 1fr;gap:14px}@media(max-width:760px){.two{grid-template-columns:1fr}}
.tip{position:fixed;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 9px;font-size:12px;display:none;box-shadow:0 2px 8px #0002}
.note{color:var(--ink3);font-size:12px;margin-top:8px}
"""

JS = """
const tip=document.querySelector('.tip');
document.querySelectorAll('[data-tip]').forEach(e=>{e.addEventListener('mousemove',ev=>{tip.replaceChildren(...e.dataset.tip.split('<br>').flatMap((s,i)=>i?[document.createElement('br'),s]:[s]));tip.style.display='block';
tip.style.left=Math.min(ev.clientX+12,innerWidth-220)+'px';tip.style.top=(ev.clientY+12)+'px'});e.addEventListener('mouseleave',()=>tip.style.display='none')});
document.querySelectorAll('table.sort').forEach(t=>t.querySelectorAll('th').forEach((th,i)=>th.addEventListener('click',()=>{
const tb=t.tBodies[0],rows=[...tb.rows].filter(r=>!r.classList.contains('fills'));const asc=th.dataset.asc!=='1';th.dataset.asc=asc?'1':'0';
const v=r=>{const c=r.cells[i];const s=c.dataset.v??c.textContent;const n=parseFloat(s);return isNaN(n)?s:n};
rows.sort((a,b)=>{const x=v(a),y=v(b);return (x>y?1:x<y?-1:0)*(asc?1:-1)});rows.forEach(r=>{tb.appendChild(r);const f=document.getElementById('f-'+r.id);if(f)tb.appendChild(f)})})));
const q=document.getElementById('q'),st=document.getElementById('st'),fl=document.getElementById('fl');
function filt(){const s=q.value.toLowerCase(),a=st.value,b=fl.value;document.querySelectorAll('#camps tbody tr.c').forEach(r=>{
const ok=(!s||r.dataset.s.includes(s))&&(!a||r.dataset.st===a)&&(!b||r.dataset.fl.includes(b));r.style.display=ok?'':'none';
const f=document.getElementById('f-'+r.id);if(f&&!ok)f.style.display='none'})}
[q,st,fl].forEach(e=>e&&e.addEventListener('input',filt));
document.querySelectorAll('#camps tr.c').forEach(r=>r.addEventListener('click',()=>{const f=document.getElementById('f-'+r.id);if(f)f.style.display=f.style.display==='none'?'':'none'}));
"""


def _m(x, ccy=""):
    s = f"{abs(x):,.0f}"
    return f"{'−' if x < -0.5 else '+' if x > 0.5 else ''}{ccy}{s}"


def _cls(x):
    return "pos" if x > 0.5 else "neg" if x < -0.5 else ""


def _pf(x):
    return "∞" if x == float("inf") else f"{x:.2f}"


def _e(s):
    return html.escape(str(s))


def equity_svg(camps, ccy):
    closed = sorted(complete(camps), key=lambda c: c.end)
    if len(closed) < 2:
        return "<p class=note>Not enough closed trades for a curve.</p>"
    W, H, L, R, T, B = 760, 230, 56, 12, 12, 26
    pts, cum = [], 0.0
    for c in closed:
        cum += c.pnl
        pts.append((c.end, cum, c))
    t0, t1 = pts[0][0].timestamp(), pts[-1][0].timestamp()
    lo, hi = min(0.0, min(p[1] for p in pts)), max(0.0, max(p[1] for p in pts))
    span = (hi - lo) or 1.0
    X = lambda t: L + (t.timestamp() - t0) / ((t1 - t0) or 1) * (W - L - R)
    Y = lambda v: T + (hi - v) / span * (H - T - B)
    grid = []
    for i in range(5):
        v = lo + span * i / 4
        grid.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="var(--grid)"/>'
                    f'<text x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{_m(v)}</text>')
    grid.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(0):.1f}" y2="{Y(0):.1f}" stroke="var(--ink3)" stroke-width="1"/>')
    for d in (pts[0][0], pts[len(pts) // 2][0], pts[-1][0]):
        grid.append(f'<text x="{X(d):.1f}" y="{H - 6}" text-anchor="middle">{d:%d %b %y}</text>')
    path = "M" + " L".join(f"{X(t):.1f},{Y(v):.1f}" for t, v, _ in pts)
    dots = "".join(f'<circle cx="{X(t):.1f}" cy="{Y(v):.1f}" r="7" fill="transparent" data-tip="{_e(c.end.strftime("%d %b %Y"))}<br>'
                   f'{_e(c.underlying)} {_e(c.strategy)}: {_m(c.pnl, ccy)}<br>cumulative {_m(v, ccy)}"/>' for t, v, c in pts)
    return (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Cumulative P&L">{"".join(grid)}'
            f'<path d="{path}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round"/>{dots}</svg>')


def monthly_svg(camps, ccy):
    m = defaultdict(float)
    for c in complete(camps):
        m[c.end.strftime("%Y-%m")] += c.pnl
    if not m:
        return ""
    ks = sorted(m)
    W, H, L, T, B = 760, 200, 56, 10, 26
    lo, hi = min(0.0, min(m.values())), max(0.0, max(m.values()))
    span = (hi - lo) or 1.0
    Y = lambda v: T + (hi - v) / span * (H - T - B)
    bw = (W - L - 8) / len(ks)
    out = [f'<line x1="{L}" x2="{W - 8}" y1="{Y(0):.1f}" y2="{Y(0):.1f}" stroke="var(--ink3)"/>',
           f'<text x="{L - 6}" y="{Y(hi) + 4:.1f}" text-anchor="end">{_m(hi)}</text>',
           f'<text x="{L - 6}" y="{Y(lo) + 4:.1f}" text-anchor="end">{_m(lo)}</text>']
    for i, k in enumerate(ks):
        v = m[k]
        x = L + i * bw + 1
        y0, y1 = sorted((Y(0), Y(v)))
        col = "var(--pos)" if v >= 0 else "var(--neg)"
        out.append(f'<rect x="{x:.1f}" y="{y0:.1f}" width="{max(bw - 2, 1):.1f}" height="{max(y1 - y0, 1):.1f}" rx="2" fill="{col}" '
                   f'data-tip="{datetime.strptime(k, "%Y-%m"):%b %Y}: {_m(v, ccy)}"/>')
        if len(ks) <= 18 or i % max(1, len(ks) // 12) == 0:
            out.append(f'<text x="{x + bw / 2:.1f}" y="{H - 8}" text-anchor="middle">{datetime.strptime(k, "%Y-%m"):%b %y}</text>')
    return f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="P&L by month">{"".join(out)}</svg>'


def group_table(rows, title, ccy):
    if not rows:
        return ""
    body = "".join(f'<tr><td class=l>{_e(k)}</td><td>{s["n"]}</td><td class="{_cls(s["pnl"])}" data-v="{s["pnl"]:.2f}">{_m(s["pnl"], ccy)}</td>'
                   f'<td>{s["win"]:.0%}</td><td data-v="{s["avg"]:.2f}">{_m(s["avg"], ccy)}</td><td data-v="{s["worst"]:.2f}">{_m(s["worst"], ccy)}</td>'
                   f'<td data-v="{min(s["pf"], 1e9)}">{_pf(s["pf"])}</td></tr>'
                   for k, s in rows)
    return (f'<div class=card><table class=sort><thead><tr><th class=l>{_e(title)}</th><th>Trades</th><th>P&L</th><th>Win</th>'
            f'<th>Avg</th><th>Worst</th><th>PF</th></tr></thead><tbody>{body}</tbody></table></div>')


WARN = {"assigned", "exercised", "stock held past expiry", "opened before statement", "transferred in", "transferred out"}


def campaign_rows(camps, ccy):
    out = []
    for c in sorted(camps, key=lambda c: c.start, reverse=True):
        rid = c.id.replace(".", "_")
        chips = "".join(f'<span class="chip{" warn" if f in WARN else ""}">{_e(f)}</span>' for f in c.flags)
        if c.tag:
            chips += f'<span class=chip>#{_e(c.tag)}</span>'
        pct = f"{c.pct:+.0f}%" if c.pct is not None else ""
        end = c.end.strftime("%Y-%m-%d") if c.end else "open"
        search = f"{c.underlying} {c.strategy} {' '.join(c.flags)} {c.tag} {c.note}".lower()
        out.append(f'<tr class=c id="{_e(rid)}" data-s="{_e(search)}" data-st="{_e(c.strategy)}" data-fl="{_e("|".join(c.flags))}" style="cursor:pointer">'
                   f'<td class=l data-v="{c.start:%Y%m%d%H%M%S}">{c.start:%Y-%m-%d %H:%M}</td><td class=l>{end}</td><td class=l><b>{_e(c.underlying)}</b></td>'
                   f'<td class=l>{_e(c.strategy)}</td><td data-v="{c.entry:.2f}">{_m(c.entry, ccy) if c.entry else ""}</td>'
                   f'<td class="{_cls(c.pnl)}" data-v="{c.pnl:.2f}">{_m(c.pnl, ccy)}{"" if c.closed else " *"}</td><td data-v="{c.pct or 0:.2f}">{pct}</td>'
                   f'<td data-v="{c.days:.3f}">{c.days:.1f}</td><td>{len(c.fills)}</td><td class=l>{chips}</td></tr>')
        fl = "".join(f'<tr><td class=l>{f.time:%Y-%m-%d %H:%M:%S}</td><td class=l>{_e(f.label())}</td><td>{f.qty:+g}</td><td>{f.price:,.2f}</td>'
                     f'<td>{f.commission:,.2f}</td><td class="{_cls(f.cash)}">{_m(f.cash, ccy)}</td><td class=l>{_e({"A": "assigned", "Ex": "exercised", "Ep": "expired", "CA": f.desc or "corporate action"}.get(f.code, ""))}</td></tr>'
                     for f in c.fills)
        fl += "".join(f'<tr><td class=l>{i.time:%Y-%m-%d}</td><td class=l>{_e(i.type)}</td><td></td><td></td><td></td>'
                      f'<td class="{_cls(i.amount)}">{_m(i.amount, ccy)}</td><td class=l>{_e(i.desc)}</td></tr>' for i in c.income)
        note = f'<p class=note>{_e(c.note)}</p>' if c.note else ""
        out.append(f'<tr class=fills id="f-{_e(rid)}" style="display:none"><td colspan=10><code class=note>id {_e(c.id)}</code>{note}<table><thead><tr><th class=l>Time</th><th class=l>Contract</th>'
                   f'<th>Qty</th><th>Price</th><th>Comm.</th><th>Cash</th><th class=l></th></tr></thead><tbody>{fl}</tbody></table></td></tr>')
    return "".join(out)


def notices(camps, account_items, skipped, ccy):
    """skipped asset classes + cash items that belong to no trade (account interest and fees)."""
    out = []
    if skipped:
        out.append(f'<p class=note>⚠ Not included: {_e(", ".join(f"{n:,} {k} row" + ("" if n == 1 else "s") for k, n in skipped.most_common()))} '
                   f'(asset class not supported: forex, crypto, CFDs, bonds…).</p>')
    inc = sum(c.income_total for c in complete(camps))
    if any(c.income for c in camps):
        out.append(f'<p class=note>Dividends, withholding tax and fees tied to a security are included in the P&L of the trade that held it: '
                   f'{_m(inc, ccy)} in closed trades.</p>')
    if account_items:
        by = defaultdict(float)
        for i in account_items:
            by[i.type] += i.amount
        out.append('<p class=note>Account-level cash, not part of any trade: ' +
                   _e("; ".join(f"{k} {_m(v, ccy)}" for k, v in sorted(by.items(), key=lambda kv: kv[1]))) +
                   f' (total {_m(sum(by.values()), ccy)}).</p>')
    return "".join(out)


def render(camps, ccy="$", title="Trade journal", source="", account_items=(), skipped=None):
    ccy = re.sub(r"[<>&\"'`]", "", ccy or "")   # issue #4: the symbol goes into HTML text and attributes unescaped
    s = summary(camps)
    opens = [c for c in camps if not c.closed]
    closed = complete(camps)
    older = [c for c in camps if c.incomplete and not any(f.code == "TR" for f in c.fills)]   # issue #12: transfers apart
    moved = [c for c in camps if any(f.code == "TR" for f in c.fills)]
    period = f"{min(c.start for c in camps):%d %b %Y} – {max((c.end or c.fills[-1].time) for c in camps):%d %b %Y}" if camps else ""
    k = [("Net P&L (closed)", _m(s["pnl"], ccy), _cls(s["pnl"])), ("Trades closed", f"{s['n']:,}", ""), ("Win rate", f"{s['win']:.0%}", ""),
         ("Avg win / loss", f"{_m(s['avg_win'], ccy)} / {_m(s['avg_loss'], ccy)}", ""),
         ("Profit factor", _pf(s["pf"]), ""), ("Commissions", _m(-s["commission"], ccy), ""),
         ("Worst trade", _m(s["worst"], ccy), _cls(s["worst"])), ("Open trades", f"{len(opens)}", "")]
    kpis = "".join(f'<div class=kpi><b class="{c}">{v}</b><span>{_e(n)}</span></div>' for n, v, c in k)
    strategies = sorted({c.strategy for c in camps})
    flags = sorted({f for c in camps for f in c.flags})
    events = [c for c in closed if {"assigned", "exercised", "stock held past expiry"} & set(c.flags)]
    ev = summary(events) if events else None
    ev_txt = (f'<p class=sub>{len(events)} closed trades involved an assignment, exercise or shares held past expiry: '
              f'net <b class="{_cls(ev["pnl"])}">{_m(ev["pnl"], ccy)}</b>, worst {_m(ev["worst"], ccy)}.</p>') if ev else ""
    by_month = group(camps, lambda c: c.end.strftime("%Y-%m"))
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{_e(title)}</title><style>{CSS}</style></head><body><main>
<h1>{_e(title)}</h1><p class=sub>{_e(period)} · {len(camps)} trades from {_e(source)} · amounts in base currency{' · * = open, cash so far' if opens else ''}</p>
<div class=kpis>{kpis}</div>{notices(camps, list(account_items), skipped or {}, ccy)}
<div class=two><div><h2>Cumulative P&L (closed trades)</h2><div class=card>{equity_svg(camps, ccy)}</div></div>
<div><h2>P&L by month</h2><div class=card>{monthly_svg(camps, ccy)}</div></div></div>
<h2>By strategy</h2>{group_table(group(camps, lambda c: c.strategy), "Strategy", ccy)}
<div class=two><div><h2>By underlying</h2>{group_table(group(camps, lambda c: c.underlying)[:25], "Underlying", ccy)}</div>
<div><h2>By weekday opened</h2>{group_table(group(camps, lambda c: c.start.strftime("%A")), "Weekday", ccy)}</div></div>
<h2>Assignments &amp; leftovers</h2>{ev_txt or '<p class=sub>None in this period.</p>'}
{f'<p class=note>{len(older)} closes of positions opened before the statement period are listed below (flag "opened before statement") but left out of all stats: only their closing side is in the file ({_m(sum(c.pnl for c in older), ccy)} of closing cash). Use a longer statement period to include them.</p>' if older else ''}
{f'<p class=note>{len(moved)} trade' + ('s are' if len(moved) != 1 else ' is') + ' on positions transferred in or out of the account (flags "transferred in" / "transferred out"): listed with their cash so far but left out of all stats, because the cost or proceeds at the other broker are not in the statement.</p>' if moved else ''}
<h2>All trades</h2><div class=bar><input id=q placeholder="Search ticker, strategy, tag…" aria-label=Search>
<select id=st aria-label=Strategy><option value="">All strategies</option>{"".join(f"<option>{_e(x)}</option>" for x in strategies)}</select>
<select id=fl aria-label=Flag><option value="">Any flag</option>{"".join(f"<option>{_e(x)}</option>" for x in flags)}</select></div>
<div class=card><table class=sort id=camps><thead><tr><th class=l>Opened</th><th class=l>Closed</th><th class=l>Underlying</th><th class=l>Strategy</th>
<th>Entry prem.</th><th>P&L</th><th>% of prem.</th><th>Days</th><th>Fills</th><th class=l>Flags</th></tr></thead><tbody>{campaign_rows(camps, ccy)}</tbody></table>
<p class=note>Click a row for its fills. Entry premium = option cash at the open (+ credit, − debit). A trade = everything in one underlying from flat to flat, so hedges, assigned shares and later sales count in the same P&L.</p></div>
<h2>By month</h2>{group_table(by_month[::-1] if by_month else [], "Month", ccy)}
</main><div class=tip></div><script>{JS}</script></body></html>"""
