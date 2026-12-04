#!/usr/bin/env python3
"""
DipStacker - swing dip-ladder alerts voor crypto naar ntfy en/of Discord.

Strategie (gebacktest op BTC, SOL, ETH, BNB, XRP, ADA, DOGE, LINK - zie backtest.py):
  KOPEN  : ladder in 4 tranches op drawdown vanaf de 52-weken top.
           BTC  -35 / -45 / -55 / -65 %   (15 / 20 / 25 / 40 % van coin-budget)
           alts -50 / -60 / -70 / -80 %   (15 / 20 / 25 / 40 %)
           Diepste tranche is het grootst: je gemiddelde aankoopprijs zakt mee.
  VERKOPEN (swing):
           TP1: 50% verkopen zodra een weekclose terug boven de ~200D SMA (30W SMA) sluit
                en je >= +20% op je gemiddelde prijs staat.
           TP2: rest verkopen op +50% boven je gemiddelde prijs. Daarna reset de ladder.
  EXTRA SIGNAAL (geen koopregel, wel 🔥-markering): prijs onder 200W SMA of MVRV < 1.
           Dat waren historisch de sterkste bodemzones.

Het script houdt een "papieren positie" bij in state.json (alsof je elke tranche koopt
op het alert-moment), zodat het weet wanneer TP1/TP2 bereikt zijn.

Gebruik:
  python dipstacker.py            # 1 check (cron / GitHub Actions)
  python dipstacker.py --loop 15  # lokaal elke 15 min
  python dipstacker.py --dry-run  # alleen printen
  python dipstacker.py --summary  # forceer dagoverzicht
  python dipstacker.py --test     # testbericht naar ntfy/Discord
"""
import argparse
import base64
import io
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
UA = {"User-Agent": "dipstacker/2.0"}
# data-api.binance.vision werkt ook vanaf US-servers (GitHub Actions); api.binance.com geeft daar soms 451
BINANCE_HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]


# ============================================================================ data
def get_klines(symbol, interval, limit):
    """Lijst van (open_time_ms, close). De laatste candle is de lopende = actuele prijs."""
    return [(t, c) for t, o, h, l, c in get_ohlc(symbol, interval, limit)]


def get_ohlc(symbol, interval, limit):
    """Lijst van (open_time_ms, open, high, low, close)."""
    last_err = None
    for host in BINANCE_HOSTS:
        try:
            r = requests.get(f"{host}/api/v3/klines",
                             params={"symbol": symbol, "interval": interval, "limit": limit},
                             headers=UA, timeout=15)
            r.raise_for_status()
            return [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4])) for k in r.json()]
        except Exception as e:
            last_err = e
    raise RuntimeError(f"klines {symbol} {interval} mislukt: {last_err}")


def get_fear_greed():
    try:
        r = requests.get("https://api.alternative.me/fng/", params={"limit": 1}, headers=UA, timeout=15)
        r.raise_for_status()
        d = r.json()["data"][0]
        return int(d["value"]), d["value_classification"]
    except Exception as e:
        print(f"[warn] Fear & Greed: {e}")
        return None, None


def get_mvrv(asset):
    """MVRV via gratis CoinMetrics community API (werkt voor o.a. btc, eth)."""
    if not asset:
        return None
    try:
        r = requests.get("https://community-api.coinmetrics.io/v4/timeseries/asset-metrics",
                         params={"assets": asset, "metrics": "CapMVRVCur", "page_size": 1,
                                 "paging_from": "end"}, headers=UA, timeout=15)
        r.raise_for_status()
        return float(r.json()["data"][-1]["CapMVRVCur"])
    except Exception as e:
        print(f"[warn] MVRV {asset}: {e}")
        return None


