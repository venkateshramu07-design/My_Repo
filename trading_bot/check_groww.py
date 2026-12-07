"""Check which parts of your Groww Trade API work. Read-only: it NEVER places, changes or cancels an order.

Run on the server:  cd ~/My_Repo/trading_bot && .venv/bin/python check_groww.py
"""
import sys

from broker import GrowwBroker
from config import Config

SYMBOL = "RELIANCE"
results = []


def check(name, why, fn):
    try:
        detail = fn()
        results.append(True)
        print(f"  OK    {name}" + (f": {detail}" if detail else ""))
    except Exception as e:
        results.append(False)
        msg = str(e).strip() or type(e).__name__
        print(f"  FAIL  {name}: {msg[:160]}")
        print(f"        -> {why}")


def main():
    cfg = Config.from_env()
    if not cfg.groww_api_key:
        print("GROWW_API_KEY is empty in .env, so nothing to check.")
        return 1
    broker = GrowwBroker(cfg)
    print("Checking your Groww Trade API (read-only, no orders)...\n")

    check("1. Login", "API key or TOTP secret in .env is wrong, or the API isn't enabled in Groww.",
          lambda: broker.client() and "logged in")
    if not results[-1]:
        return 1
    g = broker.client()

    def profile():
        p = g.get_user_profile(timeout=10) or {}
        segs = p.get("active_segments") or p.get("segments")
        return f"active segments {segs}" if segs else "profile readable"
    check("2. Account profile", "Basic account access is blocked.", profile)

    def margin():
        m = g.get_available_margin_details(timeout=10) or {}
        cash = m.get("clear_cash")
        eq = (m.get("equity_margin_details") or {})
        intraday = eq.get("mis_balance_available") or eq.get("cnc_mis_balance_available")
        out = []
        if cash is not None:
            out.append(f"cash ₹{float(cash):,.0f}")
        if intraday is not None:
            out.append(f"intraday margin available ₹{float(intraday):,.0f}")
        return ", ".join(out) or "readable"
    check("3. Margin / balance", "The bot can't read your balance.", margin)

    def orders():
        o = g.get_order_list(page=0, page_size=5, timeout=10) or {}
        return f"{len(o.get('order_list') or [])} recent order(s) readable"
    check("4. Order book (needed to track fills)", "The bot can't check whether orders filled.", orders)

    def positions():
        p = g.get_positions_for_user(segment=g.SEGMENT_CASH, timeout=10) or {}
        return f"{len(p.get('positions') or [])} position(s) today"
    check("5. Positions (needed for safe exits)", "The bot can't check open positions before exiting.", positions)

    def order_margin():
        r = g.get_order_margin_details(segment=g.SEGMENT_CASH, orders=[dict(
            trading_symbol=SYMBOL, transaction_type=g.TRANSACTION_TYPE_SELL, quantity=1, price=0,
            order_type=g.ORDER_TYPE_MARKET, product=g.PRODUCT_MIS, exchange=g.EXCHANGE_NSE)], timeout=10)
        return f"margin for a 1-share intraday short of {SYMBOL} can be calculated ({'ok' if r else 'empty'})"
    check("6. Intraday order margin check (no order is placed)",
          "Order-related APIs are blocked: live trading would fail. Check the API subscription in Groww.",
          order_margin)

    check(f"7. Live price (LTP) of {SYMBOL}",
          "Live data isn't in your Groww API plan (the free plan excludes it). Paper mode then uses Chartink "
          "prices; live trading still works.",
          lambda: f"₹{broker._fetch_ltp(SYMBOL)}")
    check(f"8. Quote of {SYMBOL} (needed only for MAX_PRIOR_MOVE_PCT)", "Same as above: live data not in your plan.",
          lambda: f"{broker.day_change_pct(SYMBOL):+.2f}% today")

    from broker import now_ist
    def nifty():
        v = broker.index_day_change()
        if v is None:
            raise RuntimeError("no Nifty quote returned")
        return f"Nifty {v:+.2f}% today"
    check("9. Nifty index", "Nifty data is only used for information.", nifty)
    def candles():
        c = broker.candles(SYMBOL, now_ist())
        return f"{len(c)} finished 15-min candles of {SYMBOL} today" if c else "none yet (normal before 9:30 or on holidays)"
    check("10. 15-minute candles", "The long side's volume pick then keeps Chartink's order.", candles)
    def daily():
        d = broker.daily_stats(SYMBOL, now_ist().date())
        if not d:
            raise RuntimeError("no daily candles returned")
        return f"{SYMBOL}: yesterday's close ₹{d['prev_close']:,.2f}, normal daily range {d['range']:.2f}%"
    check("11. Daily candles (stretch filter)", "Stretch can't be worked out: SHORT_MAX_STRETCH would let every signal through.", daily)

    def nifty_range():
        d = broker.daily_stats("NIFTY", now_ist().date(), 10)
        if not d:
            raise RuntimeError("no Nifty daily candles returned")
        return f"Nifty: average daily range of the last 10 days {d['range']:.2f}% (gate is on below SHORT_MIN_NIFTY_RANGE)"
    check("12. Nifty daily candles (calm-market gate)",
          "The calm-market gate can't be worked out: SHORT_MIN_NIFTY_RANGE would let shorts through every day.", nifty_range)

    ok = sum(results)
    print(f"\n{ok} of {len(results)} checks passed.")
    if all(results[:6]):
        print("Everything the bot needs to place and manage real orders works." +
              ("" if all(results) else " Only live prices are blocked."))
    else:
        print("Something the bot needs for live trading is blocked: don't set DRY_RUN=false yet.")
    print("Note: the API can't be fully proven without a real order; the first live trade (₹1,000) is that test.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
