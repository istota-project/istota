"""Market data via yfinance.

Also provides a CLI for interactive market queries:
    python -m istota.skills.markets quote AAPL MSFT
    python -m istota.skills.markets summary
    python -m istota.skills.markets finviz
"""

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from istota.skills._cli import parse_and_resolve


@dataclass
class MarketQuote:
    symbol: str
    name: str
    price: float
    change: float
    change_percent: float
    timestamp: datetime | None = None
    session_date: date | None = None  # set on a session close


# Default symbols for market overview
DEFAULT_FUTURES = ["ES=F", "NQ=F", "YM=F"]  # S&P 500, Nasdaq 100, Dow Jones E-mini futures
DEFAULT_INDICES = ["^GSPC", "^IXIC", "^DJI"]  # S&P 500, Nasdaq Composite, Dow Jones

# Human-readable names for common symbols
SYMBOL_NAMES = {
    "ES=F": "S&P 500 E-mini",
    "NQ=F": "Nasdaq 100 E-mini",
    "YM=F": "Dow E-mini",
    "^GSPC": "S&P 500",
    "^IXIC": "Nasdaq Composite",
    "^DJI": "Dow Jones",
    "^VIX": "VIX",
    "GC=F": "Gold",
    "CL=F": "Crude Oil",
    "^TNX": "10-Year Treasury",
}


def get_quotes(symbols: list[str]) -> list[MarketQuote]:
    """
    Fetch current quotes for given symbols.

    Returns list of MarketQuote objects. Failed fetches are silently skipped.
    """
    try:
        import yfinance as yf
    except ImportError:
        return []

    quotes = []
    for symbol in symbols:
        try:
            ticker = yf.Ticker(symbol)
            info = ticker.fast_info

            # Get current price and previous close
            price = info.last_price
            prev_close = info.previous_close

            if price is None or prev_close is None:
                continue

            change = price - prev_close
            change_pct = (change / prev_close) * 100 if prev_close else 0

            quotes.append(MarketQuote(
                symbol=symbol,
                name=SYMBOL_NAMES.get(symbol, symbol),
                price=price,
                change=change,
                change_percent=change_pct,
                timestamp=datetime.now(),
            ))
        except Exception:
            # Skip symbols that fail to fetch
            continue

    return quotes


def get_session_closes(symbols: list[str] | None, session_date: date) -> list[MarketQuote]:
    """Each symbol's close for the session ``session_date``, from the daily bars.

    ``fast_info`` reports the last trade against the previous close, which is a
    live intraday change while the session is open. The daily bars name the day
    each close belongs to, so the close is read from the bar dated on or before
    the session and its change from the bar before that. ``session_date`` on the
    quote is the bar's own day, which can be earlier when the feed lags.
    """
    try:
        import yfinance as yf
    except ImportError:
        return []

    if symbols is None:
        symbols = DEFAULT_INDICES
    quotes = []
    for symbol in symbols:
        try:
            history = yf.Ticker(symbol).history(period="1mo", interval="1d", auto_adjust=False)
            bars = []
            for stamp, close in history["Close"].items():
                day = stamp.date()
                if day <= session_date and close == close:  # NaN is not equal to itself
                    bars.append((day, float(close)))
            if len(bars) < 2:
                continue
            (day, close), (_, previous) = bars[-1], bars[-2]
            if not previous:
                continue
            change = close - previous
            quotes.append(MarketQuote(
                symbol=symbol,
                name=SYMBOL_NAMES.get(symbol, symbol),
                price=close,
                change=change,
                change_percent=change / previous * 100,
                timestamp=datetime.now(),
                session_date=day,
            ))
        except Exception:
            continue
    return quotes


def get_futures_quotes(
    symbols: list[str] | None = None,
    *,
    since: datetime,
    now: datetime,
    max_age: timedelta = timedelta(hours=2),
) -> list[MarketQuote]:
    """Futures quotes from one hourly series, changed from the settlement ``since``.

    ``fast_info`` takes the price from the daily bars and the previous close
    from the last hourly bar of the previous calendar day: an hour's move at
    midnight ET, and, while a contract rolls, two series on different
    contracts. Here price and baseline come from the same hourly bars: the
    latest bar, and the last bar ending at or before ``since``. ``timestamp``
    is when the price was current; a quote older than ``max_age`` (Globex
    closed for a holiday, a stalled feed) is left out rather than shown as
    current.
    """
    try:
        import yfinance as yf
    except ImportError:
        return []

    if symbols is None:
        symbols = DEFAULT_FUTURES
    hour = timedelta(hours=1)
    quotes = []
    for symbol in symbols:
        try:
            history = yf.Ticker(symbol).history(period="5d", interval="1h", prepost=True)
            bars = []
            for stamp, close in history["Close"].items():
                if close == close:  # NaN is not equal to itself
                    bars.append((stamp.to_pydatetime(), float(close)))
            if not bars:
                continue
            last_start, price = bars[-1]
            as_of = min(last_start + hour, now)
            if now - as_of > max_age:
                continue
            settled = [close for start, close in bars if start + hour <= since]
            if not settled or not settled[-1]:
                continue
            previous = settled[-1]
            change = price - previous
            quotes.append(MarketQuote(
                symbol=symbol,
                name=SYMBOL_NAMES.get(symbol, symbol),
                price=price,
                change=change,
                change_percent=change / previous * 100,
                timestamp=as_of,
            ))
        except Exception:
            continue
    return quotes