# ============================================================================ indicatoren
def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    g = sum(max(closes[i] - closes[i - 1], 0) for i in range(1, n + 1)) / n
    l = sum(max(closes[i - 1] - closes[i], 0) for i in range(1, n + 1)) / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def analyze(coin):
    sym = coin["symbol"]
    d = [c for _, c in get_klines(sym, "1d", 400)]
    h4 = [c for _, c in get_klines(sym, "4h", 200)]
    wk = get_ohlc(sym, "1w", 260)
    w = [k[4] for k in wk]
    price = d[-1]
    done_w = w[:-1]  # alleen afgesloten weken (zelfde als in de backtest)
    return {
        "price": price,
        "top365": max(d[-365:]),
        "chg24": (price / h4[-7] - 1) * 100 if len(h4) >= 7 else None,
        "rsi_d": rsi(d),
        "rsi_4h": rsi(h4),
        "sma200w": sma(w, 200),
        "week_close": done_w[-1] if done_w else None,
        "sma30w": sma(done_w, 30),  # ~200D SMA op weekbasis
        "mvrv": get_mvrv(coin.get("mvrv_asset")),
        "weekly": wk[-105:],
        "wsma200": [sma(w[:i + 1], 200) for i in range(len(w))][-105:],
    }


# ============================================================================ notify
def _hdr(text):
    """RFC 2047 zodat emoji/UTF-8 in ntfy-headers werken."""
    return "=?UTF-8?B?" + base64.b64encode(text.encode()).decode() + "?="


def notify(title, body, priority=3, tags=None, color=0x2ECC71, dry=False, image=None):
    print(f"\n=== {title} ===\n{body}\n" + ("[+ grafiek]\n" if image else ""))
    if dry:
        if image:
            (ROOT / "last_chart.png").write_bytes(image)
        return
    topic, hook = os.getenv("NTFY_TOPIC"), os.getenv("DISCORD_WEBHOOK")
    if topic:
        server = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        headers = {"Content-Type": "application/json", **UA}
        if os.getenv("NTFY_TOKEN"):
            headers["Authorization"] = f"Bearer {os.getenv('NTFY_TOKEN')}"
        plain = body.replace("**", "")
        try:
            if image:
                h = dict(headers)
                h.pop("Content-Type")
                h.update({"Filename": "grafiek.png", "Title": _hdr(title), "Message": _hdr(plain),
                          "Priority": str(priority), "Tags": ",".join(tags or [])})
                requests.put(f"{server}/{topic}", data=image, headers=h, timeout=30).raise_for_status()
            else:
                payload = {"topic": topic, "title": title, "message": plain, "priority": priority, "tags": tags or []}
                requests.post(server, data=json.dumps(payload).encode(), headers=headers, timeout=15).raise_for_status()
        except Exception as e:
            print(f"[error] ntfy: {e}")
    if hook:
        embed = {"title": title[:256], "description": body[:4000], "color": color}
        try:
            if image:
                embed["image"] = {"url": "attachment://grafiek.png"}
                requests.post(hook, data={"payload_json": json.dumps({"username": "DipStacker", "embeds": [embed]})},
                              files={"files[0]": ("grafiek.png", image, "image/png")}, timeout=30).raise_for_status()
            else:
                requests.post(hook, json={"username": "DipStacker", "embeds": [embed]}, timeout=15).raise_for_status()
        except Exception as e:
            print(f"[error] discord: {e}")
    if not topic and not hook:
        print("[warn] Geen NTFY_TOPIC of DISCORD_WEBHOOK ingesteld - alleen geprint.")


# ============================================================================ helpers
def fp(p):
    if p is None:
        return "?"
    return f"${p:,.0f}" if p >= 1000 else f"${p:,.2f}" if p >= 1 else f"${p:.4f}"


def fn(x, d=0):
    return "?" if x is None else f"{x:.{d}f}"


def context_lines(m, fng):
    l1 = f"Prijs {fp(m['price'])}" + (f" | 24u {m['chg24']:+.1f}%" if m["chg24"] is not None else "")
    l2 = f"RSI D {fn(m['rsi_d'])} | RSI 4h {fn(m['rsi_4h'])} | F&G {fn(fng[0])}" + (f" ({fng[1]})" if fng[1] else "")
    lv = []
    if m["sma200w"]:
        lv.append(f"200W SMA {fp(m['sma200w'])} ({(m['price'] / m['sma200w'] - 1) * 100:+.0f}%)")
    if m["mvrv"] is not None:
        lv.append(f"MVRV {m['mvrv']:.2f}")
    return [l1, l2] + ([" | ".join(lv)] if lv else [])


def strong_zone(m):
    reasons = []
    if m["sma200w"] and m["price"] < m["sma200w"]:
        reasons.append("onder 200W SMA")
    if m["mvrv"] is not None and m["mvrv"] < 1:
        reasons.append("MVRV < 1")
    return reasons


