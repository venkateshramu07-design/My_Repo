"""Settings, read from environment variables (or a .env file next to this one)."""
import os
from dataclasses import dataclass
from datetime import time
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
    long_confirm_alerts: int = 3
    long_max_open: int = 1
    long_max_per_day: int = 1
    long_second_only_after_win: bool = True
    daily_loss_limit: float = 0.0   # ₹; 0 = off
    second_only_after_win: bool = False  # short side: a further short today only if the previous one closed in profit
    alert_interval_minutes: float = 15   # how often Chartink sends the alert
    decision_start: object = None        # alerts before this time are ignored for fresh / in-a-row checks
    long_pick_by_volume: bool = True
    p2_enabled: bool = False           # a second (priority 2) short scan on /webhook-p2/<secret>
    priority_wait_seconds: float = 30  # a priority-2 alert waits this long, so priority 1 picks first
    # "keep going until a loss": the first INITIAL_TRADES of the day are taken freely; after that one more at a
    # time (only when nothing is open), and none at all once a trade of that side has closed at a loss today.
    stop_after_loss: bool = False
    initial_trades: int = 2
    long_stop_after_loss: bool = False
    long_initial_trades: int = 1     # several longs ready at once: take the biggest volume surge first
    # the long side's own entry window; None = the same as ENTRY_START / ENTRY_END
    long_entry_start: object = None
    long_entry_end: object = None
    # size each trade with Groww's own intraday margin for that stock (its real leverage) instead of LEVERAGE
    margin_from_groww: bool = False
    # paper mode: pretend the Groww account holds this much margin (₹); trades that don't fit are skipped. 0 = no limit
    paper_capital: float = 0.0
    # a trade closes once its stock has been missing from this many alerts in a row (1 = the first alert without it)
    exit_after_missed: int = 1
    no_reentry_after_loss: bool = False   # no second trade today in a stock whose trade today lost (either side)
    # stretch = how far the stock already moved our way today (from yesterday's close), in units of its normal daily
    # range (average high-low of the last 14 days). Skip a signal above this; 0 = off
    short_max_stretch: float = 0.0
    long_max_stretch: float = 0.0
    # calm-market gate for shorts: no new short while Nifty's average daily range (high-low, last 10 days, in %) is
    # below this. Calm markets barely move, so shorts don't earn their charges. 0 = off
    short_min_nifty_range: float = 0.0
    # no long in a stock that already rose this much (%) over the last 5 trading days (up to yesterday's close). 0 = off
    long_max_run_5d: float = 0.0
    # no long when the 15-minute candle that triggered the alert closed below its open (a red signal candle)
    long_skip_red_candle: bool = False
    # break-even stop: once a trade is this % in profit, its stop-loss moves to entry + BREAKEVEN_LOCK_PCT. 0 = off
    breakeven_after_pct: float = 0.0
    breakeven_lock_pct: float = 0.05
    # profit target: close a trade as soon as it is this % in profit. 0 = off. A stock that hit its target is not
    # traded again that day
    profit_target_pct: float = 0.0
    # close a trade when its stock drops out of the alert. false = hold until the profit target, the stop-loss or
    # the square-off (target mode)
    exit_on_signal: bool = True
    # day profit target (₹): once today's P&L (booked + open, after charges) reaches this, close every open trade and
    # take no new trades today, so a good morning can't turn into a losing day. 0 = off
    day_profit_target: float = 0.0
    stretch_scores: bool = True   # work out each entry's stretch even when not filtering (shown, and tested by the Simulator)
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
            long_confirm_alerts=int(os.getenv("LONG_CONFIRM_ALERTS", "3")),
            long_max_open=_limit("LONG_MAX_OPEN", "1"),
            long_max_per_day=_limit("LONG_MAX_PER_DAY", "1"),
            long_second_only_after_win=_bool("LONG_SECOND_ONLY_AFTER_WIN", True),
        )
        # how often Chartink sends alerts; the signal timeout defaults to one interval + 1 minute
        cfg.alert_interval_minutes = float(os.getenv("ALERT_INTERVAL_MINUTES", "15"))
        cfg.exit_after_missed = int(os.getenv("EXIT_AFTER_MISSED_ALERTS", "1") or 1)
        cfg.no_reentry_after_loss = _bool("NO_REENTRY_AFTER_LOSS", False)
        cfg.short_max_stretch = float(os.getenv("SHORT_MAX_STRETCH", "0") or 0)
        cfg.long_max_stretch = float(os.getenv("LONG_MAX_STRETCH", "0") or 0)
        cfg.short_min_nifty_range = float(os.getenv("SHORT_MIN_NIFTY_RANGE", "0") or 0)
        cfg.long_max_run_5d = float(os.getenv("LONG_MAX_RUN_5D", "0") or 0)
        cfg.long_skip_red_candle = _bool("LONG_SKIP_RED_CANDLE", False)
        cfg.breakeven_after_pct = float(os.getenv("BREAKEVEN_AFTER_PCT", "0") or 0)
        cfg.breakeven_lock_pct = float(os.getenv("BREAKEVEN_LOCK_PCT", "0.05") or 0)
        cfg.profit_target_pct = float(os.getenv("PROFIT_TARGET_PCT", "0") or 0)
        cfg.exit_on_signal = _bool("EXIT_ON_SIGNAL", True)
        cfg.day_profit_target = float(os.getenv("DAY_PROFIT_TARGET", "0") or 0)
        cfg.second_only_after_win = _bool("SECOND_ONLY_AFTER_WIN", False)
        cfg.stop_after_loss = _bool("STOP_AFTER_LOSS", False)
        cfg.initial_trades = int(os.getenv("INITIAL_TRADES", "2"))
        cfg.long_stop_after_loss = _bool("LONG_STOP_AFTER_LOSS", False)
        cfg.long_initial_trades = int(os.getenv("LONG_INITIAL_TRADES", "1"))
        cfg.long_pick_by_volume = _bool("LONG_PICK_BY_VOLUME", True)
        cfg.p2_enabled = _bool("P2_ENABLED", False)
        cfg.priority_wait_seconds = float(os.getenv("PRIORITY_WAIT_SECONDS", "30") or 30)
        cfg.margin_from_groww = _bool("MARGIN_FROM_GROWW", False)
        cfg.paper_capital = float(os.getenv("PAPER_CAPITAL", "0") or 0)
        cfg.total_max_open = int(os.getenv("TOTAL_MAX_OPEN", "0") or 0)
        cfg.total_max_per_day = int(os.getenv("TOTAL_MAX_PER_DAY", "0") or 0)
        cfg.total_stop_after_loss = _bool("TOTAL_STOP_AFTER_LOSS", False)
        cfg.total_initial_trades = int(os.getenv("TOTAL_INITIAL_TRADES", "2").strip() or 2)   # 0 = never one at a time
        cfg.confirm_alerts = int(os.getenv("CONFIRM_ALERTS", "1") or 1)
        cfg.total_losses_allowed = int(os.getenv("TOTAL_LOSSES_ALLOWED", "1").strip() or 1)
        cfg.long_entry_start = _time("LONG_ENTRY_START", "00:00") if os.getenv("LONG_ENTRY_START", "").strip() else None
        cfg.long_entry_end = _time("LONG_ENTRY_END", "00:00") if os.getenv("LONG_ENTRY_END", "").strip() else None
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
        if (self.long_entry_start or self.entry_start) >= (self.long_entry_end or self.entry_end):
            raise ValueError("LONG_ENTRY_START must be before LONG_ENTRY_END")
        if self.max_open_trades < 1:
            raise ValueError("MAX_OPEN_TRADES must be at least 1")
        if self.max_trades_per_day < 1:
            raise ValueError("MAX_TRADES_PER_DAY must be at least 1")
        if self.long_confirm_alerts < 1 or self.long_max_open < 1 or self.long_max_per_day < 1:
            raise ValueError("LONG_CONFIRM_ALERTS, LONG_MAX_OPEN and LONG_MAX_PER_DAY must be at least 1")
        if self.daily_loss_limit < 0:
            raise ValueError("DAILY_LOSS_LIMIT can't be negative (0 turns it off)")
        if self.initial_trades < 1 or self.long_initial_trades < 1:
            raise ValueError("INITIAL_TRADES and LONG_INITIAL_TRADES must be at least 1")
        if self.total_losses_allowed < 1:
            raise ValueError("TOTAL_LOSSES_ALLOWED must be at least 1")
        if self.confirm_alerts < 1:
            raise ValueError("CONFIRM_ALERTS must be at least 1")
        if self.total_initial_trades < 0:
            raise ValueError("TOTAL_INITIAL_TRADES can't be negative (0 = no one-at-a-time step)")
        if self.short_max_stretch < 0 or self.long_max_stretch < 0:
            raise ValueError("SHORT_MAX_STRETCH and LONG_MAX_STRETCH can't be negative (0 = off)")
        if self.short_min_nifty_range < 0:
            raise ValueError("SHORT_MIN_NIFTY_RANGE can't be negative (0 = off)")
        if self.long_max_run_5d < 0:
            raise ValueError("LONG_MAX_RUN_5D can't be negative (0 = off)")
        if self.breakeven_after_pct < 0 or self.breakeven_lock_pct < 0:
            raise ValueError("BREAKEVEN_AFTER_PCT and BREAKEVEN_LOCK_PCT can't be negative (0 = off)")
        if self.breakeven_after_pct and self.breakeven_lock_pct >= self.breakeven_after_pct:
            raise ValueError("BREAKEVEN_LOCK_PCT must be below BREAKEVEN_AFTER_PCT")
        if self.day_profit_target < 0:
            raise ValueError("DAY_PROFIT_TARGET can't be negative (0 = off)")
        if self.profit_target_pct < 0:
            raise ValueError("PROFIT_TARGET_PCT can't be negative (0 = off)")
        if not self.exit_on_signal and not (self.profit_target_pct or self.stop_loss_pct):
            raise ValueError("EXIT_ON_SIGNAL=false needs a PROFIT_TARGET_PCT or a STOP_LOSS_PCT")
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
