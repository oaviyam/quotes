"""Local pre-market board.

Reads every symbol in tickers.yaml, polls the NASDAQ quote API, and serves a
page on localhost. The graph starts when this process starts and grows until
the process stops.

    ./pre-market
    ./pre-market --interval 10 --port 8765
"""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("pre-market")

from get_quote import GetQuote  # noqa: E402


PAGE_PATH = Path(__file__).with_name("pre_market.html")
YAML_PATH = Path(__file__).with_name("tickers.yaml")
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def normalize_symbol(value):
    if not isinstance(value, str):
        return None
    symbol = value.strip().upper()
    if not SYMBOL_RE.fullmatch(symbol):
        return None
    return symbol


DEFAULT_PROFILE = "Main"


def normalize_profile_name(value):
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    if not name or len(name) > 40:
        return None
    if any(char in name for char in ":#[]{}/\\"):
        return None
    return name


def parse_symbols(items):
    symbols = []
    for item in items or []:
        if isinstance(item, str):
            symbol = normalize_symbol(item)
        elif isinstance(item, dict):
            symbol = normalize_symbol(str(item.get("symbol") or ""))
        else:
            symbol = None
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    return symbols


def parse_buys(raw_buys):
    buys = {}
    if isinstance(raw_buys, dict):
        for key, value in raw_buys.items():
            symbol = normalize_symbol(str(key))
            position = parse_position(value)
            if symbol and position:
                buys[symbol] = position
    return buys


def parse_cash(value):
    cash = to_float(value)
    if cash is None or cash < 0:
        return 0.0
    return cash


def profile_from_config(config):
    symbols = parse_symbols(config.get("symbols"))
    buys = {
        symbol: position
        for symbol, position in parse_buys(config.get("buys") or config.get("holdings")).items()
        if symbol in symbols
    }
    return {"symbols": symbols, "buys": buys, "cash": parse_cash(config.get("cash"))}


def load_board():
    """Read tickers.yaml. Symbols stay a string list so the collector still works."""
    logger.debug("Loading symbols from %s", YAML_PATH)
    try:
        import yaml

        with YAML_PATH.open() as handle:
            config = yaml.safe_load(handle) or {}
    except FileNotFoundError:
        logger.error("tickers.yaml not found at %s", YAML_PATH)
        return None
    except Exception as exc:
        logger.error("Error reading tickers.yaml: %s", exc)
        return None

    profiles = {}
    raw_profiles = config.get("profiles") or {}
    if isinstance(raw_profiles, dict):
        for key, value in raw_profiles.items():
            name = normalize_profile_name(str(key))
            if name and isinstance(value, dict):
                profiles[name] = profile_from_config(value)
    active = normalize_profile_name(str(config.get("profile") or "")) or DEFAULT_PROFILE
    current = profile_from_config(config)
    if not profiles:
        profiles[active] = current
    elif active not in profiles:
        profiles[active] = current
    else:
        # The top-level list is the active board, and the collector reads that list.
        profiles[active] = current
    symbols = profiles[active]["symbols"]
    logger.info("Loaded profile %s with %s symbols: %s", active, len(symbols), ", ".join(symbols))
    return active, profiles


def parse_position(value):
    """A buy is a price, plus an optional share count. A bare number is price only."""
    if isinstance(value, dict):
        price = to_float(value.get("price"))
        shares = to_float(value.get("shares"))
    else:
        price = to_float(value)
        shares = None
    if price is None or price <= 0:
        return None
    if shares is not None and shares <= 0:
        shares = None
    return {"price": price, "shares": shares}


def format_buy(price):
    text = f"{price:.4f}".rstrip("0").rstrip(".")
    if "." not in text:
        text += ".0"
    return text


def yaml_quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def append_board(lines, symbols, buys, cash, indent=""):
    lines.append(f"{indent}symbols:")
    if symbols:
        for symbol in symbols:
            lines.append(f"{indent}  - {symbol}")
    else:
        lines[-1] = f"{indent}symbols: []"
    priced = [(symbol, buys[symbol]) for symbol in symbols if symbol in buys]
    if priced:
        lines.append(f"{indent}buys:")
        for symbol, position in priced:
            lines.append(f"{indent}  {symbol}:")
            lines.append(f"{indent}    price: {format_buy(position['price'])}")
            if position.get("shares") is not None:
                lines.append(f"{indent}    shares: {format_buy(position['shares'])}")
    if cash:
        lines.append(f"{indent}cash: {format_buy(cash)}")


