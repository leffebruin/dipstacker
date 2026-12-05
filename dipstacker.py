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
HELIUM_MINTS = {  # Solana mints -> (naam, decimalen)
    "hntyVP6YFm1Hg25TN9WGLqM12b8TQmcknKrdu1oxWux": ("HNT", 8),
    "iotEVVZLEywoTn1QdwNPddxPWszn3zFhEot3MfL9fns": ("IOT", 6),
    "mb1eu7TzEc71KxDpsmsKoucSSuuoGLv1drys1oP2jh6": ("MOBILE", 6),
}


def get_helium(wallet):
    """Hotspots + tokensaldo via de gratis Helium Hotspot API (entities.nft.helium.io)."""
    if not wallet:
        return None
    try:
        r = requests.get(f"https://entities.nft.helium.io/v2/wallet/{wallet}", headers=UA, timeout=20)
        r.raise_for_status()
        j = r.json()
    except Exception as e:
        print(f"[warn] Helium: {e}")
        return None
    spots = []
    for h in j.get("hotspots", []):
        iot = (h.get("hotspot_infos") or {}).get("iot") or {}
        spots.append({"name": h.get("name", "?"), "active": iot.get("is_active"), "city": iot.get("city")})
    bal = {}
    for b in j.get("balances", []):
        if b.get("mint") in HELIUM_MINTS:
            sym, dec = HELIUM_MINTS[b["mint"]]
            raw = str(b.get("balance", "0"))
            bal[sym] = float(raw) if "." in raw else int(raw) / 10 ** dec
    price = None
    try:
        r = requests.get("https://api.coingecko.com/api/v3/simple/price",
                         params={"ids": "helium", "vs_currencies": "eur"}, headers=UA, timeout=15)
        price = r.json()["helium"]["eur"]
    except Exception:
        pass
    return {"hotspots": spots, "balances": bal, "hnt_eur": price}


def helium_lines(h, cur="€"):
    if not h:
        return []
    act = sum(1 for x in h["hotspots"] if x["active"])
    out = [f"📡 Helium: {len(h['hotspots'])} hotspot(s), {act} actief (beloning < 30 dagen)"]
    for x in h["hotspots"][:3]:
        out.append(f"   {'🟢' if x['active'] else '⚪'} {x['name']}" + (f" ({x['city']})" if x.get("city") else ""))
    hnt = h["balances"].get("HNT")
    if hnt is not None:
        val = f" ≈ {cur}{hnt * h['hnt_eur']:,.2f}" if h.get("hnt_eur") else ""
        out.append(f"   Saldo {hnt:,.2f} HNT{val}")
    return out


