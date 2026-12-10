"""Correct the exit price of a trade you closed yourself in the Groww app (the bot may have recorded a later price).

Run on the server:
  cd ~/My_Repo/trading_bot && .venv/bin/python fix_trade.py CLEANMAX            # reads your exit price from Groww
  cd ~/My_Repo/trading_bot && .venv/bin/python fix_trade.py CLEANMAX 1262.45    # or give the price yourself
It changes only the bot's record of today's last closed trade in that stock. It never places or cancels an order.
"""
import sys

from broker import GrowwBroker, now_ist
from config import Config
from dashboard import charges, gross
from store import Store


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    symbol = argv[1].strip().upper()
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    day = now_ist().date().isoformat()
    done = [t for t in store.trades_on(day) if t["symbol"] == symbol and t["status"] == "CLOSED"]
    if not done:
        print(f"No closed {symbol} trade today in the bot's records.")
        return 1
    t = done[-1]
    if len(argv) > 2:
        price = float(argv[2])
    else:
        price = GrowwBroker(cfg).exit_avg(symbol, t["side"])
        if not price:
            print(f"Groww didn't give an exit price for {symbol}. Run again with the price: fix_trade.py {symbol} 1234.50")
            return 1
    old = t["exit_price"]
    store.update_trade(t["id"], exit_price=price,
                       exit_reason=t["exit_reason"] if "Groww app" in (t["exit_reason"] or "") else "closed in Groww app")
    net = gross(t["side"], t["entry_price"], price, t["qty"]) - charges(t["side"], t["entry_price"], price, t["qty"])
    print(f"{symbol}: exit price {old} -> {price}. Net after charges now Rs {net:+,.2f}. Refresh the dashboard.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
