#!/usr/bin/env python3
"""
One-time backfill for mixshift.xml: run the segment mix-shift screen on every small
company's latest 10-Q or 10-K, instead of waiting for new filings to arrive.

Run it from the "Backfill mix shifts" workflow (Actions tab -> Run workflow). It:
  1. takes every SEC filer whose last reported public float is under MAX_MARKET_CAP
     (one bulk SEC download, so large companies are skipped without a lookup),
  2. keeps those with a ticker, and skips funds and SPACs,
  3. reads the segment note of each one's latest 10-Q / 10-K filed in the last 200 days,
  4. writes the hits to data/mix_backfill.json.
The regular feed job merges that file into mixshift.xml on its next run.

It saves progress as it goes. If it hits the time limit, run it again and it picks up
where it stopped. Companies already checked are skipped.
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import edgar_filter as F
import segment_mix

OUT = F.ROOT / "data" / "mix_backfill.json"
MAX_AGE_DAYS = 200            # only filings this recent count as "latest"
MINUTES = float(os.environ.get("BACKFILL_MINUTES") or 300)
FLOAT_FRAMES = 8              # quarters of public-float data to combine


def recent_frames(now, n=FLOAT_FRAMES):
    """CY2026Q3I-style frame names for the last n calendar quarters, newest first."""
    y, q = now.year, (now.month - 1) // 3 + 1
    out = []
    for _ in range(n):
        out.append(f"CY{y}Q{q}I")
        y, q = (y, q - 1) if q > 1 else (y - 1, 4)
    return out


def small_filers(now):
    """CIKs whose latest reported public float is above zero and under the cutoff."""
    latest = {}
    for fr in recent_frames(now):
        try:
            data = json.loads(F.sec_get(f"https://data.sec.gov/api/xbrl/frames/dei/EntityPublicFloat/USD/{fr}.json"))
        except Exception as e:  # noqa: BLE001  (a quarter not published yet)
            print(f"  {fr}: {e}")
            continue
        for x in data.get("data", []):
            if x["cik"] not in latest or x["end"] > latest[x["cik"]][1]:
                latest[x["cik"]] = (x["val"], x["end"])
    cutoff = (now - timedelta(days=550)).strftime("%Y-%m-%d")
    return {str(c).zfill(10): v for c, (v, end) in latest.items() if 0 < v <= F.MAX_CAP and end >= cutoff}


def latest_periodic(subs, now):
    """(accession, form, filing date) of the newest 10-Q / 10-K in the last MAX_AGE_DAYS."""
    r = subs.get("filings", {}).get("recent", {})
    oldest = (now - timedelta(days=MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    for acc, form, d in zip(r.get("accessionNumber", []), r.get("form", []), r.get("filingDate", [])):
        if form in ("10-Q", "10-K"):
            return (acc, form, d) if d >= oldest else None
    return None


def main():
    if not F.USER_AGENT or "@" not in F.USER_AGENT:
        raise SystemExit("Set SEC_USER_AGENT to your name and email.")
    start, now = time.time(), datetime.now(timezone.utc)
    state = json.loads(OUT.read_text()) if OUT.exists() else {}
    done, mixes = state.get("done", {}), state.get("mixes", {})

    tickers = F.load_tickers()
    floats = small_filers(now)
    todo = sorted(c for c in floats if c in tickers and c not in done)
    print(f"{len(floats)} filers under {F.fmt_cap(F.MAX_CAP)} by public float; "
          f"{len(todo)} with a ticker still to check ({len(done)} already done)")

    def save():
        OUT.write_text(json.dumps({"done": done, "mixes": mixes, "updated": now.isoformat()}, indent=1))

    checked = 0
    for cik in todo:
        if (time.time() - start) / 60 > MINUTES:
            print(f"Time limit reached after {checked} companies; run again to continue.")
            break
        checked += 1
        try:
            subs = F.submissions(cik)
            name = subs.get("name") or ""
            if F.is_fund_or_spac(cik, name):
                done[cik] = "fund"
                continue
            latest = latest_periodic(subs, now)
            if not latest:
                done[cik] = "no recent 10-Q/10-K"
                continue
            acc, form, filed = latest
            base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
            idx = json.loads(F.sec_get(base + "index.json"))
            inst = [i["name"] for i in idx.get("directory", {}).get("item", [])
                    if i["name"].lower().endswith("_htm.xml")]
            if not inst:
                done[cik] = "no XBRL instance"
                continue
            res = segment_mix.analyze(segment_mix.parse_instance(F.sec_get(base + inst[0]).decode("utf-8", "replace")))
            done[cik] = acc
            if not res or not res["signal"]:
                continue
            cap, _ = F.get_cap(cik, tickers[cik], {}, now)
            if cap is not None and (cap > F.MAX_CAP or cap < F.MIX_MIN_CAP):
                continue
            mixes[acc] = {"acc": acc, "cik": cik, "issuer": name, "ticker": tickers[cik],
                          "cap": cap if cap is not None else floats[cik], "form": form,
                          "updated": now.isoformat(), "filed": filed, "link": F.index_link(cik, acc),
                          "note": res["note"], "months": res["months"], "period_end": res["period"][1],
                          "total_growth": res["total_growth"],
                          "rows": [{k: r[k] for k in ("segment", "rev", "growth", "share", "share_prior",
                                                       "margin", "margin_prior")} for r in res["rows"]]}
            print(f"  ★ {name} ({tickers[cik]}): {res['note']}")
        except Exception as e:  # noqa: BLE001  (one bad filing never stops the run)
            print(f"  {cik}: {type(e).__name__}: {e}")
        finally:
            F._subs_cache.pop(cik, None)       # keep memory flat over thousands of companies
        if checked % 100 == 0:
            save()
            print(f"  {checked} checked, {len(mixes)} mix shifts so far")
    save()
    left = len([c for c in floats if c in tickers and c not in done])
    print(f"Done for now: {checked} checked this run, {len(mixes)} mix shifts in total, {left} left.")


if __name__ == "__main__":
    main()