def save_board(profile, profiles):
    current = profiles[profile]
    lines = ["# Stock symbols to track"]
    append_board(lines, current["symbols"], current["buys"], current["cash"])
    lines.append("")
    lines.append("# Named boards. The active profile is also the top-level list above.")
    lines.append(f"profile: {yaml_quote(profile)}")
    lines.append("profiles:")
    for name, board in profiles.items():
        lines.append(f"  {yaml_quote(name)}:")
        append_board(lines, board["symbols"], board["buys"], board["cash"], indent="    ")
    text = "\n".join(lines) + "\n"
    tmp = YAML_PATH.with_suffix(".yaml.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(YAML_PATH)


def copy_profile(board):
    return {
        "symbols": list(board["symbols"]),
        "buys": {symbol: dict(position) for symbol, position in board["buys"].items()},
        "cash": board["cash"],
    }


def sync_active(state):
    state.profiles[state.profile] = {
        "symbols": list(state.symbols),
        "buys": {symbol: dict(position) for symbol, position in state.buys.items()},
        "cash": state.cash,
    }
    save_board(state.profile, state.profiles)


def apply_profile(state, name):
    board = state.profiles[name]
    state.profile = name
    state.symbols = list(board["symbols"])
    state.buys = {symbol: dict(position) for symbol, position in board["buys"].items()}
    state.cash = board["cash"]
    for symbol in state.symbols:
        state.history.setdefault(symbol, [])
    state.generation += 1


def to_float(value):
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "N/A", "NA"):
        return None
    try:
        return GetQuote.get_float(text)
    except (TypeError, ValueError):
        return None


def session_kind(status):
    """Which quote the feed is printing: pre-market, the open session, or after hours."""
    if not status:
        return "closed"
    normalized = status.strip().lower().replace("_", "-").replace(" ", "-")
    if normalized in {"pre-market", "premarket"}:
        return "pre"
    if normalized in {"open", "market-open"}:
        return "regular"
    if normalized in {"after-hours", "afterhours", "post-market", "postmarket"}:
        return "post"
    return "closed"


def is_premarket(status):
    return session_kind(status) == "pre"


def parse_payload(payload):
    """Pull pre-market price, prior close, and delta out of a NASDAQ quote."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or "primaryData" not in data:
        status = (payload or {}).get("status") or {}
        messages = status.get("bCodeMessage") or []
        if messages and isinstance(messages[0], dict):
            code = messages[0].get("code")
            message = messages[0].get("errorMessage") or "Unknown API error"
            return None, f"API {code}: {message}"
        return None, "Quote payload did not include primary data"

    primary = data.get("primaryData") or {}
    secondary = data.get("secondaryData") or {}
    price = to_float(primary.get("lastSalePrice"))
    close = to_float(secondary.get("lastSalePrice"))
    close_as_of = secondary.get("lastTradeTimestamp") or ""
    delta = None
    delta_pct = None
    if price is not None and close not in (None, 0):
        delta = price - close
        delta_pct = (delta / close) * 100

    return {
        "symbol": data.get("symbol"),
        "company": data.get("companyName"),
        "market_status": data.get("marketStatus") or "",
        "price": price,
        "close": close,
        "close_as_of": close_as_of,
        "close_official": "closed" in close_as_of.lower(),
        "delta": delta,
        "delta_pct": delta_pct,
        "as_of": primary.get("lastTradeTimestamp") or "",
        "is_premarket": is_premarket(data.get("marketStatus")),
        "session": session_kind(data.get("marketStatus")),
    }, None


async def fetch_symbol(session, symbol):
    quote = GetQuote(symbol)
    try:
        async with session.get(
            quote.url,
            headers=quote.headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status != 200:
                body = await response.text()
                return symbol, None, f"HTTP {response.status}: {body[:180]}"
            payload = await response.json(content_type=None)
    except asyncio.TimeoutError:
        return symbol, None, "Timeout"
    except aiohttp.ClientError as exc:
        return symbol, None, f"{type(exc).__name__}: {exc}"
    except json.JSONDecodeError as exc:
        return symbol, None, f"JSON decode error: {exc}"

    parsed, error = parse_payload(payload)
    return symbol, parsed, error


def remember_close(state, symbol, parsed):
    """Keep the chart's starting price fixed after the first print.

    A board that starts while the market is open uses today's open. Any other
    start keeps the prior close. Later polls do not move that first point.
    """
    locked = state.close_at_start.get(symbol)
    if locked and locked.get("kind") == "open":
        return locked["price"]
    close = parsed.get("close")
    official = bool(parsed.get("close_official"))
    if close is None:
        return None if locked is None else locked["price"]
    if locked is None:
        state.close_at_start[symbol] = {"price": close, "official": official, "kind": "close"}
        return close
    if official and not locked["official"] and locked.get("kind") != "open":
        locked["price"] = close
        locked["official"] = True
    return locked["price"]


async def fetch_session_open(http, symbol):
    """Today's regular-session open. Used when the board itself starts during market hours."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1d"
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    try:
        async with http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as response:
            if response.status != 200:
                return None
            payload = await response.json(content_type=None)
        opens = payload["chart"]["result"][0]["indicators"]["quote"][0]["open"]
    except (asyncio.TimeoutError, aiohttp.ClientError, json.JSONDecodeError, KeyError, IndexError, TypeError):
        return None
    for value in reversed(opens or []):
        price = to_float(value)
        if price:
            return price
    return None


