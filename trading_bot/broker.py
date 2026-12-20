"""Talks to Groww. PaperBroker has the same methods but only logs (used when DRY_RUN=true)."""
import logging
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

log = logging.getLogger("broker")
IST = ZoneInfo("Asia/Kolkata")

FILLED = {"EXECUTED", "COMPLETED"}
DEAD = {"REJECTED", "FAILED", "CANCELLED"}
INTRADAY = {"MIS", "INTRADAY", "I"}


def now_ist():
    return datetime.now(IST)


class BrokerError(Exception):
    pass


def _ts(v):
    """A candle timestamp (epoch seconds/ms or ISO text) as an IST datetime."""
    try:
        if isinstance(v, str):
            t = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return t.astimezone(IST) if t.tzinfo else t.replace(tzinfo=IST)
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, IST)
    except (ValueError, TypeError, OSError):
        return None


def groww_mis_margin_per_share(g, symbol, side, price, qty, exchange="NSE"):
    """Rupees of intraday (MIS) margin Groww blocks per share of `symbol`, from Groww's own margin calculator
    for an order of `qty` shares at `price`. None if Groww doesn't give a usable number."""
    r = g.get_order_margin_details(segment=g.SEGMENT_CASH, orders=[dict(
        trading_symbol=symbol, transaction_type=side, quantity=int(qty), price=float(price),
        order_type=g.ORDER_TYPE_LIMIT, product=g.PRODUCT_MIS, exchange=exchange)], timeout=5) or {}
    if isinstance(r.get("payload"), dict):
        r = r["payload"]
    need = r.get("cash_mis_margin_required")
    if need is None:
        return None
    need = float(need)
    return need / qty if need > 0 and qty > 0 else None


def _auth_failed(e):
    return type(e).__name__ == "GrowwAPIAuthenticationException" or "token has either expired or is invalid" in str(e)


class _Relogin:
    """Stands in for the Groww client: the same attributes, but a call Groww rejects for an expired or invalid
    token logs in again and is retried once."""

    def __init__(self, broker):
        self._b = broker
        self._g = broker._client

    def __getattr__(self, name):
        attr = getattr(self._g, name)
        if not callable(attr):
            return attr

        def call(*a, **k):
            try:
                try:
                    out = getattr(self._g, name)(*a, **k)
                except Exception as e:
                    if name == "place_order" or not _auth_failed(e):
                        raise
                    self._g = self._b._relogin(self._g)
                    out = getattr(self._g, name)(*a, **k)
            except Exception as e:
                self._b.record(False, e)
                raise
            self._b.record(True)
            return out
        return call


