---
name: markets
triggers: [market, stock, stocks, ticker, index, indices, futures, s&p, nasdaq, dow, aapl, quote, trading, finviz, movers, earnings]
description: Market data for briefings and interactive queries
cli: true
source_types: [briefing]
dependencies: [yfinance]
egress: local
---
For briefings, market data is pre-fetched and included directly in your prompt. You don't need to fetch it yourself.

What is fetched follows the NYSE regular session (09:30 to 16:00 ET) at the moment the briefing is gathered, not the reader's time of day. The overnight 23/5 session does not change this: the official close is still 16:00 and the indices are calculated in the regular session only. Each block's label says what the prices are and when:

- While the regular session is open: `Intraday (as of <time>)`. These are live levels; never call them a close. No futures.
- Outside it (before the open, after the close, weekends and US market holidays): `Close (<day>)` for the last finished session, then, while futures trade, `Futures (as of <time>, change since <day> 4:00pm ET)`. The futures change is from the last settlement, not from the previous close of the index.

Indices are the S&P 500 (^GSPC), Nasdaq Composite (^IXIC) and Dow Jones (^DJI); futures are the S&P 500, Nasdaq 100 and Dow E-minis (ES=F, NQ=F, YM=F). A close line ending `(close <day>)` is from an earlier session than its label; keep the day it names. Keep each label's day and time when you report the numbers.

After the close, FinViz data is scraped and pre-formatted too, providing:
- Market headlines (top stories with timestamps)
- Major movers (tickers in the news, sorted by magnitude)
- Futures (crude oil, gold, index futures)
- Forex & bonds (EUR/USD, USD/JPY, treasuries, BTC)
- Economic data releases (with beat/miss indicators vs consensus)
- Upcoming earnings calendar (2-3 days ahead)

Include the pre-fetched market data in your briefing. Copy FinViz data as-is: it is pre-formatted.

### Interactive Use
For market questions in chat, use the CLI:
- `istota-skill markets quote AAPL MSFT GOOGL`: get quotes for specific symbols
- `istota-skill markets summary`: broad market overview (S&P 500, Nasdaq, Dow, VIX, Gold, Oil, 10Y Treasury)
- `istota-skill markets finviz`: market headlines, movers, futures, forex, earnings, economic data (requires browser API)

All commands output JSON.
