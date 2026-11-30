"""A pretend trade on live Groww prices, to check prices work. Sends NO order and doesn't touch the bot's database.

    .venv/bin/python paper_test.py                      # short RELIANCE for 2 minutes
    .venv/bin/python paper_test.py TATAPOWER 300 BUY    # buy TATAPOWER for 5 minutes
"""
import sys
import time

import dashboard
from broker import GrowwBroker, now_ist
from config import Config


def main():
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "RELIANCE").upper()
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 120
    side = (sys.argv[3] if len(sys.argv) > 3 else "SELL").upper()
    cfg = Config.from_env()
    broker = GrowwBroker(cfg)
    broker.LTP_CACHE_SECONDS = 0

    entry = broker.ltp(symbol)
    if not entry:
        print(f"No live price for {symbol}: check the symbol (NSE name, e.g. TATAPOWER).")
        return 1
    qty = int(cfg.margin_per_trade * cfg.leverage // entry)
    word = "SHORT SELL" if side == "SELL" else "BUY"
    print(f"[PAPER TEST, no order sent] {now_ist():%H:%M:%S} {word} {symbol} x{qty} @ ₹{entry:,.2f} "
          f"(₹{cfg.margin_per_trade:,.0f} margin x {cfg.leverage:g})")
    print(f"Watching the Groww price every 10 s for {seconds} s...\n")

    price, end = entry, time.time() + seconds
    while time.time() < end:
        time.sleep(min(10, max(0, end - time.time())))
        price = broker.ltp(symbol) or price
        g = dashboard.gross(side, entry, price, qty)
        net = g - dashboard.charges(side, entry, price, qty)
        print(f"  {now_ist():%H:%M:%S}  ₹{price:,.2f}   running P&L after charges: {'+' if net >= 0 else '−'}₹{abs(net):,.0f}")

    g = dashboard.gross(side, entry, price, qty)
    c = dashboard.charges(side, entry, price, qty)
    print(f"\n[PAPER TEST] EXIT {symbol} @ ₹{price:,.2f}")
    print(f"Gross {'+' if g >= 0 else '−'}₹{abs(g):,.2f} | charges ₹{c:,.2f} | net {'+' if g - c >= 0 else '−'}₹{abs(g - c):,.2f}")
    print("Groww live prices work." if price else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