def get_index_quotes(symbols: list[str] | None = None) -> list[MarketQuote]:
    """
    Fetch index quotes.

    Args:
        symbols: List of index symbols, defaults to major US indices

    Returns:
        List of MarketQuote objects
    """
    if symbols is None:
        symbols = DEFAULT_INDICES
    return get_quotes(symbols)


def format_quote(quote: MarketQuote) -> str:
    """Format a single quote for display."""
    sign = "+" if quote.change >= 0 else ""
    if quote.change > 0:
        dot = "🟢"
    elif quote.change < 0:
        dot = "🔴"
    else:
        dot = "⚪"
    return (
        f"{dot} {quote.name}: "
        f"{quote.price:,.2f} ({sign}{quote.change:,.2f}, {sign}{quote.change_percent:.2f}%)"
    )


def format_market_section(
    label: str, quotes: list[MarketQuote], *, session_date: date | None = None,
) -> str:
    """One labelled block of quotes for a briefing.

    The label says what the prices are and when (``Close (Mon 14 Dec)``,
    ``Intraday (as of 11:42am ET)``); :mod:`.session` builds it from the NYSE
    clock, never from the reader's. A close quote whose bar is from another day
    than ``session_date`` names its own day, so a lagging feed is never passed
    off as the session in the label.
    """
    # Bold label, NOT a markdown heading: this text is copied verbatim into
    # structured briefing blocks (which forbid headings), and a stray `## `
    # leaks literally into plain-text email.
    from .session import session_date_label

    lines = [f"**{label}:**"]
    for quote in quotes:
        line = f"  {format_quote(quote)}"
        if session_date and quote.session_date and quote.session_date != session_date:
            line += f" (close {session_date_label(quote.session_date)})"
        lines.append(line)
    return "\n".join(lines)


# --- CLI ---

SUMMARY_SYMBOLS = ["^GSPC", "^IXIC", "^DJI", "^VIX", "GC=F", "CL=F", "^TNX"]


def _quote_to_dict(q: MarketQuote) -> dict:
    d = asdict(q)
    d["timestamp"] = q.timestamp.isoformat() if q.timestamp else None
    return d


def cmd_quote(args: argparse.Namespace) -> None:
    quotes = get_quotes(args.symbols)
    print(json.dumps([_quote_to_dict(q) for q in quotes], indent=2))


def cmd_summary(args: argparse.Namespace) -> None:
    quotes = get_quotes(SUMMARY_SYMBOLS)
    print(json.dumps([_quote_to_dict(q) for q in quotes], indent=2))


def cmd_finviz(args: argparse.Namespace) -> None:
    from .finviz import fetch_finviz_data, format_finviz_briefing

    api_url = os.environ.get("BROWSER_API_URL")
    data = fetch_finviz_data(api_url=api_url)
    if data is None:
        print(json.dumps({"error": "Failed to fetch FinViz data"}))
        sys.exit(1)
    print(json.dumps({"formatted": format_finviz_briefing(data)}))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Market data CLI")
    sub = parser.add_subparsers(dest="command")

    quote_cmd = sub.add_parser("quote", help="Fetch quotes for specific symbols")
    quote_cmd.add_argument("symbols", nargs="+", help="Ticker symbols (e.g. AAPL MSFT)")

    sub.add_parser("summary", help="Broad market overview")
    sub.add_parser("finviz", help="FinViz market data (requires BROWSER_API_URL)")

    return parser


def main() -> None:
    parser = build_parser()
    args = parse_and_resolve(parser)

    if args.command == "quote":
        cmd_quote(args)
    elif args.command == "summary":
        cmd_summary(args)
    elif args.command == "finviz":
        cmd_finviz(args)
    else:
        parser.print_help()
        sys.exit(1)
