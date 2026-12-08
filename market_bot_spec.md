# Market Alert Bot: build spec

## Instructions for the agent
- Build in Python. Work in stages. Stop after each stage, show me the result, and wait for my approval.
- Start with Stage 1 only.
- Explain to me in Egyptian Arabic, in simple steps.
- Check whether Python is installed. If not, guide me or install it after asking me.
- Verify Capital.com API endpoints and instrument codes (epics) from the official docs: https://open-api.capital.com . Do not guess them.
- ALERTS ONLY. Never open, change or close orders. Do not call any trading endpoint.
- Use the DEMO environment only.
- Secrets go in a local `.env` file that I fill in myself. Never ask me to paste them in chat, never print or log them, and add `.env` to `.gitignore`.

## Basics
- Assets: Gold, Oil (WTI), Nasdaq 100, Bitcoin
- Data: Capital.com API (REST for history, WebSocket for live)
- Delivery: Telegram bot
- Display timezone: Asia/Riyadh. Compute sessions with proper timezone libraries so daylight saving is handled.
- Messages: short, in Arabic, with icons

## Stages
1. Connection test: one Telegram message with the four live prices and their timestamps.
2. Daily and 1H chart images drawn from real candles, with levels and FVGs.
3. Economic calendar, news and the "do not enter" filter. Propose free sources and tell me their delay before using them.
4. 5m signals and confluence score, plus a test on past data.
5. Run 24/7 on a server.

## Levels
Previous day high/low, current day high/low, week high/low, all-time high (only if the data history supports it), Asia and London session high/low, equal highs/lows, weekly open, New York midnight open.

## Timeframes
- Weekly and Daily: trend and large FVGs
- 1H and 15m: waiting zones
- 5m: signals
- 1m: extra rejection note only

## Signals (5m, closed candles only)
ATR = average candle range. All numbers are starting values and must be editable in a config file.

A. Breakout: consolidation of 12+ candles, close outside it, impulse body >= 1.5 x ATR and >= 60% of candle range, FVG >= 0.3 x ATR.

B. Continuation: pullback into the FVG or its 50%, no close beyond it, rejection candle (wick >= 50% of range, close in the favourable third).

C. Reversal: fast clean move into a strong zone (higher timeframe FVG, supply/demand, key level), then liquidity sweep and market structure shift with an opposing FVG.

## Move quality (score out of 5)
Average body >= 60% of range; at least one FVG; >= 70% of candles in the direction; little overlap between candles; efficiency ratio >= 0.6 (net move / sum of absolute close changes). Alert from 4/5.

## Path quality
Between entry and target count consolidations (6+ overlapping candles) and large wicks (>= 50% of candle). Show distance to the first obstacle in R. Under 1.5R: mark as crowded.

## Confluence score (max 10)
Weekly or daily FVG 3; 1H FVG 2; key level 2; session high/low 1; 15m FVG 1; clean path 1. Send from 5. This is a ranking, not a win probability.

## Do not enter
- 30 min before to 15 min after high impact news
- Efficiency ratio < 0.3 over the last hour
- Tick volume < 60% of the average for the same hour (CFD tick volume, not real volume)
- 00:30 to 03:00 Riyadh time
- 90% or more of average daily range already used
- Spread more than twice normal

## Extra context
Premium/discount, killzones, ADR used, Nasdaq vs S&P 500 divergence (SMT).

## Chart images
Weekly, Daily, 1H, 5m as one Telegram album. Show only unfilled FVGs and the nearest 3 zones above and 3 below price.

## No repeats
Same signal on the same asset: wait 15 minutes.