def lock_baseline(state, symbol, parsed, opened):
    locked = state.close_at_start.get(symbol)
    if locked:
        return locked["price"]
    if state.baseline_kind == "open" and opened:
        state.close_at_start[symbol] = {"price": opened, "official": True, "kind": "open"}
        return opened
    return remember_close(state, symbol, parsed)


def place_close_anchor(history, close, started_at):
    if close is None:
        return
    for point in history:
        if point.get("anchor"):
            point["p"] = close
            return
    history.insert(0, {"t": started_at, "p": close, "anchor": True})


def board_document(symbols, buys, cash=0.0):
    """Ticker list plus the holdings and cash saved for those tickers."""
    holdings = {}
    for symbol in symbols:
        position = buys.get(symbol)
        if not position:
            continue
        item = {"price": position["price"]}
        if position.get("shares") is not None:
            item["shares"] = position["shares"]
        holdings[symbol] = item
    return {"symbols": list(symbols), "holdings": holdings, "cash": cash or 0.0}


def parse_uploaded_position(value):
    if isinstance(value, dict):
        price = to_float(value.get("price"))
        raw_shares = value.get("shares")
        shares_blank = raw_shares is None or raw_shares == ""
        shares = None
        if not shares_blank:
            shares = to_float(raw_shares)
            if shares is None or shares <= 0:
                return None, "needs a share count above 0"
    else:
        price = to_float(value)
        shares = None
    if price is None or price <= 0:
        return None, "needs a buy price above 0"
    return {"price": price, "shares": shares}, None


def parse_uploaded_board(body):
    raw_symbols = body.get("symbols")
    if not isinstance(raw_symbols, list):
        return None, "This file has no ticker list"
    symbols = []
    for item in raw_symbols:
        symbol = normalize_symbol(item if isinstance(item, str) else "")
        if symbol is None:
            return None, "Ticker list has an invalid symbol"
        if symbol not in symbols:
            symbols.append(symbol)
    raw_holdings = body.get("holdings")
    if raw_holdings is None:
        raw_holdings = body.get("buys") or {}
    if not isinstance(raw_holdings, dict):
        return None, "Holdings must list each ticker"
    allowed = set(symbols)
    buys = {}
    for key, value in raw_holdings.items():
        symbol = normalize_symbol(str(key))
        if symbol is None or symbol not in allowed or value is None:
            continue
        position, error = parse_uploaded_position(value)
        if error:
            return None, f"{symbol} {error}"
        buys[symbol] = position
    cash = 0.0
    if body.get("cash") not in (None, ""):
        cash = to_float(body.get("cash"))
        if cash is None or cash < 0:
            return None, "Cash must be 0 or more"
    return (symbols, buys, cash), None