class GrowwBroker:
    def __init__(self, cfg):
        self.cfg = cfg
        self._client = None
        self._login_at = None
        self.health = dict(ok_at=None, fail_at=None, down_since=None, error="")
        self._lock = threading.Lock()
        self._ltp_cache = {}
        self._nifty_hist = []   # (time, Nifty price) seen today, for "Nifty's last 30 minutes"
        self._nifty_open = None   # (day, Nifty's opening price)
        self._margin_cache = {}

    # Groww access tokens expire every day around 6 AM. Log in again when the current login is from before the
    # latest 6:05 AM (a login made at 1 AM is already dead by 9:15), and again at once if Groww rejects the token.
    TOKEN_RENEW_AT = (6, 5)

    def _stale(self, now):
        if self._client is None or self._login_at is None:
            return True
        boundary = now.replace(hour=self.TOKEN_RENEW_AT[0], minute=self.TOKEN_RENEW_AT[1], second=0, microsecond=0)
        if now < boundary:
            boundary -= timedelta(days=1)
        return self._login_at < boundary

    def _login(self):
        from growwapi import GrowwAPI

        if self.cfg.groww_totp_secret:
            import pyotp

            token = GrowwAPI.get_access_token(
                api_key=self.cfg.groww_api_key,
                totp=pyotp.TOTP(self.cfg.groww_totp_secret).now(),
            )
        else:
            token = GrowwAPI.get_access_token(
                api_key=self.cfg.groww_api_key, secret=self.cfg.groww_api_secret
            )
        self._client = GrowwAPI(token)
        self._login_at = now_ist()
        log.info("Logged in to Groww")

    def client(self):
        """The Groww client, logged in with a token that is valid now. Every call through it that Groww rejects
        with "token expired or invalid" logs in again and is retried once (a rejected call did nothing)."""
        with self._lock:
            if self._stale(now_ist()):
                try:
                    self._login()
                except Exception as e:
                    self.record(False, e)
                    raise
            return _Relogin(self)

    def record(self, ok, error=None):
        """Remember whether Groww is answering: the dashboard and the Telegram warning read self.health."""
        h, now = self.health, time.time()
        if ok:
            h.update(ok_at=now, down_since=None)
        else:
            if not h["down_since"]:
                h["down_since"] = now
            h.update(fail_at=now, error=str(error)[:200])

    def groww_down(self):
        """Seconds Groww has been failing (the latest call failed), or None if it is answering."""
        h = self.health
        if h["fail_at"] and (not h["ok_at"] or h["fail_at"] > h["ok_at"]) and h["down_since"]:
            return time.time() - h["down_since"]
        return None

    def _relogin(self, failed_client):
        with self._lock:
            if self._client is failed_client:   # nobody else has logged in again since this call failed
                log.warning("Groww rejected the access token; logging in again")
                self._login()
            return self._client

    LTP_CACHE_SECONDS = 15  # Groww allows 5,000 live-data calls a day; the dashboard and stop checks share this

    def ltp(self, symbol):
        """Latest traded price on the configured exchange, or None (cached for a few seconds)."""
        hit = self._ltp_cache.get(symbol)
        if hit and time.monotonic() - hit[0] < self.LTP_CACHE_SECONDS:
            return hit[1]
        price = self._fetch_ltp(symbol)
        self._ltp_cache[symbol] = (time.monotonic(), price)
        return price

    def _fetch_ltp(self, symbol):
        g = self.client()
        key = f"{self.cfg.exchange}_{symbol}"
        data = g.get_ltp(exchange_trading_symbols=(key,), segment=g.SEGMENT_CASH, timeout=5)
        value = data.get(key) if isinstance(data, dict) else None
        return float(value) if value else None

    def candles(self, symbol, now, minutes=15):
        """Today's finished `minutes`-minute candles (5 or 15) up to now: [(start, open, high, low, close, volume)]
        (cached for a minute)."""
        minutes = 5 if minutes == 5 else 15
        key = ("c", symbol, minutes)
        hit = self._ltp_cache.get(key)
        if hit and time.monotonic() - hit[0] < 60:
            return hit[1]
        if (now.hour, now.minute) < (9, 16):
            return []   # before the market opens no candle has finished (and Groww refuses an end before the start)
        g = self.client()
        r = g.get_historical_candle_data(
            trading_symbol=symbol, exchange=self.cfg.exchange, segment=g.SEGMENT_CASH,
            start_time=f"{now:%Y-%m-%d} 09:15:00", end_time=f"{now:%Y-%m-%d %H:%M:%S}", interval_in_minutes=minutes,
            timeout=8)
        out = []
        for c in (r or {}).get("candles") or []:
            t = _ts(c[0])
            if t and t + timedelta(minutes=minutes) <= now:
                out.append((t, float(c[1]), float(c[2]), float(c[3]), float(c[4]),
                            float(c[5]) if len(c) > 5 and c[5] is not None else 0.0))
        self._ltp_cache[key] = (time.monotonic(), out)
        return out

    def daily_stats(self, symbol, day, days=14):
        """Yesterday's close and the stock's normal daily range (average (high - low) / close of the `days` trading days
        before `day`, in %): dict(prev_close, range) (cached for the day), or None without daily candles."""
        key = ("dr", symbol, day, days)
        if key in self._ltp_cache:
            return self._ltp_cache[key][1]
        g = self.client()
        r = g.get_historical_candle_data(
            trading_symbol=symbol, exchange=self.cfg.exchange, segment=g.SEGMENT_CASH,
            start_time=f"{day - timedelta(days=40):%Y-%m-%d} 09:15:00",
            end_time=f"{day - timedelta(days=1):%Y-%m-%d} 15:30:00", interval_in_minutes=1440, timeout=8)
        value = daily_range_from(r, day, days)
        self._ltp_cache[key] = (time.monotonic(), value)
        return value

    def _past_volumes(self, symbol, now):
        """15-minute (start, volume) of the previous 5 trading days (cached for the day)."""
        key = ("pv", symbol, now.date())
        if key in self._ltp_cache:
            return self._ltp_cache[key][1]
        g = self.client()
        r = g.get_historical_candle_data(
            trading_symbol=symbol, exchange=self.cfg.exchange, segment=g.SEGMENT_CASH,
            start_time=f"{now.date() - timedelta(days=9):%Y-%m-%d} 09:15:00",
            end_time=f"{now.date() - timedelta(days=1):%Y-%m-%d} 15:30:00", interval_in_minutes=15, timeout=8)
        rows = [(_ts(c[0]), float(c[5])) for c in (r or {}).get("candles") or [] if len(c) > 5 and c[5]]
        days = sorted({t.date() for t, _ in rows if t})[-5:]
        rows = [(t, v) for t, v in rows if t and t.date() in days]
        self._ltp_cache[key] = (time.monotonic(), rows)
        return rows

    def avg_volume(self, symbol, now):
        """Average 15-minute volume over the previous 5 trading days."""
        vols = [v for _, v in self._past_volumes(symbol, now)]
        return sum(vols) / len(vols) if vols else None

    def slot_volume(self, symbol, slot_start, now):
        """Normal volume of the 15-minute candle starting at slot_start's clock time, over the previous 5 days."""
        vols = [v for t, v in self._past_volumes(symbol, now) if (t.hour, t.minute) == (slot_start.hour, slot_start.minute)]
        return sum(vols) / len(vols) if vols else None

    def index_change(self, minutes, now):
        """Nifty's % move over the last `minutes`, from the Nifty quotes the bot has seen (None if not enough)."""
        self.index_day_change()
        past = [(t, p) for t, p in self._nifty_hist if t <= now - timedelta(minutes=minutes)]
        if not past or not self._nifty_hist:
            return None
        t0, p0 = past[-1]
        if now - t0 > timedelta(minutes=minutes + 10):
            return None
        return (self._nifty_hist[-1][1] / p0 - 1) * 100

    def index_day_change(self):
        """Nifty 50's % change today, or None if Groww doesn't give it (cached for a minute)."""
        hit = self._ltp_cache.get(("i", "NIFTY"))
        if hit and time.monotonic() - hit[0] < 60:
            return hit[1]
        g, val = self.client(), None
        for sym in ("NIFTY", "NIFTY 50", "NIFTY50"):
            try:
                q = g.get_quote(trading_symbol=sym, exchange="NSE", segment=g.SEGMENT_CASH, timeout=5)
            except Exception:
                continue
            if isinstance(q, dict):
                if q.get("last_price"):
                    self._nifty_hist.append((now_ist(), float(q["last_price"])))
                    del self._nifty_hist[:-400]
                if (q.get("ohlc") or {}).get("open"):
                    self._nifty_open = (now_ist().date(), float(q["ohlc"]["open"]))
                if q.get("day_change_perc") is not None:
                    val = float(q["day_change_perc"])
                elif q.get("last_price") and (q.get("ohlc") or {}).get("close"):
                    val = (float(q["last_price"]) / float(q["ohlc"]["close"]) - 1) * 100
                if val is not None:
                    break
        self._ltp_cache[("i", "NIFTY")] = (time.monotonic(), val)
        return val

    def index_since_open(self):
        """Nifty 50's % move since today's open, or None if Groww doesn't give it."""
        self.index_day_change()
        if not (self._nifty_open and self._nifty_open[0] == now_ist().date() and self._nifty_hist):
            return None
        return (self._nifty_hist[-1][1] / self._nifty_open[1] - 1) * 100

    def available_margin(self):
        """Margin free for intraday (MIS) equity trades, in rupees, or None if Groww doesn't say."""
        m = self.client().get_available_margin_details(timeout=5) or {}
        v = (m.get("equity_margin_details") or {}).get("mis_balance_available")
        return float(v) if v is not None else None

    def margin_per_share(self, symbol, side, price, qty):
        """Groww's real intraday margin per share for this stock (its own leverage), cached for the day."""
        key = (now_ist().date(), symbol, side)
        if key not in self._margin_cache:   # remember the stock's leverage (price / margin per share) for the day
            per_share = groww_mis_margin_per_share(self.client(), symbol, side, price, qty, self.cfg.exchange)
            self._margin_cache[key] = price / per_share if per_share else None
        lev = self._margin_cache[key]
        return price / lev if lev else None

    def orders_today(self):
        """Today's cash-segment orders in your Groww account."""
        g, out = self.client(), []
        for page in range(10):
            batch = (g.get_order_list(page=page, page_size=25, segment=g.SEGMENT_CASH, timeout=10) or {}).get("order_list") or []
            out += batch
            if len(batch) < 25:
                break
        return out

    def positions_today(self):
        g = self.client()
        return (g.get_positions_for_user(segment=g.SEGMENT_CASH, timeout=10) or {}).get("positions") or []

    def circuit_limits(self, symbol):
        """(lower circuit, upper circuit, last price, today's low, today's high) from Groww's quote, or None if Groww
        doesn't say. Today's low / high are None when the quote has no day range."""
        g = self.client()
        q = g.get_quote(trading_symbol=symbol, exchange=self.cfg.exchange, segment=g.SEGMENT_CASH, timeout=5)
        if not isinstance(q, dict):
            return None
        lo, hi, last = q.get("lower_circuit_limit"), q.get("upper_circuit_limit"), q.get("last_price")
        if not (lo and hi and last):
            return None
        ohlc = q.get("ohlc") or {}
        day_lo, day_hi = ohlc.get("low"), ohlc.get("high")
        return (float(lo), float(hi), float(last), float(day_lo) if day_lo else None,
                float(day_hi) if day_hi else None)

    def day_change_pct(self, symbol):
        """% change from yesterday's close to now, or None if it can't be read."""
        g = self.client()
        q = g.get_quote(trading_symbol=symbol, exchange=self.cfg.exchange, segment=g.SEGMENT_CASH, timeout=5)
        if not isinstance(q, dict):
            return None
        if q.get("day_change_perc") is not None:
            return float(q["day_change_perc"])
        last = q.get("last_price")
        prev = (q.get("ohlc") or {}).get("close")
        if last and prev:
            return (float(last) / float(prev) - 1) * 100
        return None

    def market_order(self, symbol, side, qty, ref):
        """Intraday (MIS) market order. Groww applies the intraday margin automatically."""
        g = self.client()
        resp = g.place_order(
            trading_symbol=symbol,
            quantity=qty,
            validity=g.VALIDITY_DAY,
            exchange=self.cfg.exchange,
            segment=g.SEGMENT_CASH,
            product=g.PRODUCT_MIS,
            order_type=g.ORDER_TYPE_MARKET,
            transaction_type=side,
            order_reference_id=ref,
            timeout=10,
        )
        order_id = resp.get("groww_order_id")
        if not order_id:
            raise BrokerError(f"No order id in Groww response: {resp}")
        return order_id

    def stop_loss_order(self, symbol, side, qty, trigger, ref, limit=None):
        """Intraday stop-loss order. With `limit`: a stop-limit (SL) order that becomes a limit order at `limit` once
        price touches trigger. NSE rejects an SL order whose limit is more than 3% from the trigger (code 16448), and
        Groww's SL-M "market protection" price is ~4.5% away, so SL-M orders get rejected; hence the explicit limit."""
        g = self.client()
        extra = dict(order_type=getattr(g, "ORDER_TYPE_STOP_LOSS", "SL"), price=limit) if limit else \
            dict(order_type=g.ORDER_TYPE_STOP_LOSS_MARKET)
        resp = g.place_order(
            trading_symbol=symbol,
            quantity=qty,
            validity=g.VALIDITY_DAY,
            exchange=self.cfg.exchange,
            segment=g.SEGMENT_CASH,
            product=g.PRODUCT_MIS,
            transaction_type=side,
            trigger_price=trigger,
            order_reference_id=ref,
            timeout=10,
            **extra,
        )
        order_id = resp.get("groww_order_id")
        if not order_id:
            raise BrokerError(f"No order id in Groww response: {resp}")
        return order_id

    def resolve_reference(self, ref):
        g = self.client()
        record = g.get_order_status_by_reference(order_reference_id=ref, segment=g.SEGMENT_CASH, timeout=5)
        if not record or record.get("order_reference_id") != ref:
            return None
        return record.get("groww_order_id")

    def order_state(self, order_id):
        """(status, filled_qty, avg_price) for any order."""
        g = self.client()
        st = g.get_order_status(segment=g.SEGMENT_CASH, groww_order_id=order_id, timeout=5)
        status = str(st.get("order_status", "")).upper()
        avg = 0.0
        if status in FILLED:
            detail = g.get_order_detail(segment=g.SEGMENT_CASH, groww_order_id=order_id, timeout=5)
            avg = float(detail.get("average_fill_price") or 0)
        return status, int(st.get("filled_quantity") or 0), avg

    def cancel(self, order_id):
        g = self.client()
        g.cancel_order(groww_order_id=order_id, segment=g.SEGMENT_CASH, timeout=10)

    def wait_for_fill(self, order_id, seconds=15):
        """Returns (filled_qty, avg_price) once filled; raises if rejected or not filled in time."""
        g = self.client()
        deadline = time.time() + seconds
        last = {}
        while time.time() < deadline:
            last = g.get_order_status(segment=g.SEGMENT_CASH, groww_order_id=order_id, timeout=5)
            status = str(last.get("order_status", "")).upper()
            if status in FILLED:
                detail = g.get_order_detail(segment=g.SEGMENT_CASH, groww_order_id=order_id, timeout=5)
                qty = int(last.get("filled_quantity") or detail.get("filled_quantity") or 0)
                price = float(detail.get("average_fill_price") or detail.get("price") or 0)
                return qty, price
            if status in DEAD:
                raise BrokerError(f"Order {order_id} {status}: {last.get('remark', '')}")
            time.sleep(1)
        raise BrokerError(f"Order {order_id} not filled within {seconds}s (last status: {last})")

    def exit_avg(self, symbol, side):
        """Average price at which today's intraday position in `symbol` was closed in Groww: the average buy price for a
        short (side SELL), the average sell price for a long. None if Groww doesn't say."""
        g = self.client()
        resp = g.get_position_for_trading_symbol(trading_symbol=symbol, segment=g.SEGMENT_CASH, timeout=5)
        for p in (resp.get("positions") if isinstance(resp, dict) else None) or []:
            if str(p.get("product", "MIS")).upper() not in INTRADAY:
                continue
            v = p.get("credit_price") if side == "SELL" else p.get("debit_price")
            try:   # Groww can list an empty record (all zeros) next to the real one: skip it
                if v and float(v) > 0:
                    return float(v)
            except (TypeError, ValueError):
                continue
        return None

    def net_position(self, symbol):
        """Net intraday quantity (+long / -short), or None if it can't be read."""
        g = self.client()
        resp = g.get_position_for_trading_symbol(trading_symbol=symbol, segment=g.SEGMENT_CASH, timeout=5)
        positions = resp.get("positions") if isinstance(resp, dict) else None
        if positions is None:
            return None
        total, counted = 0, 0
        for p in positions:
            if str(p.get("product", "MIS")).upper() not in INTRADAY:
                continue
            q = p.get("quantity", p.get("net_quantity"))
            if q is None:
                return None
            total += int(q)
            counted += 1
        if positions and not counted:   # Groww named the product differently: don't guess "flat"
            log.warning("Groww position for %s has an unknown product %s", symbol,
                        [p.get("product") for p in positions])
            return None
        return total


