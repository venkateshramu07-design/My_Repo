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
    quality_scores: bool = True          # score each fresh short signal (see quality.py)
    min_quality_score: int = 0           # 0 = take any fresh signal; 5 = only signals scoring 5/6 or more
    min_quality_score_long: int = 0      # the same for the long side
    # exits (short side; LONG_* for the long side). TARGET_PCT=0 = no profit target.
    # SIGNAL_EXIT=false: hold the trade when Chartink drops the stock; exit only on target, stop, TIME_EXIT or square-off.
    target_pct: float = 0.0
    signal_exit: bool = True
    time_exit: object = None
    long_target_pct: float = 0.0
    long_stop_loss_pct: float = None
    long_signal_exit: bool = True
    long_time_exit: object = None
    # share of the position booked at the target (1 = close it all). Below 1: the rest gets a stop at the entry
    # price and is closed when Chartink drops the stock (the trend is over).
    target_book: float = 1.0
    long_target_book: float = 1.0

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
            signal_timeout_minutes=float(os.getenv("SIGNAL_TIMEOUT_MINUTES", "0") or 0),
            max_trades_per_day=int(os.getenv("MAX_TRADES_PER_DAY", "4")),
            max_open_trades=int(os.getenv("MAX_OPEN_TRADES", "2")),
            stop_loss_pct=float(os.getenv("STOP_LOSS_PCT", "2")),
            fresh_signal_only=_bool("FRESH_SIGNAL_ONLY", True),
            max_prior_move_pct=float(os.getenv("MAX_PRIOR_MOVE_PCT", "0")),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            db_path=db,
            long_enabled=_bool("LONG_ENABLED", False),
            long_confirm_alerts=int(os.getenv("LONG_CONFIRM_ALERTS", "3")),
            long_max_open=int(os.getenv("LONG_MAX_OPEN", "1")),
            long_max_per_day=int(os.getenv("LONG_MAX_PER_DAY", "1")),
            long_second_only_after_win=_bool("LONG_SECOND_ONLY_AFTER_WIN", True),
        )
        # how often Chartink sends alerts; the signal timeout defaults to one interval + 1 minute
        cfg.alert_interval_minutes = float(os.getenv("ALERT_INTERVAL_MINUTES", "15"))
        cfg.second_only_after_win = _bool("SECOND_ONLY_AFTER_WIN", False)
        cfg.quality_scores = _bool("QUALITY_SCORES", True)
        cfg.min_quality_score = int(os.getenv("MIN_QUALITY_SCORE", "0") or 0)
        cfg.min_quality_score_long = int(os.getenv("MIN_QUALITY_SCORE_LONG", "0") or 0)
        cfg.target_pct = float(os.getenv("TARGET_PCT", "0") or 0)
        cfg.signal_exit = _bool("SIGNAL_EXIT", True)
        cfg.time_exit = _time("TIME_EXIT", "00:00") if os.getenv("TIME_EXIT", "").strip() else None
        cfg.long_target_pct = float(os.getenv("LONG_TARGET_PCT", "0") or 0)
        raw_sl = os.getenv("LONG_STOP_LOSS_PCT", "").strip()
        cfg.long_stop_loss_pct = float(raw_sl) if raw_sl else cfg.stop_loss_pct
        cfg.long_signal_exit = _bool("LONG_SIGNAL_EXIT", True)
        cfg.long_time_exit = _time("LONG_TIME_EXIT", "00:00") if os.getenv("LONG_TIME_EXIT", "").strip() else None
        cfg.target_book = float(os.getenv("TARGET_BOOK", "1") or 1)
        cfg.long_target_book = float(os.getenv("LONG_TARGET_BOOK", "1") or 1)
        cfg.decision_start = _time("DECISION_START", "00:00") if os.getenv("DECISION_START", "").strip() else None
        if not cfg.signal_timeout_minutes:
            cfg.signal_timeout_minutes = cfg.alert_interval_minutes + 1
        # default: 12% of the margin per trade (₹3,000 at ₹25,000); DAILY_LOSS_LIMIT=0 turns it off
        raw = os.getenv("DAILY_LOSS_LIMIT", "").strip()
        cfg.daily_loss_limit = float(raw) if raw else round(0.12 * cfg.margin_per_trade, 2)
        cfg.validate()
        return cfg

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
        if self.max_open_trades < 1:
            raise ValueError("MAX_OPEN_TRADES must be at least 1")
        if self.max_trades_per_day < 1:
            raise ValueError("MAX_TRADES_PER_DAY must be at least 1")
        if self.long_confirm_alerts < 1 or self.long_max_open < 1 or self.long_max_per_day < 1:
            raise ValueError("LONG_CONFIRM_ALERTS, LONG_MAX_OPEN and LONG_MAX_PER_DAY must be at least 1")
        if self.daily_loss_limit < 0:
            raise ValueError("DAILY_LOSS_LIMIT can't be negative (0 turns it off)")
        if not (0 <= self.min_quality_score <= 6 and 0 <= self.min_quality_score_long <= 6):
            raise ValueError("MIN_QUALITY_SCORE and MIN_QUALITY_SCORE_LONG must be between 0 and 6")
        if self.target_pct < 0 or self.long_target_pct < 0 or (self.long_stop_loss_pct or 0) < 0:
            raise ValueError("TARGET_PCT, LONG_TARGET_PCT and LONG_STOP_LOSS_PCT can't be negative")
        if not (0 < self.target_book <= 1 and 0 < self.long_target_book <= 1):
            raise ValueError("TARGET_BOOK and LONG_TARGET_BOOK must be above 0 and at most 1")
        for name, on, tgt, sl in (("short", self.signal_exit, self.target_pct, self.stop_loss_pct),
                                  ("long", self.long_signal_exit, self.long_target_pct,
                                   self.stop_loss_pct if self.long_stop_loss_pct is None else self.long_stop_loss_pct)):
            if not on and not (tgt and sl):
                raise ValueError(f"{name} side: with the signal exit off, set both a target and a stop-loss")
        if self.alert_interval_minutes < 1:
            raise ValueError("ALERT_INTERVAL_MINUTES must be at least 1")
        if self.signal_timeout_minutes <= 0:
            raise ValueError("SIGNAL_TIMEOUT_MINUTES must be positive")
        if not self.dry_run and not self.groww_api_key:
            raise ValueError("GROWW_API_KEY is required when DRY_RUN=false")
        if not self.dry_run and not (self.groww_totp_secret or self.groww_api_secret):
            raise ValueError("Set GROWW_TOTP_SECRET or GROWW_API_SECRET when DRY_RUN=false")
