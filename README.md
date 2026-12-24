# Multi-timeframe trend-pullback scalping alerts → Telegram (gold, silver, BTC)

> Educational tool only, not financial advice. Paper-trade 50+ trades first.
> **Backtest (60 days, Oct–Dec 2026):** 150 trades, 82 profit / 68 loss (55%), **+5.9R (+0.04R per trade)
> after realistic spreads**; +21.6R before costs; **−13R with slightly higher costs**. The edge is thin and
> depends on your broker's spread.

## Rules
| Step | Rule |
|---|---|
| 4H bias | Close > EMA50 and EMA9 > EMA21 → longs only; reverse → shorts only; else no trade |
| 1H zone | 15m pullback extreme within 0.5 × ATR(1H) of the 1H EMA21, intraday VWAP, or previous day high/low; not more than 1.5 × ATR(1H) from the 1H EMA21 |
| 15m | RSI reset 40–55 (longs) / 45–60 (shorts) in the last 4 candles; candle holds the pullback low/high |
| 5m trigger | Engulfing, pin bar, or break of the last 3 candles → enter on the candle close |
| Stop | Beyond the 6-candle swing + 0.2 × ATR(5m) |
| Exits | Half at 1:1; rest at 1:1.5 or on a 5m close back through EMA21; 60-minute time stop |
| Sessions (IST) | Gold/silver 12:30–16:30 and 18:00–22:30 Mon–Fri; BTC 18:30–21:30 |
| Daily limits (per asset) | Max 3 trades; stop after 2 losses or −3R (= −1.5% at 0.5% risk) |

**Not automated:** CPI/FOMC/NFP news filter, spread check, BTC funding/liquidations. Check them yourself.

## Messages
- **BUY/SELL:** entry (candle close), SL, TP1 1:1, TP2 1:1.5, time-stop time, and why it triggered.
- **TP1 1:1 HIT:** close half; the rest runs to 1:1.5 or the EMA21 trail.
- **EXIT:** stop, target, trail or time stop, with the result in R.
- **Daily check-in:** 4H bias per asset, open trades, running profit/loss.

**Delay warning:** alerts arrive about 1–8 minutes after the 5m candle closes (Yahoo + GitHub). Compare the
alert's entry with the live price; skip if price has already moved more than about a third of the way to TP1.

## Setup
1. New Telegram bot with @BotFather; press **Start** in it.
2. New public repository `scalp-alerts`: upload `scalp_alerts.py`, `requirements.txt`, `README.md`.
3. **Add file → Create new file** `.github/workflows/scalp-alerts.yml`, paste its contents.
4. Secrets: `TELEGRAM_TOKEN` (new bot) and `TELEGRAM_CHAT_ID`.
5. **Actions → Scalping alerts → Run workflow** → "Scalping alerts started".
6. Add `scalp-alerts` to your `cron-trigger` GitHub token; cron-job.org job **every 5 minutes**:
   `https://api.github.com/repos/<your-username>/scalp-alerts/actions/workflows/scalp-alerts.yml/dispatches`