def parse_uploaded_profiles(body):
    raw = body.get("profiles")
    if raw is None:
        return None, None
    if not isinstance(raw, dict) or not raw:
        return None, "Profiles must list each profile"
    profiles = {}
    for key, value in raw.items():
        name = normalize_profile_name(str(key))
        if name is None:
            return None, "Profile name is not valid"
        if not isinstance(value, dict):
            return None, f"{name} is not a profile"
        parsed, error = parse_uploaded_board(value)
        if error:
            return None, f"{name}: {error}"
        symbols, buys, cash = parsed
        profiles[name] = {"symbols": symbols, "buys": buys, "cash": cash}
    active = normalize_profile_name(str(body.get("profile") or ""))
    if active not in profiles:
        active = next(iter(profiles))
    return (active, profiles), None


def republish(state):
    """Push the current list and holdings without waiting for the next quote."""
    now = time.time()
    quotes = []
    for symbol in state.symbols:
        history = state.history.setdefault(symbol, [])
        latest = state.latest.get(symbol) or {}
        locked = state.close_at_start.get(symbol) or {}
        display_close = locked.get("price", latest.get("close"))
        price = latest.get("price")
        delta = None
        delta_pct = None
        if price is not None and display_close not in (None, 0):
            delta = price - display_close
            delta_pct = (delta / display_close) * 100
        position = state.buys.get(symbol) or {}
        quotes.append(
            {
                "symbol": symbol,
                "company": latest.get("company"),
                "market_status": latest.get("market_status"),
                "session": latest.get("session") or "closed",
                "recording": False,
                "price": price,
                "close": display_close,
                "baseline": locked.get("kind") or state.baseline_kind or "close",
                "delta": delta,
                "delta_pct": delta_pct,
                "as_of": latest.get("as_of"),
                "buy": position.get("price"),
                "shares": position.get("shares"),
                "points": history,
                "error": None,
            }
        )
    payload = json.dumps(
        {
            "interval": quote_interval(state),
            "started_at": state.started_at,
            "server_time": now,
            "cash": state.cash,
            "quotes": quotes,
        }
    ).encode()
    publish(state, payload)


CLOSED_INTERVAL = 60.0


def quote_interval(state):
    """Poll every minute once every ticker is known to be closed."""
    sessions = []
    for symbol in state.symbols:
        latest = state.latest.get(symbol) or {}
        session = latest.get("session")
        if not session:
            return state.interval
        sessions.append(session)
    if sessions and all(session == "closed" for session in sessions):
        return max(state.interval, CLOSED_INTERVAL)
    return state.interval


def publish(state, payload):
    state.snapshot = payload
    dead = []
    for queue in list(state.subscribers):
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(payload)
        except Exception:
            dead.append(queue)
    for queue in dead:
        state.subscribers.discard(queue)


