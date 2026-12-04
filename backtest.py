#!/usr/bin/env python3
"""
Backtest van de DipStacker-ladder op Binance weekdata, met dezelfde config.yaml.
  python backtest.py            # alle coins uit config.yaml
  python backtest.py -v         # plus elke cyclus apart
Let op: Binance-data begint pas in 2017 (BTC/ETH) of 2020 (SOL). Coins die naar 0 gingen
(LUNA, FTT) staan niet op Binance spot meer -> survivorship bias. Resultaten zijn dus te rooskleurig.
"""
import statistics as st
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

from dipstacker import get_klines, ladder_for

ROOT = Path(__file__).resolve().parent


def run(closes, dates, ladder, ex):
    cycles, pos = [], None
    for i, p in enumerate(closes):
        top = max(closes[max(0, i - 51):i + 1])
        s30 = sum(closes[i - 29:i + 1]) / 30 if i >= 29 else None
        if pos is None:
            if p / top - 1 > ladder[0]["dd"]:
                continue
            pos = dict(i0=i, top=top, coins=0.0, cost=0.0, filled=set(), tp1=False, realized=0.0, mdd=0.0)
        for k, t in enumerate(ladder):
            if p / pos["top"] - 1 <= t["dd"] and k not in pos["filled"]:
                pos["coins"] += t["pct"] / p
                pos["cost"] += t["pct"]
                pos["filled"].add(k)
        invested = sum(ladder[k]["pct"] for k in pos["filled"])
        avg = pos["cost"] / pos["coins"]
        gain = p / avg - 1
        pos["mdd"] = min(pos["mdd"], (pos["coins"] * p + pos["realized"]) / invested - 1)
        if not pos["tp1"] and s30 and p > s30 and gain >= ex["tp1_min_gain"]:
            sell = pos["coins"] * ex["tp1_sell_pct"] / 100
            pos["realized"] += sell * p
            pos["coins"] -= sell
            pos["cost"] *= 1 - ex["tp1_sell_pct"] / 100
            pos["tp1"] = True
        elif gain >= ex["tp2_gain"]:
            pnl = (pos["realized"] + pos["coins"] * p) / invested - 1
            cycles.append(dict(s=dates[pos["i0"]], e=dates[i], wk=i - pos["i0"], inv=invested, pnl=pnl, mdd=pos["mdd"]))
            pos = None
    if pos:
        invested = sum(ladder[k]["pct"] for k in pos["filled"])
        pos["now"] = (pos["realized"] + pos["coins"] * closes[-1]) / invested - 1
        pos["s"], pos["inv"] = dates[pos["i0"]], invested
    return cycles, pos


def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    allc = []
    for coin in cfg["coins"]:
        k = get_klines(coin["symbol"], "1w", 1000)[:-1]  # alleen afgesloten weken
        dates = [datetime.fromtimestamp(t / 1000, timezone.utc).date() for t, _ in k]
        closes = [c for _, c in k]
        cyc, op = run(closes, dates, ladder_for(coin, cfg), cfg["exit"])
        allc += cyc
        line = f"{coin['name']:5} {dates[0]}..  cycli {len(cyc):2}  winst {sum(c['pnl'] > 0 for c in cyc)}/{len(cyc)}"
        if cyc:
            line += (f"  med {st.median(c['pnl'] for c in cyc) * 100:+.0f}%  med {st.median(c['wk'] for c in cyc):.0f} wk"
                     f"  slechtste tussenstand {min(c['mdd'] for c in cyc) * 100:.0f}%")
        if op:
            line += f"\n      OPEN sinds {op['s']}: {op['inv']}% ingezet, nu {op['now'] * 100:+.0f}%"
        print(line)
        if "-v" in sys.argv:
            for c in cyc:
                print(f"      {c['s']} -> {c['e']} {c['wk']:3}w  ingezet {c['inv']:3}%  {c['pnl'] * 100:+5.0f}%  dip {c['mdd'] * 100:4.0f}%")
    if allc:
        print(f"\nTOTAAL {sum(c['pnl'] > 0 for c in allc)}/{len(allc)} cycli met winst, mediaan {st.median(c['pnl'] for c in allc) * 100:+.0f}%")


if __name__ == "__main__":
    main()