# ============================================================================ overzichtsgrafiek
def overview_chart(results, cfg):
    """Eén PNG met alle coins naast elkaar: weekcandles (1 jaar), ladder-sporten, gem. prijs, TP2."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
        from matplotlib.patches import Rectangle
        from datetime import timedelta
    except Exception:
        return None
    try:
        items = list(results.items())
        n = len(items)
        fig, axes = plt.subplots(1, n, figsize=(4.2 * n, 4.2), dpi=105, squeeze=False)
        fig.patch.set_facecolor("#e7e4df")
        for ax, (name, (coin, cs, m)) in zip(axes[0], items):
            ladder = ladder_for(coin, cfg)
            cyc = cs.get("cycle")
            anchor = cyc["anchor"] if cyc else (coin.get("anchor_price") or m["top365"])
            filled = cyc["filled"] if cyc else []
            avg = cyc["cost"] / cyc["coins"] if cyc and cyc["coins"] else None
            wk = m["weekly"][-53:]
            dates = [datetime.fromtimestamp(k[0] / 1000, timezone.utc) for k in wk]
            ax.set_facecolor("#ffffff")
            half = timedelta(days=2.4)
            for d, (_, o, h, l, c) in zip(dates, wk):
                col = "#1f9d5c" if c >= o else "#d23c2a"
                ax.vlines(d, l, h, color=col, lw=0.8)
                x0, x1 = mdates.date2num(d - half), mdates.date2num(d + half)
                ax.add_patch(Rectangle((x0, min(o, c)), x1 - x0, max(abs(c - o), c * 0.003), color=col, lw=0))
            for i, t in enumerate(ladder):
                lvl = anchor * (1 + t["dd"])
                hit = i in filled
                ax.axhline(lvl, color="#1f7a4d", lw=1.6 if hit else 0.8, ls="-" if hit else ":")
                ax.text(dates[0], lvl, f"{t['dd'] * 100:.0f}%{' ✓' if hit else ''}", color="#1f7a4d", fontsize=7, va="bottom")
            if avg:
                ax.axhline(avg, color="#4a6fa5", lw=1.2, ls="-.")
                ax.axhline(avg * (1 + cfg["exit"]["tp2_gain"]), color="#c99500", lw=1.4)
            ax.scatter([dates[-1]], [m["price"]], s=40, color="#14110f", zorder=5)
            ax.autoscale_view()
            ax.set_yscale("log")
            fmt = plt.FuncFormatter(lambda v, _: fp(v))
            ax.yaxis.set_major_formatter(fmt)
            ax.yaxis.set_minor_formatter(fmt)
            ax.tick_params(axis="y", which="both", labelsize=7)
            ax.tick_params(axis="x", labelsize=7)
            ax.xaxis.set_major_locator(mdates.MonthLocator(interval=3))
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
            ax.grid(alpha=0.2)
            for sp in ("top", "right"):
                ax.spines[sp].set_visible(False)
            status = f"{len(filled)}/{len(ladder)} gekocht" if cyc else "geen dip"
            ax.set_title(f"{name} {fp(m['price'])}  ·  {(m['price'] / anchor - 1) * 100:.0f}%  ·  {status}",
                         loc="left", fontsize=10, fontweight="bold")
        fig.text(0.01, 0.01, "groen = koop-sporten (✓ gekocht)   blauw = gem. prijs   goud = TP2   ● = nu",
                 fontsize=8, color="#555")
        fig.tight_layout(rect=(0, 0.04, 1, 1))
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print(f"[warn] overzichtsgrafiek: {e}")
        return None


# ============================================================================ alerts verzamelen
EVENTS = []  # alles van één run komt in één bericht


def event(coin, kind, emoji, head, info, why=None, prio=3):
    EVENTS.append({"coin": coin, "kind": kind, "emoji": emoji, "head": head, "info": info, "why": why, "prio": prio})


def why_buy_short(name, m, fng, strong, cfg):
    r = []
    if strong:
        r.append("🔥 " + " + ".join(strong))
    if fng[0] is not None and fng[0] <= 25:
        r.append(f"extreme angst (F&G {fng[0]})")
    if m["rsi_d"] is not None and m["rsi_d"] < 30:
        r.append(f"oversold (RSI {m['rsi_d']:.0f})")
    bt = cfg.get("backtest_notes", {}).get(name)
    if bt:
        r.append(f"backtest: {bt}")
    return " · ".join(r) or "ladder-niveau geraakt"


# ============================================================================ echte aankopen, paper, funding
CTX = {"eurusd": 1.08, "dry": False, "funding": {}}
BUYS_FILE = ROOT / "aankopen.csv"
ALPACA = "https://paper-api.alpaca.markets"


def sell_part(cyc, pct):
    cyc["coins"] *= 1 - pct / 100
    cyc["cost"] *= 1 - pct / 100


def get_eurusd():
    try:
        return get_klines("EURUSDT", "1h", 2)[-1][1]
    except Exception:
        return CTX["eurusd"]


def real_positions():
    """aankopen.csv: datum,coin,actie,eur,prijs_eur  (actie = koop of verkoop; prijs in euro per coin)."""
    out = {}
    if not BUYS_FILE.exists():
        return out
    import csv
    for r in csv.DictReader(BUYS_FILE.open()):
        try:
            c, eur, pr = r["coin"].strip().upper(), float(r["eur"]), float(r["prijs_eur"])
        except (KeyError, ValueError, AttributeError):
            continue
        p = out.setdefault(c, {"coins": 0.0, "cost": 0.0, "n": 0})
        if r.get("actie", "koop").strip().lower().startswith("verk"):
            q = eur / pr
            frac = min(1.0, q / p["coins"]) if p["coins"] else 0
            p["cost"] *= 1 - frac
            p["coins"] -= q
        else:
            p["coins"] += eur / pr
            p["cost"] += eur
            p["n"] += 1
    return out


def real_line(name, m, cur="€"):
    p = CTX.get("real", {}).get(name)
    if not p or p["coins"] <= 0:
        return None
    px = m["price"] / CTX["eurusd"]
    val = p["coins"] * px
    avg = p["cost"] / p["coins"]
    return f"jij: {cur}{p['cost']:,.0f} in, gem. {cur}{avg:,.2f}, nu {cur}{val:,.0f} ({(val / p['cost'] - 1) * 100:+.0f}%)"


def paper(coin, action, value):
    """Zelfde ladder met nep-geld op Alpaca paper (alleen als ALPACA_KEY_ID/SECRET zijn ingesteld)."""
    kid, sec = os.getenv("ALPACA_KEY_ID"), os.getenv("ALPACA_SECRET_KEY")
    if not kid or not sec or CTX["dry"]:
        return
    h = {"APCA-API-KEY-ID": kid, "APCA-API-SECRET-KEY": sec}
    sym = coin.get("name", coin["symbol"].replace("USDT", ""))
    try:
        if action == "buy":
            usd = round(value * CTX["eurusd"], 2)
            requests.post(f"{ALPACA}/v2/orders", headers=h, timeout=15,
                          json={"symbol": f"{sym}/USD", "notional": str(usd), "side": "buy",
                                "type": "market", "time_in_force": "gtc"}).raise_for_status()
        else:
            requests.delete(f"{ALPACA}/v2/positions/{sym}USD", headers=h, timeout=15,
                            params={"percentage": str(value)}).raise_for_status()
        print(f"[paper] {action} {sym} {value}")
    except Exception as e:
        print(f"[warn] paper {sym}: {e}")


def paper_positions():
    kid, sec = os.getenv("ALPACA_KEY_ID"), os.getenv("ALPACA_SECRET_KEY")
    if not kid or not sec:
        return None
    try:
        r = requests.get(f"{ALPACA}/v2/positions", headers={"APCA-API-KEY-ID": kid, "APCA-API-SECRET-KEY": sec}, timeout=15)
        r.raise_for_status()
        return [x for x in r.json() if x.get("asset_class") == "crypto"]
    except Exception as e:
        print(f"[warn] paper posities: {e}")
        return None


def get_funding():
    """Funding rates (per uur) van Hyperliquid perps -> % per jaar. Info, niet gebacktest."""
    try:
        r = requests.post("https://api.hyperliquid.xyz/info", json={"type": "metaAndAssetCtxs"}, headers=UA, timeout=15)
        meta, ctxs = r.json()
        return {u["name"]: float(c["funding"]) * 24 * 365 * 100 for u, c in zip(meta["universe"], ctxs)}
    except Exception as e:
        print(f"[warn] funding: {e}")
        return {}


def funding_txt(name):
    f = CTX["funding"].get(name)
    if f is None:
        return None
    if f < -10:
        return f"funding {f:+.0f}%/jr: shorts betalen, veel paniek-shorts (vaak rond bodems, niet gebacktest)"
    if f > 30:
        return f"funding {f:+.0f}%/jr: veel hefboom-longs, oververhit"
    return None


# ============================================================================ kern
def process_coin(coin, cfg, cs, m, fng, dry, now_iso):
    name = coin.get("name", coin["symbol"])
    cur = cfg.get("currency", "€")
    budget = cfg["total_budget"] * coin["weight"] / 100
    ladder = ladder_for(coin, cfg)
    ex = cfg["exit"]
    price = m["price"]
    cyc = cs.get("cycle")

    if cyc is None:
        anchor = coin.get("anchor_price") or m["top365"]
        if price / anchor - 1 <= ladder[0]["dd"]:
            cyc = cs["cycle"] = {"anchor": anchor, "start": now_iso, "filled": [], "coins": 0.0,
                                 "cost": 0.0, "tp1": False, "warned90": False}

    if cyc:
        dd = price / cyc["anchor"] - 1
        new = [i for i, t in enumerate(ladder) if dd <= t["dd"] and i not in cyc["filled"]]
        if new:
            eur = sum(budget * ladder[i]["pct"] / 100 for i in new)
            cyc["last_alert"] = now_iso
            for i in new:
                amt = budget * ladder[i]["pct"] / 100
                cyc["coins"] += amt / price
                cyc["cost"] += amt
                cyc["filled"].append(i)
            paper(coin, "buy", eur)
            nxt = [t for i, t in enumerate(ladder) if i not in cyc["filled"]]
            strong = strong_zone(m)
            info = f"{fp(price)} · {dd * 100:.0f}% v. top · gem. {fp(cyc['cost'] / cyc['coins'])}"
            info += f" · volgende {fp(cyc['anchor'] * (1 + nxt[0]['dd']))}" if nxt else " · ladder vol"
            event(name, "buy", "🟢", f"{name}: koop {cur}{eur:,.0f} (deel {'+'.join(str(i + 1) for i in new)}/{len(ladder)})",
                  info, why_buy_short(name, m, fng, strong, cfg), prio=5 if strong else 4)

        if dd <= -0.90 and not cyc.get("warned90"):
            event(name, "warn", "⚠️", f"{name}: -90% vanaf top", f"{fp(price)}",
                  "Ladder is op. Check of het project nog leeft voordat je meer koopt (LUNA/FTT-risico).", prio=5)
            cyc["warned90"] = True

        if cyc["coins"] > 0:
            avg = cyc["cost"] / cyc["coins"]
            gain = price / avg - 1
            wc = m["week_close"]
            reclaim = m["sma30w"] is not None and wc is not None and wc > m["sma30w"]
            tp2_price = avg * (1 + ex["tp2_gain"])
            if not cyc["tp1"] and ((reclaim and gain >= ex["tp1_min_gain"]) or gain >= ex["tp2_gain"]):
                pct = ex["tp1_sell_pct"]
                sell_part(cyc, pct)
                cyc["tp1"], cyc["peak"] = True, wc
                paper(coin, "sell", pct)
                event(name, "tp1", "💰", f"{name}: verkoop {pct}% (TP1)",
                      f"{fp(price)} · {gain * 100:+.0f}% op gem. {fp(avg)} · daarna {ex['tp2_sell_pct']}% van de rest bij {fp(tp2_price)}",
                      "Herstel bevestigd (weekclose boven 30W SMA). Winst vastzetten, rest laten lopen.", prio=4)
            elif cyc["tp1"] and not cyc.get("tp2") and gain >= ex["tp2_gain"]:
                pct = ex["tp2_sell_pct"]
                sell_part(cyc, pct)
                cyc["tp2"] = True
                paper(coin, "sell", pct)
                event(name, "tp2", "💰", f"{name}: verkoop {pct}% van de rest (TP2)",
                      f"{fp(price)} · {gain * 100:+.0f}% op gem. {fp(avg)}",
                      f"+50% gehaald. Het laatste deel loopt door met een trailing stop: verkopen als een weekclose "
                      f"{ex['trail_pct']}% onder de hoogste weekclose komt.", prio=4)
            elif cyc["tp1"] and wc:
                cyc["peak"] = max(cyc.get("peak") or wc, wc)
                stop = cyc["peak"] * (1 - ex["trail_pct"] / 100)
                if wc <= stop:
                    paper(coin, "sell", 100)
                    event(name, "stop", "💰", f"{name}: verkoop de rest (trailing stop)",
                          f"weekclose {fp(wc)} · {ex['trail_pct']}% onder top {fp(cyc['peak'])} · {gain * 100:+.0f}% op gem.",
                          "De rally is voorbij. Cyclus klaar; de ladder wacht op de volgende dip.", prio=4)
                    cs["cycle"] = None

    hits = cs.setdefault("targets_hit", [])
    for target in coin.get("price_alerts_below", []):
        k = str(target)
        if price <= target and k not in hits:
            event(name, "target", "🎯", f"{name} onder {fp(target)}", f"{fp(price)}")
            hits.append(k)
        elif price > target * 1.03 and k in hits:
            hits.remove(k)

    crash = coin.get("crash_pct_24h", cfg.get("crash_pct_24h", 10))
    if m["chg24"] is not None and m["chg24"] <= -crash and hours_since(cs.get("last_crash")) >= 12:
        event(name, "crash", "🚨", f"{name} {m['chg24']:.1f}% in 24u", f"{fp(price)}",
              "Capitulatie-candle. Niet in paniek: volg je ladder.", prio=5)
        cs["last_crash"] = now_iso


def status_line(coin, cfg, cs, m):
    name = coin.get("name", coin["symbol"])
    ladder = ladder_for(coin, cfg)
    cyc = cs.get("cycle")
    if not cyc:
        anchor = coin.get("anchor_price") or m["top365"]
        s = (f"**{name}** {fp(m['price'])} · {(m['price'] / anchor - 1) * 100:.0f}% · "
             f"eerste koop bij {fp(anchor * (1 + ladder[0]['dd']))}")
        extra = [x for x in (real_line(name, m, cfg.get("currency", "€")), funding_txt(name)) if x]
        return s + "".join(f"\n   ↳ {x}" for x in extra)
    avg = cyc["cost"] / cyc["coins"] if cyc["coins"] else None
    nxt = [t for i, t in enumerate(ladder) if i not in cyc["filled"]]
    s = (f"**{name}** {fp(m['price'])} · plan {len(cyc['filled'])}/{len(ladder)} · "
         f"gem. {fp(avg)} ({(m['price'] / avg - 1) * 100:+.0f}%)")
    s += f" · volgende {fp(cyc['anchor'] * (1 + nxt[0]['dd']))}" if nxt else ""
    extra = [x for x in (real_line(name, m, cfg.get("currency", "€")), funding_txt(name)) if x]
    return s + "".join(f"\n   ↳ {x}" for x in extra)


def flush(cfg, results, fng, dry, summary, helium=None):
    """Stuur alles van deze run als één bericht met één overzichtsgrafiek."""
    evs = list(EVENTS)
    EVENTS.clear()
    # crash-melding samenvoegen met een koop-melding van dezelfde coin
    for c in [e for e in evs if e["kind"] == "crash"]:
        other = [e for e in evs if e["coin"] == c["coin"] and e is not c]
        if other:
            other[0]["info"] += f" · 🚨 {c['head'].split(' ', 1)[1]}"
            evs.remove(c)
    if not evs and not summary:
        return
    if evs:
        title = "DipStacker · " + "  ".join(f"{e['emoji']} {e['coin']}" for e in evs)
    else:
        title = "📊 DipStacker dagoverzicht"
    parts = []
    for e in evs:
        block = f"**{e['emoji']} {e['head']}**\n{e['info']}"
        if e["why"]:
            block += f"\n↳ {e['why']}"
        parts.append(block)
    stand = ["**Stand**" + (f" · F&G {fng[0]} ({fng[1]})" if fng[0] is not None else "")]
    stand += [status_line(c, cfg, cs, m) for c, cs, m in results.values()]
    if summary and helium:
        stand += [""] + helium_lines(helium, cfg.get("currency", "€"))
    body = "\n\n".join(parts + ["\n".join(stand)])
    if evs and not dry:
        log_alerts(evs)
    prio = max([e["prio"] for e in evs], default=2)
    notify(title, body, priority=prio, tags=["chart_with_downwards_trend"], color=0x2ECC71 if evs else 0x95A5A6,
           dry=dry, image=overview_chart(results, cfg))


SIGNALS_FILE = ROOT / "signals.json"
ALERTS_FILE = ROOT / "alerts_log.json"


def log_alerts(evs):
    try:
        log = json.loads(ALERTS_FILE.read_text()) if ALERTS_FILE.exists() else []
    except Exception:
        log = []
    now = datetime.now(timezone.utc).isoformat()
    log += [{"t": now, "coin": e["coin"], "kind": e["kind"], "text": f"{e['emoji']} {e['head']}", "info": e["info"]} for e in evs]
    ALERTS_FILE.write_text(json.dumps(log[-200:], indent=1, ensure_ascii=False))


def weekly_report(cfg, state, results, fng, dry):
    """Zaterdag: per coin plan vs echte positie vs alles-in-één-keer en DCA."""
    cur = cfg.get("currency", "€")
    lines = [f"F&G {fng[0]} ({fng[1]})" if fng[0] is not None else ""]
    for name, (coin, cs, m) in results.items():
        cyc = cs.get("cycle")
        lines.append(f"**{name}** {fp(m['price'])}")
        if cyc and cyc["coins"]:
            avg = cyc["cost"] / cyc["coins"]
            start = datetime.fromisoformat(cyc["start"])
            wk = [k for k in m["weekly"] if datetime.fromtimestamp(k[0] / 1000, timezone.utc) >= start] or m["weekly"][-1:]
            lump = wk[0][1]
            dca = len(wk) / sum(1 / k[4] for k in wk)
            lines.append(f"   ladder: {len(cyc['filled'])} delen, gem. {fp(avg)} ({(m['price'] / avg - 1) * 100:+.0f}%)"
                         f" · alles in 1x: {(m['price'] / lump - 1) * 100:+.0f}% · wekelijks DCA: {(m['price'] / dca - 1) * 100:+.0f}%")
        else:
            lines.append("   geen actieve ladder")
        r = real_line(name, m, cur)
        if r:
            lines.append(f"   {r}")
        f = CTX["funding"].get(name)
        if f is not None:
            lines.append(f"   funding {f:+.0f}%/jr")
    pp = paper_positions()
    if pp:
        lines += ["", "**Paper trading (Alpaca)**"] + [
            f"{x['symbol']}: ${float(x['market_value']):,.0f} ({float(x['unrealized_plpc']) * 100:+.0f}%)" for x in pp]
    notify("📅 DipStacker weekrapport", "\n".join(l for l in lines if l is not None), priority=2,
           tags=["calendar"], color=0x3498DB, dry=dry, image=overview_chart(results, cfg))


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
            "funding_pct_year": round(CTX["funding"].get(name), 1) if CTX["funding"].get(name) is not None else None,
        }
        rp = CTX.get("real", {}).get(name)
        if rp and rp["coins"] > 0:
            val = rp["coins"] * m["price"] / CTX["eurusd"]
            out["coins"][name]["real"] = {"eur_in": round(rp["cost"], 2), "avg_eur": round(rp["cost"] / rp["coins"], 4),
                                          "value_eur": round(val, 2), "pnl_pct": round((val / rp["cost"] - 1) * 100, 1),
                                          "buys": rp["n"]}
    SIGNALS_FILE.write_text(json.dumps(out, indent=2, sort_keys=True))


def run_once(cfg, state, dry=False, force_summary=False):
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    fng = get_fear_greed()
    CTX.update(dry=dry, eurusd=get_eurusd(), real=real_positions(), funding=get_funding())
    results, fails = {}, 0
    names = {c.get("name", c["symbol"]) for c in cfg["coins"]}
    for k in [k for k in state["coins"] if k not in names]:
        state["coins"].pop(k)  # coins die uit config zijn gehaald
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
    summary = bool(results) and (force_summary or (sh is not None and now.hour >= sh and state.get("last_summary") != today))
    helium = get_helium(cfg.get("helium_wallet")) if summary else None
    if results:
        flush(cfg, results, fng, dry, summary, helium)
    if summary and not force_summary:
        state["last_summary"] = today
    wk = now.strftime("%G-W%V")
    if results and now.weekday() == 5 and now.hour >= 8 and state.get("last_week") != wk:
        weekly_report(cfg, state, results, fng, dry)
        state["last_week"] = wk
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