async def refresh(state, session):
    started = time.perf_counter()
    generation = state.generation
    results = await asyncio.gather(
        *(fetch_symbol(session, symbol) for symbol in state.symbols)
    )
    if generation != state.generation:
        logger.info("Skipped a refresh that overlapped a board upload")
        return
    now = time.time()
    quotes = []
    ok = 0
    active = set(state.symbols)
    if state.baseline_kind is None:
        sessions = {parsed.get("session") for _, parsed, _ in results if parsed}
        if "regular" in sessions:
            state.baseline_kind = "open"
        elif sessions:
            state.baseline_kind = "close"
    opens = {}
    if state.baseline_kind == "open":
        needed = [symbol for symbol in state.symbols if symbol not in state.close_at_start]
        fetched = await asyncio.gather(*(fetch_session_open(session, symbol) for symbol in needed))
        opens = dict(zip(needed, fetched))
    for symbol, parsed, error in results:
        if symbol not in active:
            continue
        history = state.history.setdefault(symbol, [])
        if error:
            logger.warning("%s: %s", symbol, error)
        elif parsed and parsed["price"] is not None:
            state.latest[symbol] = parsed
            # The first point stays fixed: today's open if the board started
            # during market hours, otherwise the prior close.
            close = lock_baseline(state, symbol, parsed, opens.get(symbol))
            place_close_anchor(history, close, state.started_at)
            history.append({"t": now, "p": parsed["price"]})
            ok += 1
        latest = state.latest.get(symbol) or {}
        source = parsed or latest
        if parsed and parsed.get("close") is not None:
            remember_close(state, symbol, parsed)
        locked = state.close_at_start.get(symbol) or {}
        display_close = locked.get("price", latest.get("close"))
        price = latest.get("price")
        delta = latest.get("delta")
        delta_pct = latest.get("delta_pct")
        if price is not None and display_close not in (None, 0):
            delta = price - display_close
            delta_pct = (delta / display_close) * 100
        recording = bool(parsed and parsed["price"] is not None)
        quotes.append(
            {
                "symbol": symbol,
                "company": latest.get("company"),
                "market_status": source.get("market_status"),
                "session": source.get("session") or "closed",
                "recording": recording,
                "price": price,
                "close": display_close,
                "baseline": (locked.get("kind") or state.baseline_kind or "close"),
                "delta": delta,
                "delta_pct": delta_pct,
                "as_of": latest.get("as_of"),
                "buy": (state.buys.get(symbol) or {}).get("price"),
                "shares": (state.buys.get(symbol) or {}).get("shares"),
                "points": history,
                "error": error,
            }
        )

    payload = json.dumps(
        {
            "interval": quote_interval(state),
            "started_at": state.started_at,
            "server_time": now,
            "cash": state.cash,
            "quotes": quotes,
        }
    ).encode()
    publish(state, payload)
    elapsed = time.perf_counter() - started
    logger.info("Updated %s/%s symbols in %.1fs", ok, len(state.symbols), elapsed)


async def poll_forever(state):
    async with aiohttp.ClientSession() as session:
        while True:
            started = time.monotonic()
            try:
                await refresh(state, session)
            except Exception:
                logger.exception("Quote refresh failed")
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.0, quote_interval(state) - elapsed))


async def on_startup(app):
    app["state"].task = asyncio.create_task(poll_forever(app["state"]))


async def on_cleanup(app):
    task = getattr(app["state"], "task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def index(request):
    return web.Response(
        text=request.app["state"].page,
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def api_quotes(request):
    state = request.app["state"]
    snapshot = state.snapshot
    if snapshot is None:
        snapshot = json.dumps(
            {
                "interval": quote_interval(state),
                "started_at": state.started_at,
                "server_time": time.time(),
                "cash": state.cash,
                "quotes": [],
            }
        ).encode()
    return web.Response(
        body=snapshot,
        content_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


async def events(request):
    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
        },
    )
    await response.prepare(request)
    state = request.app["state"]
    queue = asyncio.Queue(maxsize=1)
    state.subscribers.add(queue)
    try:
        snapshot = state.snapshot
        if snapshot:
            await response.write(b"data: " + snapshot + b"\n\n")
        while True:
            payload = await queue.get()
            await response.write(b"data: " + payload + b"\n\n")
    except asyncio.CancelledError:
        raise
    except (ConnectionResetError, RuntimeError, aiohttp.ClientConnectionError):
        pass
    finally:
        state.subscribers.discard(queue)
    return response


FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='7' fill='#121820'/>"
    "<path d='M4 22 10 16 15 18 28 8v18H4Z' fill='#1fad6b' fill-opacity='.28'/>"
    "<path d='M4 22 10 16 15 18 28 8' fill='none' stroke='#1fad6b' "
    "stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'/>"
    "</svg>"
)


async def favicon(_request):
    return web.Response(body=FAVICON_SVG, content_type="image/svg+xml")


def json_error(message, status):
    return web.json_response({"error": message}, status=status)


