# DipStacker

Swing dip-ladder alerts voor crypto (SOL, BTC, ETH, LINK, XRP) naar **ntfy** en **Discord**.
Draait gratis op GitHub Actions, elke 30 min.

## Strategie (gebacktest)
| | BTC | Alts (SOL, ETH, LINK, XRP) |
|---|---|---|
| Tranche 1 (15%) | -35% vanaf 52w-top | -50% |
| Tranche 2 (20%) | -45% | -60% |
| Tranche 3 (25%) | -55% | -70% |
| Tranche 4 (40%) | -65% | -80% |
| TP1 | 50% verkopen als weekclose > 30W SMA (~200D) én ≥ +20% op gem. prijs | idem |
| TP2 | rest verkopen op +50% op gem. prijs, daarna reset | idem |

🔥 = extra sterk signaal: prijs onder 200W SMA of MVRV < 1 (historisch de beste bodemzones).

Je krijgt ook: 🚨 crash-alert (>10% in 24u), 🎯 vaste prijsalerts, ⚠️ bij -90% (LUNA-check) en een 📊 dagoverzicht rond 08:00.

## Setup (±10 min)
1. **ntfy**: installeer de ntfy-app en abonneer je op je topic (bv. `dipstacker-levy-8fcdb453`). Kies een moeilijk te raden naam: iedereen die de naam kent kan meelezen.
2. **Discord**: Serverinstellingen → Integraties → Webhooks → Nieuwe webhook → URL kopiëren.
3. **GitHub**: maak een privé repo en upload deze map (inclusief de map `.github`).
4. Repo → Settings → Secrets and variables → Actions → voeg toe:
   - `NTFY_TOPIC` = je topicnaam
   - `DISCORD_WEBHOOK` = de webhook-URL
5. Tab **Actions** → *DipStacker alerts* → **Run workflow** → mode `test`. Komt de test binnen, dan draait het verder automatisch.

Budget en coins wijzig je in `config.yaml` (`total_budget`, `weight` per coin).

## Lokaal
```
pip install -r requirements.txt
NTFY_TOPIC=... DISCORD_WEBHOOK=... python dipstacker.py --loop 15
python dipstacker.py --dry-run --summary   # alleen kijken
python backtest.py -v                      # backtest opnieuw draaien
```

## Eerlijk risico
- Backtest heeft **survivorship bias**: coins die naar 0 gingen (LUNA, FTT) zitten er niet in. Een ladder op zo'n coin = verlies.
- "Swing" kan lang duren: in de bear markets van 2018 en 2022 duurde een cyclus 1,5–2 jaar met -40% tot -83% tussentijds.
- Het script houdt een papieren positie bij alsof je elke tranche op het alert-moment koopt. Koop je anders, dan kloppen gem. prijs en TP-niveaus minder precies.
- Geen financieel advies. Zet er alleen geld in dat je 2 jaar kunt missen.