def ladder_for(coin, cfg):
    return coin.get("ladder") or cfg["ladders"][coin.get("ladder_type", "alt")]


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"coins": {}, "last_summary": None}


def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2, sort_keys=True))


def hours_since(iso):
    if not iso:
        return 1e9
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600


# ============================================================================ grafiek + uitleg
def make_chart(name, m, anchor, ladder, filled, avg=None, tp2=None, sell=None):
    """PNG: 2 jaar weekcloses, ladder-sporten, 200W SMA, gem. prijs en TP2."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except Exception:
        return None
    try:
        from matplotlib.patches import Rectangle
        from datetime import timedelta
        dates = [datetime.fromtimestamp(k[0] / 1000, timezone.utc) for k in m["weekly"]]
        fig, ax = plt.subplots(figsize=(9, 4.6), dpi=110)
        fig.patch.set_facecolor("#e7e4df")
        ax.set_facecolor("#ffffff")
        wdt = timedelta(days=4.6)
        for d, (_, o, h, l, c) in zip(dates, m["weekly"]):
            col = "#1f9d5c" if c >= o else "#d23c2a"
            ax.vlines(d, l, h, color=col, lw=0.9)
            ax.add_patch(Rectangle((mdates.date2num(d - wdt / 2), min(o, c)), mdates.date2num(d + wdt / 2) - mdates.date2num(d - wdt / 2),
                                   max(abs(c - o), c * 0.002), facecolor=col, edgecolor=col, lw=0.6))
        ax.plot([], [], color="#1f9d5c", lw=6, label="weekcandles")
        ws = [(d, v) for d, v in zip(dates, m["wsma200"][-len(dates):]) if v]
        if ws:
            ax.plot([d for d, _ in ws], [v for _, v in ws], color="#c8371e", lw=1.6, ls="--", label="200W SMA")
        for i, t in enumerate(ladder):
            lvl = anchor * (1 + t["dd"])
            hit = i in filled
            ax.axhline(lvl, color="#1f7a4d", lw=1.8 if hit else 0.9, ls="-" if hit else ":")
            ax.text(dates[0], lvl, f" {t['dd'] * 100:.0f}%  {fp(lvl)}" + ("  ✓" if hit else ""), color="#1f7a4d",
                    va="bottom", fontsize=8)
        if avg:
            ax.axhline(avg, color="#4a6fa5", lw=1.4, ls="-.", label=f"gem. prijs {fp(avg)}")
        if tp2:
            ax.axhline(tp2, color="#c99500", lw=1.8, label=f"TP2 {fp(tp2)}")
        ax.scatter([dates[-1]], [m["price"]], s=70, color="#c8371e" if not sell else "#c99500", zorder=5)
        ax.annotate(f"nu {fp(m['price'])}", (dates[-1], m["price"]), textcoords="offset points", xytext=(-8, 10),
                    ha="right", fontsize=9, fontweight="bold")
        ax.autoscale_view()
        ax.set_yscale("log")
        fmt = plt.FuncFormatter(lambda v, _: fp(v))
        ax.yaxis.set_major_formatter(fmt)
        ax.yaxis.set_minor_formatter(fmt)
        ax.tick_params(axis="y", which="minor", labelsize=8)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %y"))
        ax.grid(alpha=0.25)
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        ax.set_title(f"{name}: dip-ladder (bovenste sport = -{abs(ladder[0]['dd']) * 100:.0f}% van top {fp(anchor)})",
                     loc="left", fontsize=11, fontweight="bold")
        ax.legend(loc="upper right", fontsize=8, frameon=False)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print(f"[warn] grafiek {name}: {e}")
        return None


def why_buy(name, m, fng, dd, strong, coin, cfg):
    bt = cfg.get("backtest_notes", {}).get(name)
    r = ["**Waarom kopen?**",
         f"• {name} staat {dd * 100:.0f}% onder de 52-weken top. Volgens het plan koop je in sporten, "
         f"zodat je gemiddelde prijs meezakt als het verder daalt."]
    if m["rsi_d"] is not None and m["rsi_d"] < 30:
        r.append(f"• RSI daily {m['rsi_d']:.0f}: oversold. Alleen is dat in de backtest een muntworp, dus timing, geen reden.")
    if fng[0] is not None and fng[0] <= 25:
        r.append(f"• Fear & Greed {fng[0]}: extreme angst. Kopen als anderen in paniek verkopen deed het historisch beter dan blind DCA.")
    if strong:
        r.append(f"• 🔥 {', '.join(strong)}: historisch de sterkste bodemzone (BTC stond daarna een jaar later ~altijd in de plus).")
    if bt:
        r.append(f"• Backtest {name}: {bt}")
    r.append("**Risico:** het kan nog verder zakken; daarvoor zijn de volgende sporten. Koop met limit orders, nooit all-in.")
    return r


def why_sell(kind, gain, m):
    if kind == "tp1":
        return ["**Waarom verkopen?**",
                f"• Je staat {gain * 100:+.0f}% en de weekclose staat weer boven het 30-weeks gemiddelde (~200D): "
                "het herstel is bevestigd.",
                "• Met de helft verkopen zet je winst vast. Met de andere helft profiteer je als de rally doorloopt.",
                "**Risico:** zakt het hierna weer, dan heb je in elk geval al winst genomen."]
    return ["**Waarom verkopen?**",
            f"• {gain * 100:+.0f}% op je gemiddelde prijs: het swing-doel (TP2) is gehaald.",
            "• In de backtest was dit het moment waarop elke cyclus afgesloten werd. Daarna wacht je op de volgende dip.",
            "**Risico:** het kan verder stijgen, maar zonder positie kun je de volgende dip weer volledig stacken."]


# ============================================================================ kern
def process_coin(coin, cfg, cs, m, fng, dry, now_iso):
    name = coin.get("name", coin["symbol"])
    cur = cfg.get("currency", "€")
    budget = cfg["total_budget"] * coin["weight"] / 100
    ladder = ladder_for(coin, cfg)
    ex = cfg["exit"]
    price = m["price"]
    cyc = cs.get("cycle")

    # ---- cyclus starten
    if cyc is None:
        anchor = coin.get("anchor_price") or m["top365"]
        if price / anchor - 1 <= ladder[0]["dd"]:
            cyc = cs["cycle"] = {"anchor": anchor, "start": now_iso, "filled": [], "coins": 0.0,
                                 "cost": 0.0, "tp1": False, "warned90": False}

    if cyc:
        dd = price / cyc["anchor"] - 1
        # ---- ladder: koop-tranches
        new = [i for i, t in enumerate(ladder) if dd <= t["dd"] and i not in cyc["filled"]]
        if new:
            eur = sum(budget * ladder[i]["pct"] / 100 for i in new)
            cyc["last_alert"] = now_iso
            for i in new:
                amt = budget * ladder[i]["pct"] / 100
                cyc["coins"] += amt / price
                cyc["cost"] += amt
                cyc["filled"].append(i)
            strong = strong_zone(m)
            nums = "+".join(str(i + 1) for i in new)
            title = f"🟢 {name} KOOP tranche {nums}/{len(ladder)}" + (" 🔥" if strong else "")
            nxt = [t for i, t in enumerate(ladder) if i not in cyc["filled"]]
            body = context_lines(m, fng) + [
                "",
                f"Drawdown {dd * 100:.0f}% vanaf top {fp(cyc['anchor'])}",
                f"👉 Koop {cur}{eur:,.0f} {name} (tranche {nums}, {sum(ladder[i]['pct'] for i in new)}% van je {name}-budget)",
                f"Gem. prijs na deze koop: {fp(cyc['cost'] / cyc['coins'])} | totaal ingezet {cur}{cyc['cost']:,.0f}/{cur}{budget:,.0f}",
            ]
            if nxt:
                body.append(f"Volgende tranche: {fp(cyc['anchor'] * (1 + nxt[0]['dd']))} ({nxt[0]['dd'] * 100:.0f}%)")
            body += [""] + why_buy(name, m, fng, dd, strong, coin, cfg)
            img = make_chart(name, m, cyc["anchor"], ladder, cyc["filled"], avg=cyc["cost"] / cyc["coins"])
            notify(title, "\n".join(body), priority=4 if not strong else 5,
                   tags=["green_circle", name.lower()], color=0x2ECC71, dry=dry, image=img)

        # ---- waarschuwing bij extreme crash (LUNA-scenario)
        if dd <= -0.90 and not cyc.get("warned90"):
            notify(f"⚠️ {name} -90% vanaf top",
                   "\n".join(context_lines(m, fng) + ["", "Ladder is op. Dit is LUNA/FTT-terrein: check of het project "
                                                          "nog leeft voordat je meer bijkoopt."]),
                   priority=5, tags=["warning"], color=0xE67E22, dry=dry)
            cyc["warned90"] = True

        # ---- exits (swing)
        if cyc["coins"] > 0:
            avg = cyc["cost"] / cyc["coins"]
            gain = price / avg - 1
            reclaim = m["sma30w"] is not None and m["week_close"] is not None and m["week_close"] > m["sma30w"]
            if not cyc["tp1"] and reclaim and gain >= ex["tp1_min_gain"]:
                pct = ex["tp1_sell_pct"]
                sell_val = cyc["coins"] * pct / 100 * price
                cyc["coins"] *= 1 - pct / 100
                cyc["cost"] *= 1 - pct / 100
                cyc["tp1"] = True
                notify(f"💰 {name} TP1: verkoop {pct}%",
                       "\n".join(context_lines(m, fng) + [
                           "", f"Weekclose {fp(m['week_close'])} boven 30W SMA {fp(m['sma30w'])} en {gain * 100:+.0f}% op gem. {fp(avg)}",
                           f"👉 Verkoop {pct}% van je {name}-dippositie (~{cur}{sell_val:,.0f})",
                           f"Rest verkopen bij {fp(avg * (1 + ex['tp2_gain']))} (TP2)", ""] + why_sell("tp1", gain, m)),
                       priority=4, tags=["moneybag"], color=0xF1C40F, dry=dry,
                       image=make_chart(name, m, cyc["anchor"], ladder, cyc["filled"], avg=avg,
                                        tp2=avg * (1 + ex["tp2_gain"]), sell=True))
            elif gain >= ex["tp2_gain"]:
                notify(f"💰💰 {name} TP2: verkoop de rest",
                       "\n".join(context_lines(m, fng) + [
                           "", f"{gain * 100:+.0f}% op je gemiddelde prijs {fp(avg)}",
                           f"👉 Verkoop de rest (~{cur}{cyc['coins'] * price:,.0f}). Ladder reset voor de volgende dip.", ""]
                           + why_sell("tp2", gain, m)),
                       priority=4, tags=["moneybag"], color=0xF1C40F, dry=dry,
                       image=make_chart(name, m, cyc["anchor"], ladder, cyc["filled"], avg=avg,
                                        tp2=avg * (1 + ex["tp2_gain"]), sell=True))
                cs["cycle"] = None

    # ---- vaste prijs-targets
    hits = cs.setdefault("targets_hit", [])
    for target in coin.get("price_alerts_below", []):
        k = str(target)
        if price <= target and k not in hits:
            notify(f"🎯 {name} onder {fp(target)}", "\n".join(context_lines(m, fng)),
                   priority=4, tags=["dart"], color=0x3498DB, dry=dry)
            hits.append(k)
        elif price > target * 1.03 and k in hits:
            hits.remove(k)

    # ---- flash crash
    crash = coin.get("crash_pct_24h", cfg.get("crash_pct_24h", 10))
    if m["chg24"] is not None and m["chg24"] <= -crash and hours_since(cs.get("last_crash")) >= 12:
        notify(f"🚨 {name} {m['chg24']:.1f}% in 24u",
               "\n".join(context_lines(m, fng) + ["", "Capitulatie-candle. Niet in paniek: volg je ladder."]),
               priority=5, tags=["rotating_light"], color=0xE74C3C, dry=dry)
        cs["last_crash"] = now_iso


def summary_line(coin, cfg, cs, m):
    name = coin.get("name", coin["symbol"])
    cur = cfg.get("currency", "€")
    ladder = ladder_for(coin, cfg)
    cyc = cs.get("cycle")
    if not cyc:
        anchor = coin.get("anchor_price") or m["top365"]
        return (f"**{name}** {fp(m['price'])} | {(m['price'] / anchor - 1) * 100:+.0f}% v. top | "
                f"geen cyclus, start bij {fp(anchor * (1 + ladder[0]['dd']))}")
    avg = cyc["cost"] / cyc["coins"] if cyc["coins"] else None
    nxt = [t for i, t in enumerate(ladder) if i not in cyc["filled"]]
    s = (f"**{name}** {fp(m['price'])} | {(m['price'] / cyc['anchor'] - 1) * 100:+.0f}% v. top | "
         f"{len(cyc['filled'])}/{len(ladder)} tranches, gem {fp(avg)} ({(m['price'] / avg - 1) * 100:+.0f}%)")
    if nxt:
        s += f" | volgende {fp(cyc['anchor'] * (1 + nxt[0]['dd']))}"
    return s


SIGNALS_FILE = ROOT / "signals.json"


def write_signals(cfg, state, results, fng, now_iso):
    """Publiek overzicht voor andere bots (o.a. Koersalarm/crypto.py) en het dashboard."""
    out = {"updated": now_iso, "fear_greed": fng[0], "coins": {}}
    for name, (coin, cs, m) in results.items():
        ladder = ladder_for(coin, cfg)
        cyc = cs.get("cycle")
        anchor = cyc["anchor"] if cyc else (coin.get("anchor_price") or m["top365"])
        filled = cyc["filled"] if cyc else []
        nxt = [t for i, t in enumerate(ladder) if i not in filled]
        avg = cyc["cost"] / cyc["coins"] if cyc and cyc["coins"] else None
        out["coins"][name] = {
            "price_usd": round(m["price"], 6),
            "drawdown_pct": round((m["price"] / anchor - 1) * 100, 1),
            "ladder_active": bool(cyc),
            "tranches_filled": len(filled),
            "tranches_total": len(ladder),
            "avg_usd": round(avg, 6) if avg else None,
            "next_buy_usd": round(anchor * (1 + nxt[0]["dd"]), 6) if nxt else None,
            "tp1_done": bool(cyc and cyc.get("tp1")),
            "tp2_usd": round(avg * (1 + cfg["exit"]["tp2_gain"]), 6) if avg else None,
            "last_alert": cyc.get("last_alert") if cyc else None,
            "last_crash_alert": cs.get("last_crash"),
            "strong_zone": strong_zone(m),
        }
    SIGNALS_FILE.write_text(json.dumps(out, indent=2, sort_keys=True))


def run_once(cfg, state, dry=False, force_summary=False):
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    fng = get_fear_greed()
    results, fails = {}, 0
    for coin in cfg["coins"]:
        name = coin.get("name", coin["symbol"])
        try:
            m = analyze(coin)
        except Exception as e:
            fails += 1
            print(f"[error] {name}: {e}")
            continue
        cs = state["coins"].setdefault(name, {})
        results[name] = (coin, cs, m)
        process_coin(coin, cfg, cs, m, fng, dry, now_iso)
        print(f"{name:5} {fp(m['price']):>10}  vs top {(m['price'] / m['top365'] - 1) * 100:+5.0f}%  "
              f"RSI-D {fn(m['rsi_d']):>3}  cyclus={'ja' if cs.get('cycle') else 'nee'}")

    write_signals(cfg, state, results, fng, now_iso)

    sh = cfg.get("daily_summary_hour_utc")
    today = now.date().isoformat()
    if results and (force_summary or (sh is not None and now.hour >= sh and state.get("last_summary") != today)):
        lines = [f"Fear & Greed: {fng[0]} ({fng[1]})", ""] if fng[0] is not None else []
        lines += [summary_line(c, cfg, cs, m) for c, cs, m in results.values()]
        notify("📊 DipStacker dagoverzicht", "\n".join(lines), priority=2, tags=["bar_chart"],
               color=0x95A5A6, dry=dry)
        if not force_summary:
            state["last_summary"] = today
    return fails == len(cfg["coins"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--loop", type=float, default=0)
    a = ap.parse_args()
    cfg = yaml.safe_load(Path(a.config).read_text())
    w = sum(c["weight"] for c in cfg["coins"])
    if abs(w - 100) > 0.01:
        print(f"[warn] coin-weights tellen op tot {w}, niet 100")
    if a.test:
        notify("✅ DipStacker test", "Als je dit ziet werken je alerts.", tags=["white_check_mark"])
        return
    while True:
        state = load_state()
        all_failed = run_once(cfg, state, dry=a.dry_run, force_summary=a.summary)
        if not a.dry_run:
            save_state(state)
        if not a.loop:
            sys.exit(1 if all_failed else 0)
        time.sleep(a.loop * 60)


if __name__ == "__main__":
    main()
