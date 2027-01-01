"""Settings, read from environment variables (or a .env file next to this one)."""
import os
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
except ImportError:  # python-dotenv is optional
    pass


def _bool(name, default):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _timeout():
    """SIGNAL_TIMEOUT_MINUTES: minutes, empty = default (alert interval + 1), off / 0 = no timeout exit (0 is stored)."""
    raw = os.getenv("SIGNAL_TIMEOUT_MINUTES", "").strip().lower()
    if not raw:
        return None
    if raw in ("off", "none", "no", "false", "0"):
        return 0.0
    return float(raw)


NO_LIMIT = 999   # a trade limit set to 0 means no limit


def _limit(name, default):
    v = int(os.getenv(name, default) or 0)
    return NO_LIMIT if v <= 0 else v


def _time(name, default):
    h, m = os.getenv(name, default).strip().split(":")
    return time(int(h), int(m))


PICK_ORDERS = ("list", "fallen_most", "fallen_least", "volume", "day_volume", "model")


@dataclass
class Config:
    dry_run: bool
    trading_enabled: bool
    webhook_secret: str
    groww_api_key: str
    groww_totp_secret: str
    groww_api_secret: str
    side: str
    margin_per_trade: float
    leverage: float
    exchange: str
    entry_start: time
    entry_end: time
    square_off_time: time
    signal_timeout_minutes: float
    max_trades_per_day: int
    max_open_trades: int
    stop_loss_pct: float
    fresh_signal_only: bool
    max_prior_move_pct: float
    telegram_bot_token: str
    telegram_chat_id: str
    db_path: str
    long_enabled: bool = False
    daily_loss_limit: float = 0.0   # ₹; 0 = off
    second_only_after_win: bool = False  # short side: a further short today only if the previous one closed in profit
    alert_interval_minutes: float = 15   # how often Chartink sends the alert
    decision_start: object = None        # alerts before this time are ignored for fresh / in-a-row checks
    # "keep going until a loss": the first INITIAL_TRADES of the day are taken freely; after that one more at a
    # time (only when nothing is open), and none at all once a trade of that side has closed at a loss today.
    stop_after_loss: bool = False
    initial_trades: int = 2
    # size each trade with Groww's own intraday margin for that stock (its real leverage) instead of LEVERAGE
    margin_from_groww: bool = False
    margin_from_balance: bool = False   # MARGIN_FROM_BALANCE: margin per trade = Groww free margin / open slots left
    # paper mode: pretend the Groww account holds this much margin (₹); trades that don't fit are skipped. 0 = no limit
    paper_capital: float = 0.0
    # a trade closes once its stock has been missing from this many alerts in a row (1 = the first alert without it)
    exit_after_missed: int = 1
    no_reentry_after_loss: bool = False   # no second trade today in a stock whose trade today lost (either side)
    risk_within_loss_limit: bool = False  # no entry if the stop-losses of all open trades + this one could pass the loss limit
    # several stocks ready at once: which first. list = Chartink's order; fallen_most / fallen_least = moved most /
    # least our way today (shorts: fallen, longs: risen); volume = biggest volume surge;
    # day_volume = most shares traded today so far (like Chartink's Volume column)
    pick_order: str = "list"
    stop_after_profit: float = 0.0   # no new trades once today's booked P&L reaches this (0 = off)
    profit_lock: float = 0.0   # close everything and stop for the day once today's P&L (booked + open) reaches this
    target_pct: float = 0.0   # close a trade once its price has moved this % our way from the entry (0 = off)
    max_hold_minutes: float = 0.0   # close a trade this many minutes after its entry (0 = off)
    first_one_each_side: bool = False   # long on: 1 trade per side until the day's first trade closes
    max_stretch: float = 0.0   # skip a stock that already moved this many normal daily ranges our way today (0 = off)
    circuit_gap_pct: float = 1.0   # skip a stock within this % of the circuit we'd trade into (lower for shorts)
    skip_circuit_touched: bool = False   # also skip a stock whose price touched that circuit at any time today
    circuit_checks: bool = True   # Simulator's every-signal run turns this off so circuit skips show as missed
    skip_lower_circuit_days: int = 0     # skip a stock that hit its lower circuit on any of the last N trading days (0 = off)
    short_nifty_below: object = None     # no new shorts while Nifty is down more than this % today, e.g. -0.5 (None = off)
    max_alert_stocks: int = 0            # no new entries from an alert listing more than this many stocks (0 = off)
    regime_lookback: int = 0             # trade only while the scan's last N finished signals made money together (0 = off)
    model_min_score: object = None       # PICK_ORDER=model: skip signals the model expects to make less than this ₹ (None = off)
    long_max_rise5: float = 0.0          # LONG_MAX_5DAY_RISE: skip a long whose stock rose this % or more over the last 5 days (0 = off)
    long_breakeven_at: float = 0.0       # LONG_BREAKEVEN_AT: once a long was up this %, close it if it falls back to the entry
    long_trail_pct: float = 0.0          # LONG_TRAIL_PCT: once a long was up this %, close it this % below its best price
    short_model_min: object = None       # SHORT_MODEL_MIN: skip shorts the short trade model expects below this ₹ (None = off)
    long_model_min: object = None        # LONG_MODEL_MIN: skip longs the long trade model expects below this ₹ (None = off)
    long_profit_lock: object = None      # LONG_PROFIT_LOCK: the paper longs' own profit lock (None = PROFIT_LOCK, 0 = off)
    profit_lock_all: bool = False        # PROFIT_LOCK_STOPS_ALL: once the short side's PROFIT_LOCK is reached, the paper longs stop too
    long_paper: bool = False             # LONG_PAPER: the long side trades on paper only, beside the short side
    paper_trial_start: str = ""          # PAPER_TRIAL_START=YYYY-MM-DD: automatic paper-trial checks from that day ("" = off)
    paper_trial_days: int = 10           # trading days in the paper trial before the go-live verdict
    paper_trial_min_trades: int = 100    # closed paper trades needed before READY (review 31 Dec: at least 100)
    record_features: bool = False        # describe every entry with the signal model's numbers (the Simulator sets it)
    # long side only: its own entry window (None = ENTRY_START / ENTRY_END) and its own open-trade limit
    # (0 = shares TOTAL_MAX_OPEN with the shorts; >0 = up to this many longs open, not counted in TOTAL_MAX_OPEN)
    long_entry_start: object = None
    long_entry_end: object = None
    long_max_open: int = 0
    total_max_open: int = 0       # long + short open at the same time; 0 = only the per-side limits
    total_max_per_day: int = 0    # long + short trades a day; 0 = only the per-side limits
    # "keep going until a loss" for long + short together: the first TOTAL_INITIAL_TRADES of the day freely, then
    # one more at a time (only when nothing is open, and the last one closed in profit), none once any trade lost
    total_stop_after_loss: bool = False
    total_initial_trades: int = 2
    total_losses_allowed: int = 1   # with TOTAL_STOP_AFTER_LOSS: stop once this many trades closed at a loss today
    confirm_alerts: int = 1       # short side: enter after the stock is in this many alerts in a row

    @classmethod
    def from_env(cls):
        db = os.getenv("DB_PATH", "data/trades.db")
        if not os.path.isabs(db):
            db = str(Path(__file__).parent / db)
        cfg = cls(
            dry_run=_bool("DRY_RUN", True),
            trading_enabled=_bool("TRADING_ENABLED", True),
            webhook_secret=os.getenv("WEBHOOK_SECRET", ""),
            groww_api_key=os.getenv("GROWW_API_KEY", ""),
            groww_totp_secret=os.getenv("GROWW_TOTP_SECRET", ""),
            groww_api_secret=os.getenv("GROWW_API_SECRET", ""),
            side=os.getenv("SIDE", "SELL").strip().upper(),
            margin_per_trade=float(os.getenv("MARGIN_PER_TRADE", "25000")),
            leverage=float(os.getenv("LEVERAGE", "5")),
            exchange=os.getenv("EXCHANGE", "NSE").strip().upper(),
            entry_start=_time("ENTRY_START", "09:40"),
            entry_end=_time("ENTRY_END", "11:30"),
            square_off_time=_time("SQUARE_OFF_TIME", "15:15"),
            signal_timeout_minutes=_timeout(),
            max_trades_per_day=_limit("MAX_TRADES_PER_DAY", "4"),
            max_open_trades=_limit("MAX_OPEN_TRADES", "2"),
            stop_loss_pct=float(os.getenv("STOP_LOSS_PCT", "2")),
            fresh_signal_only=_bool("FRESH_SIGNAL_ONLY", True),
            max_prior_move_pct=float(os.getenv("MAX_PRIOR_MOVE_PCT", "0")),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            db_path=db,
            long_enabled=_bool("LONG_ENABLED", False),
        )
        # how often Chartink sends alerts; the signal timeout defaults to one interval + 1 minute
        cfg.alert_interval_minutes = float(os.getenv("ALERT_INTERVAL_MINUTES", "15"))
        cfg.exit_after_missed = int(os.getenv("EXIT_AFTER_MISSED_ALERTS", "1") or 1)
        cfg.no_reentry_after_loss = _bool("NO_REENTRY_AFTER_LOSS", False)
        cfg.risk_within_loss_limit = _bool("RISK_WITHIN_LOSS_LIMIT", False)
        cfg.second_only_after_win = _bool("SECOND_ONLY_AFTER_WIN", False)
        cfg.stop_after_loss = _bool("STOP_AFTER_LOSS", False)
        cfg.initial_trades = int(os.getenv("INITIAL_TRADES", "2"))
        cfg.margin_from_groww = _bool("MARGIN_FROM_GROWW", False)
        cfg.margin_from_balance = _bool("MARGIN_FROM_BALANCE", False)
        cfg.paper_capital = float(os.getenv("PAPER_CAPITAL", "0") or 0)
        cfg.total_max_open = int(os.getenv("TOTAL_MAX_OPEN", "0") or 0)
        cfg.total_max_per_day = int(os.getenv("TOTAL_MAX_PER_DAY", "0") or 0)
        cfg.total_stop_after_loss = _bool("TOTAL_STOP_AFTER_LOSS", False)
        cfg.total_initial_trades = int(os.getenv("TOTAL_INITIAL_TRADES", "2").strip() or 2)   # 0 = never one at a time
        cfg.confirm_alerts = int(os.getenv("CONFIRM_ALERTS", "1") or 1)
        cfg.total_losses_allowed = int(os.getenv("TOTAL_LOSSES_ALLOWED", "1").strip() or 1)
        cfg.status_times = tuple(time(int(h), int(m)) for h, m in
                                 (x.strip().split(":") for x in os.getenv("STATUS_TIMES", "").split(",") if x.strip()))
        cfg.pick_order = (os.getenv("PICK_ORDER", "list").strip().lower() or "list")
        raw = os.getenv("STOP_AFTER_PROFIT", "").strip()
        cfg.stop_after_profit = float(raw) if raw else 0.0   # 0 = off
        cfg.first_one_each_side = _bool("FIRST_ONE_EACH_SIDE", False)
        raw = os.getenv("PROFIT_LOCK", "").strip()
        cfg.profit_lock = float(raw) if raw else 0.0   # 0 = off
        raw = os.getenv("TARGET_PCT", "").strip()
        cfg.target_pct = float(raw) if raw else 0.0   # 0 = off
        raw = os.getenv("MAX_HOLD_MINUTES", "").strip()
        cfg.max_hold_minutes = float(raw) if raw else 0.0   # 0 = off
        raw = os.getenv("CIRCUIT_GAP_PCT", "").strip()
        cfg.circuit_gap_pct = float(raw) if raw else 1.0
        cfg.skip_circuit_touched = _bool("SKIP_CIRCUIT_TOUCHED", False)
        cfg.skip_lower_circuit_days = int(os.getenv("SKIP_LOWER_CIRCUIT_DAYS", "0").strip() or 0)
        raw = os.getenv("SHORT_NIFTY_BELOW", "").strip().lower()
        cfg.short_nifty_below = float(raw) if raw not in ("", "off", "none") else None
        cfg.max_alert_stocks = int(os.getenv("MAX_ALERT_STOCKS", "0").strip() or 0)
        cfg.regime_lookback = int(os.getenv("REGIME_LOOKBACK", "0").strip() or 0)
        raw = os.getenv("MODEL_MIN_SCORE", "").strip().lower()
        cfg.model_min_score = float(raw) if raw not in ("", "off", "none") else None
        cfg.long_paper = _bool("LONG_PAPER", False)
        cfg.long_max_rise5 = float(os.getenv("LONG_MAX_5DAY_RISE", "0").strip() or 0)
        cfg.long_breakeven_at = float(os.getenv("LONG_BREAKEVEN_AT", "0").strip() or 0)
        cfg.long_trail_pct = float(os.getenv("LONG_TRAIL_PCT", "0").strip() or 0)
        raw = os.getenv("LONG_MODEL_MIN", "").strip().lower()
        cfg.long_model_min = float(raw) if raw not in ("", "off", "none") else None
        raw = os.getenv("SHORT_MODEL_MIN", "").strip().lower()
        cfg.short_model_min = float(raw) if raw not in ("", "off", "none") else None
        raw = os.getenv("LONG_PROFIT_LOCK", "").strip()
        cfg.long_profit_lock = float(raw) if raw else None
        cfg.profit_lock_all = _bool("PROFIT_LOCK_STOPS_ALL", False)
        cfg.paper_trial_start = os.getenv("PAPER_TRIAL_START", "").strip()
        cfg.paper_trial_days = int(os.getenv("PAPER_TRIAL_DAYS", "10").strip() or 10)
        cfg.paper_trial_min_trades = int(os.getenv("PAPER_TRIAL_MIN_TRADES", "100").strip() or 0)
        cfg.long_entry_start = _time("LONG_ENTRY_START", "09:15") if os.getenv("LONG_ENTRY_START", "").strip() else None
        cfg.long_entry_end = _time("LONG_ENTRY_END", "15:00") if os.getenv("LONG_ENTRY_END", "").strip() else None
        cfg.long_max_open = int(os.getenv("LONG_MAX_OPEN", "0").strip() or 0)
        raw = os.getenv("MAX_STRETCH", "").strip()
        cfg.max_stretch = float(raw) if raw else 0.0   # 0 = off
        cfg.ready_time = _time("READY_TIME", "00:00") if os.getenv("READY_TIME", "").strip() else None
        cfg.decision_start = _time("DECISION_START", "00:00") if os.getenv("DECISION_START", "").strip() else None
        if cfg.signal_timeout_minutes is None:   # not set: one alert interval + 1 minute
            cfg.signal_timeout_minutes = cfg.alert_interval_minutes + 1
        # default: 12% of the margin per trade (₹3,000 at ₹25,000); DAILY_LOSS_LIMIT=0 turns it off
        raw = os.getenv("DAILY_LOSS_LIMIT", "").strip()
        cfg.daily_loss_limit = float(raw) if raw else round(0.12 * cfg.margin_per_trade, 2)
        cfg.validate()
        return cfg

    @property
    def timeout_minutes(self):
        """The no-alert timeout as it really works: with EXIT_AFTER_MISSED_ALERTS above 1, a trade also waits that
        many alert intervals with no alert at all (Chartink sends nothing when no stock matches). 0 = off."""
        if not self.signal_timeout_minutes:
            return 0
        return self.signal_timeout_minutes + (max(1, self.exit_after_missed) - 1) * self.alert_interval_minutes

    def validate(self):
        import math
        bad = [k.upper() for k, v in vars(self).items()
               if isinstance(v, float) and not math.isfinite(v)]
        if bad:
            raise ValueError(f"{', '.join(bad)} must be a number (got nan/inf)")
        if len(self.webhook_secret) < 16 or self.webhook_secret.startswith("change-me"):
            raise ValueError("Set WEBHOOK_SECRET to a random string of at least 16 characters")
        if self.side not in ("BUY", "SELL"):
            raise ValueError("SIDE must be BUY or SELL")
        if self.exchange not in ("NSE", "BSE"):
            raise ValueError("EXCHANGE must be NSE or BSE")
        if self.margin_per_trade <= 0 or self.leverage <= 0:
            raise ValueError("MARGIN_PER_TRADE and LEVERAGE must be positive")
        if self.stop_loss_pct < 0:
            raise ValueError("STOP_LOSS_PCT can't be negative (0 turns it off)")
        if self.entry_start >= self.entry_end:
            raise ValueError("ENTRY_START must be before ENTRY_END")
        if self.max_open_trades < 1:
            raise ValueError("MAX_OPEN_TRADES must be at least 1")
        if self.max_trades_per_day < 1:
            raise ValueError("MAX_TRADES_PER_DAY must be at least 1")
        if self.daily_loss_limit < 0:
            raise ValueError("DAILY_LOSS_LIMIT can't be negative (0 turns it off)")
        if not (0 <= self.long_breakeven_at <= 20 and 0 <= self.long_trail_pct <= 20):
            raise ValueError("LONG_BREAKEVEN_AT and LONG_TRAIL_PCT must be between 0 (off) and 20, e.g. 1")
        if not 0 <= self.long_max_rise5 <= 100:
            raise ValueError("LONG_MAX_5DAY_RISE must be between 0 (off) and 100, e.g. 7")
        if self.long_profit_lock is not None and self.long_profit_lock < 0:
            raise ValueError("LONG_PROFIT_LOCK can't be negative (0 turns it off)")
        if self.profit_lock < 0:
            raise ValueError("PROFIT_LOCK can't be negative (0 turns it off)")
        if self.short_nifty_below is not None and not -10 <= self.short_nifty_below <= 10:
            raise ValueError("SHORT_NIFTY_BELOW must be between -10 and 10 (empty = off), e.g. -0.5")
        if self.paper_trial_start:
            try:
                datetime.strptime(self.paper_trial_start, "%Y-%m-%d")
            except ValueError:
                raise ValueError("PAPER_TRIAL_START must be a date like 2026-12-21 (empty = off)")
        if not 1 <= self.paper_trial_days <= 60:
            raise ValueError("PAPER_TRIAL_DAYS must be 1 to 60")
        if not 0 <= self.regime_lookback <= 20:
            raise ValueError("REGIME_LOOKBACK must be 0 (off) to 20")
        if not 0 <= self.max_alert_stocks <= 100:
            raise ValueError("MAX_ALERT_STOCKS must be 0 (off) to 100")
        if not 0 <= self.skip_lower_circuit_days <= 20:
            raise ValueError("SKIP_LOWER_CIRCUIT_DAYS must be 0 (off) to 20")
        if not 0 <= self.target_pct < 100:
            raise ValueError("TARGET_PCT must be between 0 and 100 (0 turns it off)")
        if not 0 <= self.max_hold_minutes <= 400:
            raise ValueError("MAX_HOLD_MINUTES must be 0 (off) to 400")
        if not 0 <= self.long_max_open <= 20:
            raise ValueError("LONG_MAX_OPEN must be 0 (share TOTAL_MAX_OPEN) to 20")
        if (self.long_entry_start or self.entry_start) >= (self.long_entry_end or self.entry_end):
            raise ValueError("LONG_ENTRY_START must be before LONG_ENTRY_END")
        if not 0 <= self.circuit_gap_pct < 20:
            raise ValueError("CIRCUIT_GAP_PCT must be between 0 and 20")
        if self.max_stretch < 0:
            raise ValueError("MAX_STRETCH can't be negative (0 turns it off)")
        if self.pick_order not in PICK_ORDERS:
            raise ValueError(f"PICK_ORDER must be one of {', '.join(PICK_ORDERS)}")
        if self.initial_trades < 1:
            raise ValueError("INITIAL_TRADES must be at least 1")
        if self.total_losses_allowed < 1:
            raise ValueError("TOTAL_LOSSES_ALLOWED must be at least 1")
        if self.confirm_alerts < 1:
            raise ValueError("CONFIRM_ALERTS must be at least 1")
        if self.total_initial_trades < 0:
            raise ValueError("TOTAL_INITIAL_TRADES can't be negative (0 = no one-at-a-time step)")
        if self.exit_after_missed < 1:
            raise ValueError("EXIT_AFTER_MISSED_ALERTS must be at least 1")
        if self.alert_interval_minutes < 1:
            raise ValueError("ALERT_INTERVAL_MINUTES must be at least 1")
        if self.signal_timeout_minutes < 0:
            raise ValueError("SIGNAL_TIMEOUT_MINUTES must be positive, or off")
        if not self.dry_run and not self.groww_api_key:
            raise ValueError("GROWW_API_KEY is required when DRY_RUN=false")
        if not self.dry_run and not (self.groww_totp_secret or self.groww_api_secret):
            raise ValueError("Set GROWW_TOTP_SECRET or GROWW_API_SECRET when DRY_RUN=false")