def daily_range_from(response, day, days=14):
    """dict(prev_close, range): the last close before `day` and the average (high - low) / close in % of the last
    `days` daily candles before it, from a Groww reply. None if there are too few candles."""
    rows = {}
    for c in (response or {}).get("candles") or []:
        if not c or len(c) < 5 or any(v is None for v in c[:5]):
            continue
        t = _ts(c[0])
        if t and t.date() < day and float(c[4]):
            rows[t.date()] = ((float(c[2]) - float(c[3])) / float(c[4]) * 100, float(c[4]), float(c[3]), float(c[2]))
    ordered = [rows[d] for d in sorted(rows)]
    last = ordered[-days:]
    if len(last) < days // 2:
        return None
    out = dict(prev_close=last[-1][1], range=sum(r[0] for r in last) / len(last))
    # the last daily bars before `day`: (date, low, high, close), for the past-circuit check
    out["bars"] = [(d.isoformat(), rows[d][2], rows[d][3], rows[d][1]) for d in sorted(rows)[-21:]]
    if len(ordered) >= 6 and ordered[-6][1]:
        out["run5"] = (ordered[-1][1] / ordered[-6][1] - 1) * 100   # % change over the last 5 trading days
    return out


class PaperBroker:
    """Pretends to trade, so the whole flow can be tested safely."""

    def __init__(self, cfg, data=None):
        self.cfg = cfg
        self.data = data  # a GrowwBroker used only for prices (never for orders), if keys are set
        self.orders = []
        self.positions = {}
        self.stops = {}
        self.day_change = {}  # test helper: symbol -> % change
        self.circuits = {}    # test helper: symbol -> (lower, upper, last)

    @property
    def live_feed(self):
        """True when live prices are expected (Groww keys set)."""
        return self.data is not None

    def ltp(self, symbol):
        if self.data:
            try:
                return self.data.ltp(symbol)
            except Exception as e:
                log.warning("[PAPER] live price failed for %s: %s", symbol, e)
        return None  # falls back to Chartink's trigger price

    def day_change_pct(self, symbol):
        if symbol in self.day_change:
            return self.day_change[symbol]
        if self.data:
            try:
                return self.data.day_change_pct(symbol)
            except Exception as e:
                log.warning("[PAPER] quote failed for %s: %s", symbol, e)
        return None

    def circuit_limits(self, symbol):
        if symbol in self.circuits:
            return self.circuits[symbol]
        f = getattr(self.data, "circuit_limits", None)
        if f:
            try:
                return f(symbol)
            except Exception as e:
                log.warning("[PAPER] circuit limits failed for %s: %s", symbol, e)
        return None

    def daily_stats(self, symbol, day, days=14):
        f = getattr(self.data, "daily_stats", None)
        if not f:
            return None
        return f(symbol, day) if days == 14 else f(symbol, day, days)

    def available_margin(self):
        return None  # paper trades use no real margin, so the check is skipped

    def margin_per_share(self, symbol, side, price, qty):
        """Groww's real intraday margin per share (from the price source's Groww login), if there is one."""
        f = getattr(self.data, "margin_per_share", None)
        return f(symbol, side, price, qty) if f else None

    def candles(self, symbol, now, minutes=15):
        if not (self.data and hasattr(self.data, "candles")):
            return None
        return self.data.candles(symbol, now, minutes) if minutes != 15 else self.data.candles(symbol, now)

    def index_day_change(self):
        return self.data.index_day_change() if self.data and hasattr(self.data, "index_day_change") else None

    def index_change(self, minutes, now):
        return self.data.index_change(minutes, now) if self.data and hasattr(self.data, "index_change") else None

    def index_since_open(self):
        return self.data.index_since_open() if self.data and hasattr(self.data, "index_since_open") else None

    def avg_volume(self, symbol, now):
        return self.data.avg_volume(symbol, now) if self.data and hasattr(self.data, "avg_volume") else None

    def slot_volume(self, symbol, slot_start, now):
        return self.data.slot_volume(symbol, slot_start, now) if self.data and hasattr(self.data, "slot_volume") else None

    def market_order(self, symbol, side, qty, ref):
        oid = f"PAPER-{len(self.orders) + 1}"
        self.orders.append({"id": oid, "symbol": symbol, "side": side, "qty": qty, "ref": ref})
        self.positions[symbol] = self.positions.get(symbol, 0) + (qty if side == "BUY" else -qty)
        log.info("[PAPER] %s %s x%s", side, symbol, qty)
        return oid

    def stop_loss_order(self, symbol, side, qty, trigger, ref, limit=None):
        index = len(self.stops) + 1
        while f"PAPER-SL-{index}" in self.stops:
            index += 1
        oid = f"PAPER-SL-{index}"
        self.stops[oid] = {"symbol": symbol, "side": side, "qty": qty, "trigger": trigger, "status": "OPEN", "ref": ref}
        log.info("[PAPER] stop-loss %s %s x%s @ %.2f", side, symbol, qty, trigger)
        return oid

    def resolve_reference(self, ref):
        """The pretend order id sent with this reference, or None (like Groww's lookup by reference)."""
        for oid, s in self.stops.items():
            if ref and s.get("ref") == ref:
                return oid
        return next((o["id"] for o in self.orders if ref and o.get("ref") == ref), None)

    def trigger_stop(self, oid, price):
        """Test helper: pretend the stop-loss was hit."""
        s = self.stops[oid]
        s.update(status="EXECUTED", price=price)
        self.positions[s["symbol"]] += s["qty"] if s["side"] == "BUY" else -s["qty"]

    def restore(self, open_trades):
        """After a restart: rebuild the pretend positions and stop-loss orders of trades still open."""
        for t in open_trades:
            qty = t["qty"] if t["side"] == "BUY" else -t["qty"]
            self.positions[t["symbol"]] = self.positions.get(t["symbol"], 0) + qty
            if t.get("sl_order_id"):
                self.stops[t["sl_order_id"]] = {"symbol": t["symbol"], "side": "BUY" if t["side"] == "SELL" else "SELL",
                                                "qty": t["qty"], "trigger": t.get("sl_price"), "status": "OPEN"}

    def order_state(self, order_id):
        s = self.stops.get(order_id)
        if s:
            if s["status"] == "OPEN" and self.data and s.get("trigger"):
                # pretend Groww's stop-loss: it fills once the real price crosses the trigger
                try:
                    px = self.data.ltp(s["symbol"])
                except Exception:
                    px = None
                if px and (px >= s["trigger"] if s["side"] == "BUY" else px <= s["trigger"]):
                    self.trigger_stop(order_id, px)
            return s["status"], (s["qty"] if s["status"] == "EXECUTED" else 0), s.get("price", 0.0)
        if str(order_id).startswith("PAPER-SL"):
            return "OPEN", 0, 0.0  # a stop the paper broker doesn't know: never pretend it filled
        return "EXECUTED", 0, 0.0

    def cancel(self, order_id):
        s = self.stops.setdefault(order_id, {"symbol": "", "side": "", "qty": 0, "status": "OPEN"})
        if s["status"] == "OPEN":
            s["status"] = "CANCELLED"

    def wait_for_fill(self, order_id, seconds=15):
        o = next(o for o in self.orders if o["id"] == order_id)
        return o["qty"], 0.0  # 0 = unknown; the engine then uses the alert price

    def net_position(self, symbol):
        return self.positions.get(symbol, 0)


def make_broker(cfg):
    if cfg.dry_run:
        # Paper trading still reads real prices from Groww when keys are set (no orders are sent).
        has_keys = cfg.groww_api_key and (cfg.groww_totp_secret or cfg.groww_api_secret)
        return PaperBroker(cfg, data=GrowwBroker(cfg) if has_keys else None)
    return GrowwBroker(cfg)
