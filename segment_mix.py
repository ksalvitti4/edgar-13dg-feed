#!/usr/bin/env python3
"""
Segment mix-shift screen: the "good co / bad co" setup (IDT is the model case).

A company has a shrinking or flat cash-cow segment and a smaller segment growing fast.
Consolidated revenue barely moves, so screens on total numbers miss it, but the growing
segment is taking a bigger share of the company every quarter, and its margin is often
rising as it scales.

    python segment_mix.py --cik 1005731            # one company, prints the segment table
    python segment_mix.py --cik 1005731 --json     # same, machine-readable

Environment: SEC_USER_AGENT ("Your Name your@email.com"), as for refresh_universe.py.

Data: the XBRL instance of the company's latest 10-K or 10-Q (the "_htm.xml" file EDGAR
builds from inline XBRL). Segment figures are tagged with the business-segments axis there;
the SEC's summary "companyfacts" API leaves them out, which is why this reads the filing.
One filing is enough: the segment note shows the current period and the same period a year
earlier side by side.

The flag ("Mix shift") fires when, comparing the latest year-to-date period with the same
period a year earlier:
    * the segments growing 15%+ (one or several) together are now 10%+ of segment revenue,
      and their combined share rose 3+ points,
    * a segment that was 25%+ of revenue grew 10% or less (the slower core business), and
    * total segment revenue grew 20% or less, so the shift is muted in the consolidated line,
      but fell no more than 10% (a segment gaining share in a collapsing company isn't the setup).
A growing segment that more than doubled is marked "possible acquisition" in the note.
Calibrated on IDT: its fiscal 2025 10-K fires (Fintech +28% and NRS +25% went from 19% to 23%
of revenue while Traditional Communications fell 4%, total +2%); fiscal 2026 does not.
Segment profit is reported alongside when the filing tags it (ASU 2023-07 made that the norm
from 2024-25), and a rising margin in the growing segment is called out in the note.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date

SEG_AXES = ("StatementBusinessSegmentsAxis", "SegmentsAxis")      # us-gaap, ifrs-full
REV_CONCEPTS = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "Revenue", "RevenueFromExternalCustomers"]
PROFIT_CONCEPTS = ["OperatingIncomeLoss", "SegmentReportingSegmentOperatingProfitLoss",
                   "ProfitLossFromOperatingActivities", "GrossProfit"]
PROFIT_CUSTOM = re.compile(r"segment\w*(profit|income|ebitda)|contribution(margin|profit)|"
                           r"adjustedebitda|operatingincome", re.I)
NOT_A_SEGMENT = re.compile(r"elimination|intersegment|inter-segment|corporate|reconcil|consolidat|"
                           r"unallocated|adjustment|allother|other(segments?)?member$|total|"
                           r"reportablesegment|operatingsegmentsmember$|segmentaggregation", re.I)

GROW_MIN = 0.15          # a growing segment
SHARE_MIN = 0.10         # the growing segments together are at least this share now
SHARE_GAIN_MIN = 0.03    # ... and gained at least this many points of share together
COW_SHARE_MIN = 0.25     # the cash cow was at least this share a year ago
COW_GROWTH_MAX = 0.10    # ... and grew no more than this
TOTAL_GROWTH_MAX = 0.20  # total segment revenue grew no more than this (the shift is muted)
TOTAL_GROWTH_MIN = -0.10 # ... and fell no more than this (rules out collapsing companies)
ACQ_GROWTH = 1.0         # a grower up more than this (doubled) may be an acquisition
MARGIN_UP_MIN = 0.02     # margin up this many points = "and its margin is rising"


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _pd(s):
    return date.fromisoformat(s.strip()[:10])


def parse_instance(xml_text):
    """Segment facts from an XBRL instance.

    Returns {concept: {member: {(start, end): value}}} for facts tagged with the business-
    segments axis and nothing else, except that the "operating segments" member of the
    consolidation-items axis is allowed alongside it: filings under ASU 2023-07 (2024 on)
    usually tag segment revenue and profit that way."""
    root = ET.fromstring(xml_text)
    ctx = {}
    for c in root.iter():
        if _local(c.tag) != "context":
            continue
        dims = [m for m in c.iter() if _local(m.tag) in ("explicitMember", "typedMember")]
        seg = [d for d in dims if any(d.get("dimension", "").endswith(":" + a) for a in SEG_AXES)]
        rest = [d for d in dims if d not in seg]
        if len(seg) != 1 or any(not (d.get("dimension", "").endswith(":ConsolidationItemsAxis")
                                     and (d.text or "").strip().endswith(":OperatingSegmentsMember"))
                                for d in rest):
            continue
        member = (seg[0].text or "").split(":")[-1]
        start = end = None
        for p in c.iter():
            if _local(p.tag) == "startDate":
                start = p.text.strip()
            elif _local(p.tag) == "endDate":
                end = p.text.strip()
        if start and end:
            ctx[c.get("id")] = (member, start, end)
    facts = {}
    for el in root:
        cref = el.get("contextRef")
        if cref not in ctx or el.text is None:
            continue
        try:
            val = float(el.text.strip())
        except ValueError:
            continue
        member, start, end = ctx[cref]
        facts.setdefault(_local(el.tag), {}).setdefault(member, {}).setdefault((start, end), val)
    return facts


def pretty(member):
    m = re.sub(r"(Segment)?Member$", "", member)
    m = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", m)
    return m.strip() or member


def _best_concept(facts, names, custom=None):
    """The concept covering the most (segment, period) pairs."""
    cands = [n for n in facts if n in names or (custom and custom.search(n))]
    if not cands:
        return None
    return max(cands, key=lambda n: (sum(len(v) for k, v in facts[n].items() if not NOT_A_SEGMENT.search(k)),
                                     n in names))


def _periods(series_by_member):
    """Latest (start, end) with the longest duration up to a year, and the same period a year
    earlier. Returns (current, prior) or (None, None)."""
    allp = {p for s in series_by_member.values() for p in s}
    if not allp:
        return None, None
    latest_end = max(e for _, e in allp)
    cur_opts = [(s, e) for s, e in allp if e == latest_end and (_pd(e) - _pd(s)).days <= 380]
    if not cur_opts:
        return None, None
    cur = max(cur_opts, key=lambda p: (_pd(p[1]) - _pd(p[0])).days)
    dur = (_pd(cur[1]) - _pd(cur[0])).days
    prior = [(s, e) for s, e in allp
             if abs((_pd(cur[1]) - _pd(e)).days - 365) <= 20 and abs((_pd(e) - _pd(s)).days - dur) <= 20]
    return (cur, max(prior, key=lambda p: p[1])) if prior else (cur, None)


def analyze(facts):
    """Segment table and the Mix shift verdict for one filing's segment facts.

    Returns None when the filing has fewer than two reportable segments with revenue in
    both periods. Otherwise a dict with the period, rows (per segment), totals, and
    signal (bool) + note."""
    rev_c = _best_concept(facts, REV_CONCEPTS)
    if not rev_c:
        return None
    rev = {m: s for m, s in facts[rev_c].items() if not NOT_A_SEGMENT.search(m)}
    cur, prior = _periods(rev)
    if not cur or not prior:
        return None
    rows = []
    for m, s in rev.items():
        if cur in s and prior in s and s[prior] > 0:
            rows.append({"segment": pretty(m), "member": m, "rev": s[cur], "rev_prior": s[prior]})
    seen, uniq = set(), []
    for r in sorted(rows, key=lambda r: len(r["member"])):   # one segment tagged under two names
        if (r["rev"], r["rev_prior"]) not in seen:
            seen.add((r["rev"], r["rev_prior"]))
            uniq.append(r)
    rows = uniq
    if len(rows) < 2:
        return None
    tot, tot_p = sum(r["rev"] for r in rows), sum(r["rev_prior"] for r in rows)
    prof_c = _best_concept(facts, PROFIT_CONCEPTS, PROFIT_CUSTOM)
    for r in rows:
        r["growth"] = r["rev"] / r["rev_prior"] - 1
        r["share"], r["share_prior"] = r["rev"] / tot, r["rev_prior"] / tot_p
        p = facts.get(prof_c, {}).get(r["member"], {}) if prof_c else {}
        r["profit"], r["profit_prior"] = p.get(cur), p.get(prior)
        r["margin"] = r["profit"] / r["rev"] if r["profit"] is not None and r["rev"] else None
        r["margin_prior"] = (r["profit_prior"] / r["rev_prior"]
                             if r["profit_prior"] is not None and r["rev_prior"] else None)
    rows.sort(key=lambda r: -r["rev"])
    total_growth = tot / tot_p - 1
    cows = [r for r in rows if r["growth"] <= COW_GROWTH_MAX and r["share_prior"] >= COW_SHARE_MIN]
    growers = [r for r in rows if r["growth"] >= GROW_MIN and r not in cows]
    g_share = sum(r["share"] for r in growers)
    g_gain = g_share - sum(r["share_prior"] for r in growers)
    signal = bool(growers and cows and g_share >= SHARE_MIN and g_gain >= SHARE_GAIN_MIN
                  and TOTAL_GROWTH_MIN <= total_growth <= TOTAL_GROWTH_MAX)
    months = round((_pd(cur[1]) - _pd(cur[0])).days / 30.4)
    note = None
    if signal:
        c = max(cows, key=lambda r: r["share_prior"])
        grow_txt = ", ".join(f"{r['segment']} {r['growth']:+.0%}"
                             + (" (possible acquisition)" if r["growth"] > ACQ_GROWTH else "") for r in growers)
        note = (f"mix shift ({months}M to {cur[1]}): {grow_txt} now {g_share:.0%} of revenue "
                f"(from {g_share - g_gain:.0%}); {c['segment']} {c['growth']:+.0%}; total {total_growth:+.0%}")
        for g in growers:
            if g["margin"] is not None and g["margin_prior"] is not None and \
                    (g["margin"] - g["margin_prior"] >= MARGIN_UP_MIN or g["margin_prior"] <= 0 < g["margin"]):
                note += f"; {g['segment']} margin {g['margin_prior']:.0%} -> {g['margin']:.0%}"
    return {"period": cur, "prior_period": prior, "months": months, "revenue_concept": rev_c,
            "profit_concept": prof_c, "rows": rows, "total": tot, "total_prior": tot_p,
            "total_growth": total_growth, "signal": signal, "note": note}


# ------------------------------------------------------------------ fetch ---

def latest_instance_url(get_json, cik):
    """URL of the XBRL instance for the newest 10-K / 10-Q / 20-F, plus (form, filing date)."""
    subs = get_json(f"https://data.sec.gov/submissions/CIK{str(cik).zfill(10)}.json") or {}
    r = subs.get("filings", {}).get("recent", {})
    for acc, form, d in zip(r.get("accessionNumber", []), r.get("form", []), r.get("filingDate", [])):
        if form not in ("10-K", "10-Q", "20-F", "10-K/A", "10-Q/A"):
            continue
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
        idx = get_json(base + "index.json") or {}
        names = [i["name"] for i in idx.get("directory", {}).get("item", [])]
        inst = [n for n in names if n.lower().endswith("_htm.xml")] or \
               [n for n in names if n.lower().endswith(".xml") and not re.search(
                   r"_(cal|def|lab|pre)\.xml$|filingsummary|^R\d+\.xml$", n, re.I)]
        if inst:
            return base + inst[0], form, d
        return None, form, d                   # newest periodic report has no XBRL instance
    return None, None, None


def company_mix(get_json, get_text, cik):
    """Fetch and analyze the latest periodic filing. Returns the analyze() dict (plus form and
    filed date), or a dict with only 'error'."""
    url, form, filed = latest_instance_url(get_json, cik)
    if not url:
        return {"error": f"no XBRL instance in the latest periodic report ({form or 'none found'})"}
    res = analyze(parse_instance(get_text(url)))
    if res is None:
        return {"error": f"fewer than two reportable segments with comparable revenue ({form} {filed})"}
    res.update(form=form, filed=filed, url=url)
    return res


def _session():
    import requests
    ua = os.environ.get("SEC_USER_AGENT") or sys.exit('Set SEC_USER_AGENT="Your Name you@example.com".')
    s = requests.Session()
    s.headers.update({"User-Agent": ua, "Accept-Encoding": "gzip, deflate"})

    def get_text(url):
        import time
        time.sleep(0.15)
        r = s.get(url, timeout=60)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.text

    return (lambda u: json.loads(get_text(u) or "null")), get_text


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cik", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    get_json, get_text = _session()
    res = company_mix(get_json, get_text, a.cik)
    if a.json:
        print(json.dumps(res, indent=1, default=str))
        return
    if "error" in res:
        print(res["error"])
        return
    print(f"{res['form']} filed {res['filed']}: {res['months']}M to {res['period'][1]} vs a year earlier "
          f"({res['revenue_concept']}; profit: {res['profit_concept'] or 'not tagged'})")
    for r in res["rows"]:
        m = f"  margin {r['margin_prior']:.0%} -> {r['margin']:.0%}" if r["margin"] is not None and r["margin_prior"] is not None else ""
        print(f"  {r['segment'][:34]:34} {r['rev'] / 1e6:9.1f}mm {r['growth']:+6.0%}  share "
              f"{r['share_prior']:.0%} -> {r['share']:.0%}{m}")
    print(f"  total {res['total'] / 1e6:.1f}mm {res['total_growth']:+.0%}")
    print("MIX SHIFT: " + res["note"] if res["signal"] else "no mix shift")


if __name__ == "__main__":
    main()