async def read_body(request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


async def add_ticker(request):
    body = await read_body(request)
    if body is None:
        return json_error("Send a ticker symbol", 400)
    symbol = normalize_symbol(body.get("symbol") or "")
    if not symbol:
        return json_error("Enter a ticker like AAPL", 400)
    state = request.app["state"]
    if symbol in state.symbols:
        return json_error(f"{symbol} is already on the board", 409)
    state.symbols.append(symbol)
    sync_active(state)
    logger.info("Added %s", symbol)
    return web.json_response({"symbol": symbol, "symbols": state.symbols})


async def delete_ticker(request):
    symbol = normalize_symbol(request.match_info["symbol"])
    if not symbol:
        return json_error("Unknown ticker", 400)
    state = request.app["state"]
    if symbol not in state.symbols:
        return json_error(f"{symbol} is not on the board", 404)
    state.symbols = [item for item in state.symbols if item != symbol]
    state.buys.pop(symbol, None)
    state.history.pop(symbol, None)
    state.latest.pop(symbol, None)
    state.close_at_start.pop(symbol, None)
    sync_active(state)
    logger.info("Removed %s", symbol)
    return web.json_response({"symbol": symbol, "symbols": state.symbols})


async def set_buy(request):
    symbol = normalize_symbol(request.match_info["symbol"])
    if not symbol:
        return json_error("Unknown ticker", 400)
    state = request.app["state"]
    if symbol not in state.symbols:
        return json_error(f"{symbol} is not on the board", 404)
    body = await read_body(request)
    if body is None or "price" not in body:
        return json_error("Send a buy price", 400)
    raw = body.get("price")
    raw_shares = body.get("shares")
    price_blank = raw is None or raw == ""
    shares_blank = raw_shares is None or raw_shares == ""
    if price_blank and shares_blank:
        state.buys.pop(symbol, None)
        price = None
        shares = None
    elif price_blank:
        return json_error("Enter the price you paid, or leave both fields blank to follow only", 400)
    else:
        price = to_float(raw)
        if price is None or price <= 0:
            return json_error("Buy price must be above 0", 400)
        shares = None
        if not shares_blank:
            shares = to_float(raw_shares)
            if shares is None or shares <= 0:
                return json_error("Share count must be above 0", 400)
        state.buys[symbol] = {"price": price, "shares": shares}
    sync_active(state)
    logger.info("Buy for %s set to price %s, shares %s", symbol, price, shares)
    return web.json_response({"symbol": symbol, "buy": price, "shares": shares})


async def get_board(request):
    state = request.app["state"]
    return web.json_response(board_document(state.symbols, state.buys, state.cash))


async def replace_board(request):
    body = await read_body(request)
    if body is None:
        return json_error("Send the ticker list and holdings", 400)
    uploaded, profile_error = parse_uploaded_profiles(body)
    if profile_error:
        return json_error(profile_error, 400)
    state = request.app["state"]
    if uploaded:
        active, profiles = uploaded
        state.profiles = profiles
        apply_profile(state, active)
        save_board(state.profile, state.profiles)
        republish(state)
        logger.info("Replaced %s profiles", len(profiles))
        return web.json_response(profiles_payload(state))
    parsed, error = parse_uploaded_board(body)
    if error:
        return json_error(error, 400)
    symbols, buys, cash = parsed
    state.generation += 1
    kept = set(symbols)
    for symbol in list(state.history):
        if symbol not in kept:
            state.history.pop(symbol, None)
            state.latest.pop(symbol, None)
            state.close_at_start.pop(symbol, None)
    for symbol in symbols:
        state.history.setdefault(symbol, [])
    state.symbols = symbols
    state.buys = buys
    state.cash = cash
    sync_active(state)
    republish(state)
    logger.info("Replaced the board with %s symbols", len(symbols))
    return web.json_response(board_document(state.symbols, state.buys, state.cash))


async def set_cash(request):
    body = await read_body(request)
    if body is None or "cash" not in body:
        return json_error("Send a cash amount", 400)
    raw = body.get("cash")
    if raw is None or raw == "":
        cash = 0.0
    else:
        cash = to_float(raw)
        if cash is None or cash < 0:
            return json_error("Cash must be 0 or more", 400)
    state = request.app["state"]
    state.cash = cash
    sync_active(state)
    logger.info("Cash set to %s", cash)
    return web.json_response({"cash": cash})


def profiles_payload(state):
    boards = {}
    for name, board in state.profiles.items():
        boards[name] = board_document(board["symbols"], board["buys"], board["cash"])
    return {
        "profile": state.profile,
        "profiles": boards,
        **board_document(state.symbols, state.buys, state.cash),
    }


async def get_profiles(request):
    return web.json_response(profiles_payload(request.app["state"]))


async def switch_profile(request):
    body = await read_body(request)
    if body is None:
        return json_error("Send a profile name", 400)
    name = normalize_profile_name(body.get("name") or "")
    state = request.app["state"]
    if not name or name not in state.profiles:
        return json_error("Unknown profile", 404)
    if name != state.profile:
        sync_active(state)
        apply_profile(state, name)
        save_board(state.profile, state.profiles)
        republish(state)
        logger.info("Switched to profile %s", name)
    return web.json_response(profiles_payload(state))


async def add_profile(request):
    body = await read_body(request)
    if body is None:
        return json_error("Send a profile name", 400)
    name = normalize_profile_name(body.get("name") or "")
    if not name:
        return json_error("Enter a profile name", 400)
    state = request.app["state"]
    if name in state.profiles:
        return json_error(f"{name} is already a profile", 409)
    sync_active(state)
    state.profiles[name] = {"symbols": [], "buys": {}, "cash": 0.0}
    apply_profile(state, name)
    save_board(state.profile, state.profiles)
    republish(state)
    logger.info("Added profile %s", name)
    return web.json_response(profiles_payload(state))


async def delete_profile(request):
    name = normalize_profile_name(request.match_info["name"])
    state = request.app["state"]
    if not name or name not in state.profiles:
        return json_error("Unknown profile", 404)
    if len(state.profiles) < 2:
        return json_error("Keep at least one profile", 400)
    sync_active(state)
    del state.profiles[name]
    if state.profile == name:
        apply_profile(state, next(iter(state.profiles)))
    save_board(state.profile, state.profiles)
    republish(state)
    logger.info("Removed profile %s", name)
    return web.json_response(profiles_payload(state))


class BoardState:
    def __init__(self, profile, profiles, interval, page):
        current = profiles[profile]
        self.profile = profile
        self.profiles = {name: copy_profile(board) for name, board in profiles.items()}
        self.symbols = list(current["symbols"])
        self.buys = {symbol: dict(position) for symbol, position in current["buys"].items()}
        self.cash = current["cash"]
        self.interval = interval
        self.page = page
        self.history = {symbol: [] for symbol in self.symbols}
        self.latest = {}
        self.close_at_start = {}
        self.baseline_kind = None
        self.subscribers = set()
        self.snapshot = None
        self.started_at = time.time()
        self.generation = 0
        self.task = None


def build_app(profile, profiles, interval):
    if not PAGE_PATH.is_file():
        raise FileNotFoundError(f"Missing page template: {PAGE_PATH}")
    app = web.Application()
    app["state"] = BoardState(
        profile,
        profiles,
        interval,
        PAGE_PATH.read_text(encoding="utf-8"),
    )
    app.add_routes(
        [
            web.get("/", index),
            web.get("/api/quotes", api_quotes),
            web.post("/api/tickers", add_ticker),
            web.delete("/api/tickers/{symbol}", delete_ticker),
            web.put("/api/tickers/{symbol}/buy", set_buy),
            web.get("/api/board", get_board),
            web.put("/api/board", replace_board),
            web.put("/api/cash", set_cash),
            web.get("/api/profiles", get_profiles),
            web.put("/api/profile", switch_profile),
            web.post("/api/profiles", add_profile),
            web.delete("/api/profiles/{name}", delete_profile),
            web.get("/events", events),
            web.get("/favicon.ico", favicon),
        ]
    )
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="pre-market",
        description="Serve a local pre-market board for the symbols in tickers.yaml.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5,
        help="Seconds between quote updates (default: 5)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be greater than 0")
    if not 0 < args.port < 65536:
        parser.error("--port must be between 1 and 65535")
    return args


def main(argv=None):
    args = parse_args(argv)
    loaded = load_board()
    if loaded is None:
        return 1
    profile, profiles = loaded
    symbols = profiles[profile]["symbols"]
    if not symbols and len(profiles) == 1:
        logger.error("No symbols to collect. Exiting.")
        return 1
    app = build_app(profile, profiles, args.interval)
    logger.info(
        "Pre-market board at http://%s:%s  (every %ss, %s symbols)",
        args.host,
        args.port,
        args.interval,
        len(symbols),
    )
    web.run_app(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
