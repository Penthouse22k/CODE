# app.py
import base64
import ctypes
import json
import math
import msvcrt
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Optional

import websocket

from param_manager import PARAM_MANAGER
from runtime_store import RuntimeStore
from signal_router import route_trade_signal
from sr_engine import SREngine
from trade_executor import TradeExecutor


# =============================================================================
# CONFIG
# =============================================================================

DEVTOOLS_HOST = "127.0.0.1"
DEVTOOLS_PORT = 9222
DEVTOOLS_JSON_URL = f"http://{DEVTOOLS_HOST}:{DEVTOOLS_PORT}/json"

HTTP_TIMEOUT_SECONDS = 3.0
RECONNECT_DELAY_SECONDS = 2.0
PING_INTERVAL_SECONDS = 20
PING_TIMEOUT_SECONDS = 10

CONTROL_EVENT_PREVIEW_CHARS = 200

TARGET_SOCKET_HINTS = (
    "socket.io",
    "websocket",
    "wss://",
    "ws://",
    "demo-api",
    "market",
    "pocketoption",
    "pocket-option",
    "api",
)

IGNORE_SOCKET_HINTS = (
    "google-analytics",
    "analytics",
    "telemetry",
    "hotjar",
    "sentry",
)

MARKET_SOCKET_HINTS = (
    ".po.market",
    "po.market",
    "demo-api",
    "api-eu",
    "api-us",
)


# =============================================================================
# ANSI / CONSOLE
# =============================================================================

class Ansi:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    BRIGHT_RED = "\033[91m"
    BRIGHT_GREEN = "\033[92m"
    BRIGHT_YELLOW = "\033[93m"
    BRIGHT_BLUE = "\033[94m"
    BRIGHT_MAGENTA = "\033[95m"
    BRIGHT_CYAN = "\033[96m"


def enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def c(text: str, color: str) -> str:
    return f"{color}{text}{Ansi.RESET}"


# =============================================================================
# HELPERS
# =============================================================================

def detect_po_mode(url: str) -> str:
    lowered = (url or "").lower()
    if "/cabinet/demo-quick-high-low/" in lowered or "/cabinet/demo-high-low/" in lowered:
        return "DEMO"
    if "/cabinet/quick-high-low/" in lowered or "/cabinet/high-low/" in lowered:
        return "LIVE"
    if "/cabinet/" in lowered:
        return "CABINET"
    return "UNKNOWN"


def safe_json_preview(value: Any, limit: int = CONTROL_EVENT_PREVIEW_CHARS) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False)
    except Exception:
        rendered = str(value)
    if len(rendered) > limit:
        return rendered[:limit] + "..."
    return rendered


def to_float(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def item_looks_like_candle(item: Any) -> bool:
    if isinstance(item, dict):
        has_open = "open" in item or "o" in item
        has_high = "high" in item or "h" in item
        has_low = "low" in item or "l" in item
        has_close = "close" in item or "c" in item
        has_time = "time" in item or "ts" in item or "timestamp" in item
        return has_time and has_open and has_high and has_low and has_close

    if isinstance(item, (list, tuple)) and len(item) >= 5:
        return (
            to_float(item[0]) is not None
            and to_float(item[1]) is not None
            and to_float(item[2]) is not None
            and to_float(item[3]) is not None
            and to_float(item[4]) is not None
        )

    return False


def items_look_like_candles(items: list[Any]) -> bool:
    checked = 0
    for item in items:
        if item is None:
            continue
        checked += 1
        if item_looks_like_candle(item):
            return True
        if checked >= 10:
            break
    return False


def looks_numeric_triplet(item: Any) -> bool:
    if not isinstance(item, (list, tuple)) or len(item) != 3:
        return False
    return (
        isinstance(item[0], str)
        and to_float(item[1]) is not None
        and to_float(item[2]) is not None
    )


def normalize_ts(raw_ts: float) -> float:
    if raw_ts > 10_000_000_000:
        return raw_ts / 1000.0
    return raw_ts


def infer_price_step(price: Optional[float]) -> float:
    if price is None:
        return 0.00001
    rendered = f"{float(price):.10f}".rstrip("0")
    if "." not in rendered:
        return 0.01
    decimals = len(rendered.split(".")[1])
    decimals = max(2, min(decimals, 6))
    return 10 ** (-decimals)


def step_decimals(step: float) -> int:
    rendered = f"{step:.10f}".rstrip("0")
    if "." not in rendered:
        return 0
    return len(rendered.split(".")[1])


def format_price(value: float, step: float) -> str:
    return f"{float(value):.{step_decimals(step)}f}"


def get_params() -> Any:
    return PARAM_MANAGER.get()


def get_param(name: str, default: Any) -> Any:
    params = get_params()
    return getattr(params, name, default)


def get_bool_param(name: str, default: bool) -> bool:
    value = get_param(name, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def candle_seconds() -> int:
    return max(1, int(get_param("candle_seconds", 15)))


def candle_close_grace_seconds() -> float:
    return max(0.0, float(get_param("candle_close_grace_seconds", 0.20)))


def max_candles() -> int:
    return max(10, int(get_param("max_candles", 2000)))


def persisted_candle_limit() -> int:
    return max(max_candles(), int(get_param("persisted_candle_limit", max_candles())))


def status_print_interval_seconds() -> float:
    return max(0.1, float(get_param("status_print_interval_seconds", 1.0)))


def state_flush_interval_seconds() -> float:
    return max(0.25, float(get_param("state_flush_interval_seconds", 1.0)))


def trend_swing_left_bars() -> int:
    return max(1, int(get_param("trend_swing_left_bars", 2)))


def trend_swing_right_bars() -> int:
    return max(1, int(get_param("trend_swing_right_bars", 2)))


def replace_shelf_on_continuation_break() -> bool:
    return get_bool_param("replace_shelf_on_continuation_break", True)


def entry_same_setup_cooldown_candles() -> int:
    return max(1, int(get_param("entry_same_setup_cooldown_candles", 2)))


def trades_per_signal() -> int:
    return max(1, min(10, int(get_param("trades_per_signal", 1))))


def reverse_trade_side_enabled() -> bool:
    return get_bool_param("reverse_trade_side", False)


def sr_router_log_decisions_enabled() -> bool:
    return get_bool_param("sr_router_log_decisions", True)


def trend_min_leg_points() -> float:
    return max(0.0, float(get_param("trend_min_leg_points", 0.0)))


def trend_max_leg_points() -> float:
    return max(0.0, float(get_param("trend_max_leg_points", 0.0)))


def persist_runtime_state_enabled() -> bool:
    return get_bool_param("persist_runtime_state", True)


def event_log_enabled() -> bool:
    return get_bool_param("event_log_enabled", True)


def project_root() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def runtime_state_dir() -> str:
    configured = str(get_param("runtime_state_dir", "runtime_data") or "runtime_data")
    if os.path.isabs(configured):
        return configured
    return os.path.join(project_root(), configured)


RUNTIME_STATE_SCHEMA_VERSION = 2


class SingleInstanceGuard:
    def __init__(self, lock_path: str) -> None:
        self.lock_path = lock_path
        self._handle: Optional[Any] = None
        self._locked = False

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        handle = open(self.lock_path, "a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()

        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            return False

        self._handle = handle
        self._locked = True
        return True

    def close(self) -> None:
        if self._handle is None:
            return

        try:
            if self._locked:
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            self._locked = False
            self._handle.close()
            self._handle = None


def candle_to_dict(candle: "Candle") -> dict[str, Any]:
    return {
        "asset": candle.asset,
        "start_ts": candle.start_ts,
        "open": candle.open,
        "high": candle.high,
        "low": candle.low,
        "close": candle.close,
        "tick_count": candle.tick_count,
        "synthetic": candle.synthetic,
    }


def candle_from_dict(payload: Any) -> Optional["Candle"]:
    if not isinstance(payload, dict):
        return None

    asset = str(payload.get("asset", "") or "").strip()
    start_ts = to_float(payload.get("start_ts"))
    open_price = to_float(payload.get("open"))
    high_price = to_float(payload.get("high"))
    low_price = to_float(payload.get("low"))
    close_price = to_float(payload.get("close"))

    if (
        not asset
        or start_ts is None
        or open_price is None
        or high_price is None
        or low_price is None
        or close_price is None
    ):
        return None

    return Candle(
        asset=asset,
        start_ts=start_ts,
        open=open_price,
        high=high_price,
        low=low_price,
        close=close_price,
        tick_count=max(0, int(payload.get("tick_count", 0))),
        synthetic=bool(payload.get("synthetic", False)),
    )


# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class Candle:
    asset: str
    start_ts: float
    open: float
    high: float
    low: float
    close: float
    tick_count: int = 1
    synthetic: bool = False


@dataclass
class Signal:
    asset: str
    side: str
    base_side: str
    expiry: str
    price: float
    candle_start_ts: float
    reason: str
    mode: str
    phase: str
    entry_source: str = "TREND_CONTINUATION"
    route_mode: str = "LEGACY"
    route_reason: str = "trend_signal"
    sr_state: str = "UNKNOWN"
    sr_reference_source: str = "NONE"
    trigger_price: Optional[float] = None
    shelf_price: Optional[float] = None
    shelf_side: str = "NONE"
    shelf_source: str = "NONE"
    pullback_ratio: float = 0.0
    last_break_direction: str = "NONE"
    leg_start_ts: Optional[float] = None
    leg_direction: str = "NONE"
    leg_break_price: Optional[float] = None
    leg_extreme_price: Optional[float] = None
    leg_points: float = 0.0
    support_distance_points: Optional[float] = None
    resistance_distance_points: Optional[float] = None
    nearest_support_price: Optional[float] = None
    nearest_resistance_price: Optional[float] = None
    armed: bool = False
    flags: dict[str, bool] = field(default_factory=dict)


@dataclass
class SignalIntent:
    side: str
    base_side: str
    reason: str
    entry_source: str
    route_mode: str
    route_reason: str
    sr_state: str
    sr_reference_source: str = "NONE"
    trigger_price: Optional[float] = None


@dataclass
class ArmedSRReversal:
    signal: Signal
    setup_key: str


@dataclass
class AssetRuntime:
    engine: "CandleEngine"
    trend: "TrendEngine"
    sr: "SREngine"
    active_session_id: int = -1
    session_ids_seen: set[int] = field(default_factory=set)
    history_loaded: bool = False
    data_loaded: bool = False
    last_signal_key: Optional[str] = None
    last_signal_setup_key: Optional[str] = None
    last_signal_setup_ts: Optional[float] = None
    last_signal_keys_by_track: dict[str, str] = field(default_factory=dict)
    last_signal_setup_ts_by_key: dict[str, float] = field(default_factory=dict)
    last_persist_wall_ts: float = 0.0
    restored_from_disk: bool = False
    pending_sr_reversal: Optional[ArmedSRReversal] = None


# =============================================================================
# CANDLE ENGINE
# =============================================================================

class CandleEngine:
    def __init__(self, asset: str) -> None:
        self.asset = asset
        self.reset_state()

    def reset_state(self) -> None:
        self.current_candle: Optional[Candle] = None
        self.closed_candle_history: list[Candle] = []
        self.closed_candles: int = 0
        self.last_price: Optional[float] = None
        self.last_tick_ts: Optional[float] = None

    def _bucket_start(self, ts: float) -> float:
        size = candle_seconds()
        return math.floor(ts / size) * size

    def _clone_candle(self, candle: Candle) -> Candle:
        return Candle(
            asset=candle.asset,
            start_ts=candle.start_ts,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            tick_count=candle.tick_count,
            synthetic=candle.synthetic,
        )

    def _new_candle(
        self,
        bucket_start: float,
        price: float,
        tick_count: int,
        synthetic: bool,
    ) -> Candle:
        return Candle(
            asset=self.asset,
            start_ts=bucket_start,
            open=price,
            high=price,
            low=price,
            close=price,
            tick_count=tick_count,
            synthetic=synthetic,
        )

    def _start_new_candle(
        self,
        bucket_start: float,
        price: float,
        tick_count: int = 1,
        synthetic: bool = False,
    ) -> None:
        self.current_candle = Candle(
            asset=self.asset,
            start_ts=bucket_start,
            open=price,
            high=price,
            low=price,
            close=price,
            tick_count=tick_count,
            synthetic=synthetic,
        )

    def _update_current_candle(self, price: float) -> None:
        candle = self.current_candle
        if candle is None:
            return
        candle.high = max(candle.high, price)
        candle.low = min(candle.low, price)
        candle.close = price
        candle.tick_count += 1

    def _append_closed_candle(self, candle: Candle) -> None:
        if self.closed_candle_history:
            last = self.closed_candle_history[-1]
            if candle.start_ts < last.start_ts:
                return
            if candle.start_ts == last.start_ts:
                self.closed_candle_history[-1] = candle
            else:
                self.closed_candle_history.append(candle)
        else:
            self.closed_candle_history.append(candle)

        limit = max_candles()
        if len(self.closed_candle_history) > limit:
            self.closed_candle_history = self.closed_candle_history[-limit:]

        self.closed_candles = len(self.closed_candle_history)

    def _advance_to_bucket(self, target_bucket_start: float, fill_price: float) -> list[Candle]:
        if self.current_candle is None:
            self._start_new_candle(target_bucket_start, fill_price, tick_count=0, synthetic=True)
            return []

        size = candle_seconds()
        closed_candles: list[Candle] = []

        while target_bucket_start > self.current_candle.start_ts:
            closed = self._clone_candle(self.current_candle)
            self._append_closed_candle(closed)
            closed_candles.append(closed)

            next_bucket = self.current_candle.start_ts + size
            self._start_new_candle(next_bucket, fill_price, tick_count=0, synthetic=True)

        return closed_candles

    def ingest_tick(self, raw_ts: float, price: float) -> list[Candle]:
        ts = normalize_ts(raw_ts)

        if self.last_tick_ts is not None:
            if ts < self.last_tick_ts:
                return []
            if ts == self.last_tick_ts and self.last_price == price:
                return []

        bucket_start = self._bucket_start(ts)

        if self.current_candle is not None and bucket_start < self.current_candle.start_ts:
            return []

        if self.current_candle is None:
            self._start_new_candle(bucket_start, price, tick_count=1, synthetic=False)
            self.last_tick_ts = ts
            self.last_price = price
            return []

        fill_price = self.last_price if self.last_price is not None else self.current_candle.close
        closed_candles: list[Candle] = []

        if bucket_start > self.current_candle.start_ts:
            closed_candles = self._advance_to_bucket(bucket_start, fill_price)

        self.last_tick_ts = ts
        self.last_price = price

        if self.current_candle is None or self.current_candle.start_ts != bucket_start:
            self._start_new_candle(bucket_start, price, tick_count=1, synthetic=False)
            return closed_candles

        self.current_candle.synthetic = False
        self._update_current_candle(price)
        return closed_candles

    def flush_due_candles(self, raw_now_ts: Optional[float] = None) -> list[Candle]:
        if self.current_candle is None or self.last_price is None:
            return []

        now_ts = normalize_ts(raw_now_ts if raw_now_ts is not None else time.time())
        effective_ts = now_ts - candle_close_grace_seconds()
        if effective_ts <= self.current_candle.start_ts:
            return []

        due_bucket = self._bucket_start(effective_ts)
        if due_bucket <= self.current_candle.start_ts:
            return []

        return self._advance_to_bucket(due_bucket, self.last_price)

    def seed_closed_candle(self, raw_ts: float, o: float, h: float, l: float, c_: float) -> None:
        ts = normalize_ts(raw_ts)
        bucket_start = self._bucket_start(ts)

        candle = Candle(
            asset=self.asset,
            start_ts=bucket_start,
            open=o,
            high=h,
            low=l,
            close=c_,
            tick_count=0,
            synthetic=False,
        )
        self._append_closed_candle(candle)
        self.last_tick_ts = bucket_start + candle_seconds()
        self.last_price = c_

    def merge_closed_candles(self, candles: list[Candle]) -> int:
        if not candles:
            return 0

        merged: dict[float, Candle] = {
            candle.start_ts: self._clone_candle(candle)
            for candle in self.closed_candle_history
        }

        loaded = 0
        for candle in candles:
            merged[candle.start_ts] = self._clone_candle(candle)
            loaded += 1

        ordered = [merged[key] for key in sorted(merged)]
        limit = max_candles()
        self.closed_candle_history = ordered[-limit:]
        self.closed_candles = len(self.closed_candle_history)

        if self.closed_candle_history:
            latest = self.closed_candle_history[-1]
            self.last_price = latest.close
            self.last_tick_ts = latest.start_ts + candle_seconds()
            if self.current_candle is not None and latest.start_ts >= self.current_candle.start_ts:
                self.current_candle = None

        return loaded

    def seed_ticks(self, ticks: list[tuple[float, float]]) -> int:
        loaded = 0
        for ts, price in ticks:
            self.ingest_tick(ts, price)
            loaded += 1
        return loaded

    def export_state(self, limit: int) -> dict[str, Any]:
        closed_candles = self.closed_candle_history[-max(1, limit):]
        return {
            "schema_version": RUNTIME_STATE_SCHEMA_VERSION,
            "asset": self.asset,
            "saved_at": round(time.time(), 3),
            "closed_candle_history": [candle_to_dict(candle) for candle in closed_candles],
            "current_candle": candle_to_dict(self.current_candle) if self.current_candle is not None else None,
            "last_price": self.last_price,
            "last_tick_ts": self.last_tick_ts,
        }

    def restore_state(self, payload: dict[str, Any]) -> int:
        self.reset_state()

        if not isinstance(payload, dict):
            return 0

        schema_version = int(payload.get("schema_version", 0) or 0)
        if schema_version != RUNTIME_STATE_SCHEMA_VERSION:
            return 0

        restored_candles: list[Candle] = []
        for item in payload.get("closed_candle_history", []):
            candle = candle_from_dict(item)
            if candle is not None and candle.asset == self.asset:
                restored_candles.append(candle)

        if restored_candles:
            self.merge_closed_candles(restored_candles)

        current_candle = candle_from_dict(payload.get("current_candle"))
        now_ts = time.time()
        if (
            current_candle is not None
            and current_candle.asset == self.asset
            and current_candle.start_ts + (candle_seconds() * 2) > now_ts
        ):
            restored_last_tick_ts = to_float(payload.get("last_tick_ts"))
            self.current_candle = current_candle
            self.last_price = current_candle.close
            self.last_tick_ts = max(
                normalize_ts(restored_last_tick_ts) if restored_last_tick_ts is not None else current_candle.start_ts,
                current_candle.start_ts,
            )

        last_price = to_float(payload.get("last_price"))
        last_tick_ts = to_float(payload.get("last_tick_ts"))
        if last_price is not None:
            self.last_price = last_price
        if last_tick_ts is not None:
            self.last_tick_ts = normalize_ts(last_tick_ts)

        return len(restored_candles)

    def status_line(self) -> str:
        if self.last_price is None or self.current_candle is None:
            return (
                f"{c(self.asset, Ansi.BRIGHT_CYAN)} | "
                f"{c('waiting for price', Ansi.DIM + Ansi.WHITE)}"
            )

        point_size = infer_price_step(self.last_price)
        current = self.current_candle
        current_ohlc = (
            f"{format_price(current.open, point_size)}/"
            f"{format_price(current.high, point_size)}/"
            f"{format_price(current.low, point_size)}/"
            f"{format_price(current.close, point_size)}"
        )
        candle_color = Ansi.BRIGHT_GREEN if current.close >= current.open else Ansi.BRIGHT_RED
        bucket_color = Ansi.BRIGHT_MAGENTA if current.synthetic else Ansi.DIM + Ansi.WHITE
        source_text = "SYN" if current.synthetic else "LIVE"
        source_color = Ansi.BRIGHT_MAGENTA if current.synthetic else Ansi.BRIGHT_CYAN

        return (
            f"{c(self.asset, Ansi.BRIGHT_CYAN)} | "
            f"{c('src', Ansi.WHITE)}={c(source_text, source_color)} | "
            f"{c('price', Ansi.WHITE)}={c(format_price(self.last_price, point_size), candle_color)} | "
            f"{c('ohlc', Ansi.WHITE)}={c(current_ohlc, candle_color)} | "
            f"{c('ticks', Ansi.WHITE)}={c(str(current.tick_count), Ansi.BRIGHT_YELLOW)} | "
            f"{c('closed', Ansi.WHITE)}={c(str(self.closed_candles), Ansi.BRIGHT_BLUE)} | "
            f"{c('bucket', Ansi.WHITE)}={c(str(int(current.start_ts)), bucket_color)}"
        )


# =============================================================================
# TREND DATA MODELS
# =============================================================================

@dataclass
class SwingPoint:
    kind: str
    index: int
    price: float
    candle_start_ts: float


@dataclass
class BreakEvent:
    direction: str
    broken_swing_kind: str
    broken_price: float
    close_price: float
    candle_start_ts: float
    continuation: bool = False
    displacement: bool = False


@dataclass
class ProtectedShelf:
    side: str
    price: float
    source: str
    created_candle_start_ts: float
    touched: bool = False
    holding: bool = False
    invalidated: bool = False
    last_touch_candle_start_ts: Optional[float] = None


@dataclass
class TrendSnapshot:
    mode: str
    phase: str
    last_break_direction: str
    displacement: bool
    last_closed_candle_start_ts: float
    last_swing_high: Optional[float] = None
    last_swing_low: Optional[float] = None
    active_shelf_price: Optional[float] = None
    active_shelf_side: str = "NONE"
    active_shelf_source: str = "NONE"
    shelf_retest_active: bool = False
    extension_active: bool = False
    reaction_active: bool = False
    break_event: Optional[BreakEvent] = None



# =============================================================================
# TREND ENGINE
# =============================================================================

class TrendEngine:
    def __init__(self, asset: str) -> None:
        self.asset = asset
        self.reset_state()

    def reset_state(self) -> None:
        self.current_mode: str = "WARMING"
        self.current_phase: str = "WARMING"
        self.last_break_direction: str = "NONE"
        self.last_processed_candle_start_ts: Optional[float] = None

        self.last_swing_high: Optional[SwingPoint] = None
        self.last_swing_low: Optional[SwingPoint] = None
        self.last_break_event: Optional[BreakEvent] = None
        self.last_displacement_event: Optional[BreakEvent] = None
        self.pending_displacement_event: Optional[BreakEvent] = None

        self.active_shelf: Optional[ProtectedShelf] = None

        self.current_leg_direction: str = "NONE"
        self.current_leg_start_ts: Optional[float] = None
        self.current_leg_break_price: Optional[float] = None
        self.current_leg_extreme_price: Optional[float] = None
        self.current_pullback_ratio: float = 0.0
        self.last_confirmed_shelf_touch_ts: Optional[float] = None

        self.reaction_streak: int = 0

        self.last_entry_flags: dict[str, bool] = {
            "buy_continuation_ready": False,
            "sell_continuation_ready": False,
            "buy_reversal_ready": False,
            "sell_reversal_ready": False,
            "buy_breakout_watch": False,
            "sell_breakout_watch": False,
        }

        self.current_snapshot: Optional[TrendSnapshot] = None

    def _swing_left_bars(self) -> int:
        return max(1, int(get_param("trend_swing_left_bars", 2)))

    def _swing_right_bars(self) -> int:
        return max(1, int(get_param("trend_swing_right_bars", 2)))

    def _retest_buffer_points(self) -> int:
        return max(1, int(get_param("trend_retest_buffer_points", 3)))

    def _extension_buffer_points(self) -> int:
        return max(2, int(get_param("trend_extension_buffer_points", 8)))

    def _displacement_buffer_points(self) -> int:
        return max(2, int(get_param("trend_displacement_buffer_points", 6)))

    def _followthrough_buffer_points(self) -> int:
        return max(2, int(get_param("trend_followthrough_buffer_points", 6)))

    def _range_reaction_limit(self) -> int:
        return max(2, int(get_param("trend_range_reaction_limit", 3)))

    def _resumption_buffer_points(self) -> int:
        return max(2, int(get_param("trend_resumption_buffer_points", 5)))

    def _pullback_activation_ratio(self) -> float:
        value = float(get_param("trend_pullback_activation_ratio", 0.25))
        return min(max(value, 0.05), 0.95)

    def _deep_pullback_ratio(self) -> float:
        value = float(get_param("trend_deep_pullback_ratio", 0.66))
        return min(max(value, 0.25), 0.98)

    def _displacement_body_ratio(self) -> float:
        value = float(get_param("trend_displacement_body_ratio", 0.60))
        return min(max(value, 0.10), 1.00)

    def _mode_for_direction(self, direction: str) -> str:
        return "UPTREND" if direction == "UP" else "DOWNTREND"

    def _side_for_direction(self, direction: str) -> str:
        return "BUY" if direction == "UP" else "SELL"

    def _direction_matches_mode(self, direction: str, mode: str) -> bool:
        return (
            (direction == "UP" and mode == "UPTREND")
            or (direction == "DOWN" and mode == "DOWNTREND")
        )

    def _opposite_trend_context(self, direction: str) -> bool:
        return (
            (direction == "UP" and self.current_mode == "DOWNTREND")
            or (direction == "DOWN" and self.current_mode == "UPTREND")
        )

    def _detect_swings(
        self,
        candles: list[Candle],
    ) -> tuple[list[SwingPoint], list[SwingPoint]]:
        left_bars = self._swing_left_bars()
        right_bars = self._swing_right_bars()

        if len(candles) < (left_bars + right_bars + 1):
            return [], []

        swing_highs: list[SwingPoint] = []
        swing_lows: list[SwingPoint] = []

        for index in range(left_bars, len(candles) - right_bars):
            current = candles[index]
            left_side = candles[index - left_bars:index]
            right_side = candles[index + 1:index + 1 + right_bars]
            around = left_side + right_side

            if not around:
                continue

            if all(current.high > other.high for other in around):
                swing_highs.append(
                    SwingPoint(
                        kind="HIGH",
                        index=index,
                        price=current.high,
                        candle_start_ts=current.start_ts,
                    )
                )

            if all(current.low < other.low for other in around):
                swing_lows.append(
                    SwingPoint(
                        kind="LOW",
                        index=index,
                        price=current.low,
                        candle_start_ts=current.start_ts,
                    )
                )

        return swing_highs, swing_lows

    def _latest_swing_before_index(
        self,
        swings: list[SwingPoint],
        candle_index: int,
    ) -> Optional[SwingPoint]:
        for swing in reversed(swings):
            if swing.index < candle_index:
                return swing
        return None

    def _candle_range(self, candle: Candle) -> float:
        return max(0.0, candle.high - candle.low)

    def _candle_body(self, candle: Candle) -> float:
        return abs(candle.close - candle.open)

    def _close_near_extreme(self, candle: Candle, direction: str, point_size: float) -> bool:
        range_size = max(point_size, self._candle_range(candle))
        tail_allowance = max(point_size * 2, range_size * 0.20)

        if direction == "UP":
            return candle.close >= (candle.high - tail_allowance)

        return candle.close <= (candle.low + tail_allowance)

    def _is_countertrend_candle(self, candle: Candle, mode: str) -> bool:
        if mode == "UPTREND":
            return candle.close < candle.open
        if mode == "DOWNTREND":
            return candle.close > candle.open
        return False

    def _is_displacement_break(
        self,
        candle: Candle,
        direction: str,
        broken_price: float,
    ) -> bool:
        if not self._opposite_trend_context(direction):
            return False

        point_size = infer_price_step(candle.close)
        buffer_price = point_size * self._displacement_buffer_points()
        body = self._candle_body(candle)
        range_size = max(point_size, self._candle_range(candle))
        body_ratio = body / range_size

        if direction == "UP":
            cleared_level = candle.close >= (broken_price + buffer_price)
        else:
            cleared_level = candle.close <= (broken_price - buffer_price)

        return (
            body_ratio >= self._displacement_body_ratio()
            and cleared_level
            and self._close_near_extreme(candle, direction, point_size)
        )

    def _detect_break_event(
        self,
        candles: list[Candle],
        swing_highs: list[SwingPoint],
        swing_lows: list[SwingPoint],
    ) -> Optional[BreakEvent]:
        if len(candles) < 2:
            return None

        last_index = len(candles) - 1
        last_candle = candles[last_index]
        prev_candle = candles[last_index - 1]

        last_swing_high = self._latest_swing_before_index(swing_highs, last_index)
        last_swing_low = self._latest_swing_before_index(swing_lows, last_index)

        broke_up = (
            last_swing_high is not None
            and last_candle.close > last_swing_high.price
            and prev_candle.close <= last_swing_high.price
        )
        broke_down = (
            last_swing_low is not None
            and last_candle.close < last_swing_low.price
            and prev_candle.close >= last_swing_low.price
        )

        if not broke_up and not broke_down:
            return None

        event: Optional[BreakEvent] = None

        if broke_up and not broke_down:
            assert last_swing_high is not None
            event = BreakEvent(
                direction="UP",
                broken_swing_kind="HIGH",
                broken_price=last_swing_high.price,
                close_price=last_candle.close,
                candle_start_ts=last_candle.start_ts,
            )
        elif broke_down and not broke_up:
            assert last_swing_low is not None
            event = BreakEvent(
                direction="DOWN",
                broken_swing_kind="LOW",
                broken_price=last_swing_low.price,
                close_price=last_candle.close,
                candle_start_ts=last_candle.start_ts,
            )
        else:
            assert last_swing_high is not None
            assert last_swing_low is not None

            up_distance = abs(last_candle.close - last_swing_high.price)
            down_distance = abs(last_candle.close - last_swing_low.price)

            if up_distance >= down_distance:
                event = BreakEvent(
                    direction="UP",
                    broken_swing_kind="HIGH",
                    broken_price=last_swing_high.price,
                    close_price=last_candle.close,
                    candle_start_ts=last_candle.start_ts,
                )
            else:
                event = BreakEvent(
                    direction="DOWN",
                    broken_swing_kind="LOW",
                    broken_price=last_swing_low.price,
                    close_price=last_candle.close,
                    candle_start_ts=last_candle.start_ts,
                )

        assert event is not None

        if self.current_mode in ("UPTREND", "DOWNTREND"):
            if self._direction_matches_mode(event.direction, self.current_mode):
                event.continuation = True
            else:
                event.displacement = self._is_displacement_break(
                    candle=last_candle,
                    direction=event.direction,
                    broken_price=event.broken_price,
                )
        else:
            event.continuation = True

        return event

    def _make_shelf_from_break(self, break_event: BreakEvent) -> ProtectedShelf:
        if break_event.direction == "UP":
            return ProtectedShelf(
                side="BUY",
                price=break_event.broken_price,
                source="BROKEN_HIGH",
                created_candle_start_ts=break_event.candle_start_ts,
            )

        return ProtectedShelf(
            side="SELL",
            price=break_event.broken_price,
            source="BROKEN_LOW",
            created_candle_start_ts=break_event.candle_start_ts,
        )

    def _should_replace_shelf(
        self,
        break_event: BreakEvent,
    ) -> bool:
        if self.active_shelf is None:
            return True

        if self.active_shelf.invalidated:
            return True

        if break_event.displacement:
            return True

        if break_event.direction == "UP" and self.active_shelf.side != "BUY":
            return True

        if break_event.direction == "DOWN" and self.active_shelf.side != "SELL":
            return True

        if not replace_shelf_on_continuation_break():
            return False

        if break_event.direction == "UP" and self.active_shelf.side == "BUY":
            return break_event.broken_price > self.active_shelf.price

        if break_event.direction == "DOWN" and self.active_shelf.side == "SELL":
            return break_event.broken_price < self.active_shelf.price

        return False

    def _evaluate_shelf_state(
        self,
        candle: Candle,
        shelf: Optional[ProtectedShelf],
    ) -> tuple[bool, bool, bool]:
        if shelf is None:
            return False, False, False

        point_size = infer_price_step(candle.close)
        buffer_price = point_size * self._retest_buffer_points()

        touched = False
        held = False
        invalidated = False

        if shelf.side == "BUY":
            touched = candle.low <= (shelf.price + buffer_price)
            held = candle.close >= (shelf.price - buffer_price)
            invalidated = candle.close < (shelf.price - buffer_price)
        else:
            touched = candle.high >= (shelf.price - buffer_price)
            held = candle.close <= (shelf.price + buffer_price)
            invalidated = candle.close > (shelf.price + buffer_price)

        if touched:
            shelf.touched = True
            shelf.last_touch_candle_start_ts = candle.start_ts

        shelf.holding = held and not invalidated
        shelf.invalidated = invalidated

        retest_active = touched and held and not invalidated
        return retest_active, held, invalidated

    def _extension_active(
        self,
        candle: Candle,
        shelf: Optional[ProtectedShelf],
    ) -> bool:
        if shelf is None or shelf.invalidated:
            return False

        point_size = infer_price_step(candle.close)
        extension_buffer = point_size * self._extension_buffer_points()

        if shelf.side == "BUY":
            return candle.close >= (shelf.price + extension_buffer)

        return candle.close <= (shelf.price - extension_buffer)

    def _resumption_active(
        self,
        candle: Candle,
        shelf: Optional[ProtectedShelf],
        retest_active: bool,
    ) -> bool:
        if shelf is None or shelf.invalidated:
            return False

        if retest_active:
            self.last_confirmed_shelf_touch_ts = candle.start_ts
            return False

        if self.last_confirmed_shelf_touch_ts is None:
            return False

        if candle.start_ts <= self.last_confirmed_shelf_touch_ts:
            return False

        point_size = infer_price_step(candle.close)
        resumption_buffer = point_size * self._resumption_buffer_points()

        if shelf.side == "BUY":
            return candle.close >= (shelf.price + resumption_buffer)

        return candle.close <= (shelf.price - resumption_buffer)

    def _displacement_followthrough_state(
        self,
        candle: Candle,
        shelf: Optional[ProtectedShelf],
    ) -> tuple[bool, bool]:
        if self.pending_displacement_event is None or shelf is None:
            return False, False

        if candle.start_ts <= self.pending_displacement_event.candle_start_ts:
            return False, False

        point_size = infer_price_step(candle.close)
        retest_buffer = point_size * self._retest_buffer_points()
        followthrough_buffer = point_size * self._followthrough_buffer_points()

        direction = self.pending_displacement_event.direction
        pending_close = self.pending_displacement_event.close_price

        if direction == "UP":
            confirmed = (
                candle.close >= max(pending_close, shelf.price + followthrough_buffer)
                and candle.close >= candle.open
            )
            failed = candle.close < (shelf.price - retest_buffer)
            return confirmed, failed

        confirmed = (
            candle.close <= min(pending_close, shelf.price - followthrough_buffer)
            and candle.close <= candle.open
        )
        failed = candle.close > (shelf.price + retest_buffer)
        return confirmed, failed

    def _start_new_leg_from_break(self, break_event: BreakEvent) -> None:
        self.current_leg_direction = break_event.direction
        self.current_leg_start_ts = break_event.candle_start_ts
        self.current_leg_break_price = break_event.broken_price
        self.current_leg_extreme_price = break_event.close_price
        self.current_pullback_ratio = 0.0
        self.last_confirmed_shelf_touch_ts = None
        self.reaction_streak = 0

    def _continue_leg_from_break(self, break_event: BreakEvent) -> None:
        if self.current_leg_direction != break_event.direction:
            self._start_new_leg_from_break(break_event)
            return

        if self.current_leg_break_price is None:
            self.current_leg_break_price = break_event.broken_price
        else:
            if break_event.direction == "UP":
                self.current_leg_break_price = min(self.current_leg_break_price, break_event.broken_price)
            else:
                self.current_leg_break_price = max(self.current_leg_break_price, break_event.broken_price)

        if self.current_leg_extreme_price is None:
            self.current_leg_extreme_price = break_event.close_price
        else:
            if break_event.direction == "UP":
                self.current_leg_extreme_price = max(self.current_leg_extreme_price, break_event.close_price)
            else:
                self.current_leg_extreme_price = min(self.current_leg_extreme_price, break_event.close_price)

    def _update_leg_extreme(self, candle: Candle) -> None:
        if self.current_leg_direction == "UP":
            if self.current_leg_extreme_price is None:
                self.current_leg_extreme_price = candle.high
            else:
                self.current_leg_extreme_price = max(self.current_leg_extreme_price, candle.high)
        elif self.current_leg_direction == "DOWN":
            if self.current_leg_extreme_price is None:
                self.current_leg_extreme_price = candle.low
            else:
                self.current_leg_extreme_price = min(self.current_leg_extreme_price, candle.low)

    def _leg_retracement_ratio(
        self,
        candle: Candle,
        shelf: Optional[ProtectedShelf],
    ) -> float:
        if shelf is None or self.current_leg_extreme_price is None:
            return 0.0

        extreme = self.current_leg_extreme_price
        shelf_price = shelf.price

        if shelf.side == "BUY":
            move = extreme - shelf_price
            if move <= 0:
                return 0.0
            retrace = extreme - candle.close
        else:
            move = shelf_price - extreme
            if move <= 0:
                return 0.0
            retrace = candle.close - extreme

        ratio = retrace / move
        return min(max(ratio, 0.0), 2.0)

    def _update_reaction_streak(
        self,
        countertrend_candle: bool,
        retest_active: bool,
        extension_active: bool,
        resumption_active: bool,
    ) -> None:
        if self.current_mode not in ("UPTREND", "DOWNTREND"):
            self.reaction_streak = 0
            return

        if retest_active or extension_active or resumption_active:
            self.reaction_streak = 0
            return

        if countertrend_candle:
            self.reaction_streak += 1
        else:
            self.reaction_streak = 0

    def _range_active(
        self,
        has_structure: bool,
        shelf: Optional[ProtectedShelf],
        retest_active: bool,
        extension_active: bool,
        resumption_active: bool,
        pullback_ratio: float,
    ) -> bool:
        if self.pending_displacement_event is not None:
            return False

        if not has_structure or shelf is None or shelf.invalidated:
            return False

        if retest_active or extension_active or resumption_active:
            return False

        if self.reaction_streak < self._range_reaction_limit():
            return False

        return self._pullback_activation_ratio() <= pullback_ratio <= self._deep_pullback_ratio()

    def _apply_break_event(
        self,
        break_event: BreakEvent,
    ) -> tuple[bool, bool]:
        accepted_break = False
        reaction_active = False

        self.last_break_event = break_event
        self.last_break_direction = break_event.direction

        if self.current_mode in ("UPTREND", "DOWNTREND"):
            if self._direction_matches_mode(break_event.direction, self.current_mode):
                accepted_break = True
            elif break_event.displacement:
                accepted_break = True
                self.last_displacement_event = break_event
                self.pending_displacement_event = break_event
            else:
                reaction_active = True
        else:
            accepted_break = True

        if accepted_break:
            if break_event.displacement or self.current_leg_direction != break_event.direction:
                self._start_new_leg_from_break(break_event)
            else:
                self._continue_leg_from_break(break_event)

        if accepted_break and self._should_replace_shelf(break_event):
            self.active_shelf = self._make_shelf_from_break(break_event)

        return accepted_break, reaction_active

    def _derive_mode_and_phase(
        self,
        break_event: Optional[BreakEvent],
        accepted_break: bool,
        reaction_active: bool,
        has_structure: bool,
        retest_active: bool,
        extension_active: bool,
        resumption_active: bool,
        shelf_invalidated: bool,
        displacement_confirmed_now: bool,
        displacement_failed_now: bool,
        countertrend_candle: bool,
        range_active: bool,
        pullback_ratio: float,
    ) -> tuple[str, str, bool]:
        displacement = bool(break_event and break_event.displacement and accepted_break)

        if accepted_break and break_event is not None:
            return (
                self._mode_for_direction(break_event.direction),
                "DISPLACEMENT" if break_event.displacement else "BREAKOUT",
                displacement,
            )

        if displacement_failed_now:
            if has_structure:
                return "RANGE", "FAILED_DISPLACEMENT", False
            return "WARMING", "FAILED_DISPLACEMENT", False

        if self.current_mode in ("UPTREND", "DOWNTREND"):
            if displacement_confirmed_now:
                return self.current_mode, "CONFIRMED", False

            if self.pending_displacement_event is not None:
                if shelf_invalidated:
                    if has_structure:
                        return "RANGE", "FAILED_DISPLACEMENT", False
                    return "WARMING", "FAILED_DISPLACEMENT", False

                if retest_active:
                    return self.current_mode, "RETEST", False

                if countertrend_candle:
                    return self.current_mode, "REACTION", False

                return self.current_mode, "DISPLACEMENT", False

            if range_active:
                return "RANGE", "RANGE", False

            if reaction_active:
                return self.current_mode, "REACTION", False

            if shelf_invalidated:
                if has_structure:
                    return "RANGE", "RESET", False
                return "WARMING", "RESET", False

            if retest_active:
                if pullback_ratio >= self._deep_pullback_ratio():
                    return self.current_mode, "DEEP_RETEST", False
                return self.current_mode, "RETEST", False

            if resumption_active:
                return self.current_mode, "RESUMPTION", False

            if pullback_ratio >= self._pullback_activation_ratio() and not extension_active:
                return self.current_mode, "PULLBACK", False

            if extension_active:
                return self.current_mode, "EXTENSION", False

            return self.current_mode, "TREND", False

        if has_structure:
            return "RANGE", "RANGE", False

        return "WARMING", "WARMING", False

    def _compute_entry_flags(
        self,
        phase: str,
        mode: str,
        shelf: Optional[ProtectedShelf],
        reaction_active: bool,
        displacement_confirmed_now: bool,
    ) -> dict[str, bool]:
        shelf_side = shelf.side if shelf is not None else "NONE"
        shelf_ok = shelf is not None and shelf.holding and not shelf.invalidated

        buy_continuation_ready = (
            mode == "UPTREND"
            and shelf_side == "BUY"
            and shelf_ok
            and phase in ("RETEST", "DEEP_RETEST", "RESUMPTION", "CONFIRMED")
            and not reaction_active
        )
        sell_continuation_ready = (
            mode == "DOWNTREND"
            and shelf_side == "SELL"
            and shelf_ok
            and phase in ("RETEST", "DEEP_RETEST", "RESUMPTION", "CONFIRMED")
            and not reaction_active
        )

        buy_reversal_ready = (
            displacement_confirmed_now
            and mode == "UPTREND"
            and shelf_side == "BUY"
            and shelf_ok
        )
        sell_reversal_ready = (
            displacement_confirmed_now
            and mode == "DOWNTREND"
            and shelf_side == "SELL"
            and shelf_ok
        )

        buy_breakout_watch = (
            mode == "UPTREND"
            and shelf_side == "BUY"
            and phase in ("BREAKOUT", "EXTENSION")
        )
        sell_breakout_watch = (
            mode == "DOWNTREND"
            and shelf_side == "SELL"
            and phase in ("BREAKOUT", "EXTENSION")
        )

        return {
            "buy_continuation_ready": buy_continuation_ready,
            "sell_continuation_ready": sell_continuation_ready,
            "buy_reversal_ready": buy_reversal_ready,
            "sell_reversal_ready": sell_reversal_ready,
            "buy_breakout_watch": buy_breakout_watch,
            "sell_breakout_watch": sell_breakout_watch,
        }

    def execution_context(self) -> dict[str, Any]:
        snapshot = self.current_snapshot
        return {
            "mode": self.current_mode,
            "phase": self.current_phase,
            "last_break_direction": self.last_break_direction,
            "active_shelf_side": snapshot.active_shelf_side if snapshot else "NONE",
            "active_shelf_price": snapshot.active_shelf_price if snapshot else None,
            "active_shelf_source": snapshot.active_shelf_source if snapshot else "NONE",
            "shelf_retest_active": snapshot.shelf_retest_active if snapshot else False,
            "extension_active": snapshot.extension_active if snapshot else False,
            "reaction_active": snapshot.reaction_active if snapshot else False,
            "leg_direction": self.current_leg_direction,
            "leg_start_ts": self.current_leg_start_ts,
            "leg_break_price": self.current_leg_break_price,
            "leg_extreme_price": self.current_leg_extreme_price,
            "pullback_ratio": self.current_pullback_ratio,
            "entry_flags": dict(self.last_entry_flags),
        }

    def entry_flags(self) -> dict[str, bool]:
        return dict(self.last_entry_flags)

    def _build_snapshot(self, candles: list[Candle]) -> Optional[TrendSnapshot]:
        if not candles:
            return None

        swing_highs, swing_lows = self._detect_swings(candles)

        self.last_swing_high = swing_highs[-1] if swing_highs else None
        self.last_swing_low = swing_lows[-1] if swing_lows else None

        last_candle = candles[-1]
        break_event = self._detect_break_event(candles, swing_highs, swing_lows)

        accepted_break = False
        reaction_active = False

        if break_event is not None:
            accepted_break, reaction_active = self._apply_break_event(break_event)

        retest_active = False
        shelf_invalidated = False

        if self.active_shelf is not None:
            retest_active, _, shelf_invalidated = self._evaluate_shelf_state(
                candle=last_candle,
                shelf=self.active_shelf,
            )

        displacement_confirmed_now, displacement_failed_now = self._displacement_followthrough_state(
            last_candle,
            self.active_shelf,
        )

        if displacement_confirmed_now:
            self.pending_displacement_event = None

        if displacement_failed_now:
            self.pending_displacement_event = None
            if self.active_shelf is not None:
                self.active_shelf.invalidated = True

        extension_active = self._extension_active(last_candle, self.active_shelf)
        resumption_active = self._resumption_active(last_candle, self.active_shelf, retest_active)
        has_structure = self.last_swing_high is not None and self.last_swing_low is not None
        countertrend_candle = self._is_countertrend_candle(last_candle, self.current_mode)

        if self.current_leg_direction in ("UP", "DOWN"):
            self._update_leg_extreme(last_candle)

        self.current_pullback_ratio = self._leg_retracement_ratio(last_candle, self.active_shelf)

        self._update_reaction_streak(
            countertrend_candle=countertrend_candle,
            retest_active=retest_active,
            extension_active=extension_active,
            resumption_active=resumption_active,
        )

        range_active = self._range_active(
            has_structure=has_structure,
            shelf=self.active_shelf,
            retest_active=retest_active,
            extension_active=extension_active,
            resumption_active=resumption_active,
            pullback_ratio=self.current_pullback_ratio,
        )

        next_mode, next_phase, displacement = self._derive_mode_and_phase(
            break_event=break_event,
            accepted_break=accepted_break,
            reaction_active=reaction_active,
            has_structure=has_structure,
            retest_active=retest_active,
            extension_active=extension_active,
            resumption_active=resumption_active,
            shelf_invalidated=shelf_invalidated or displacement_failed_now,
            displacement_confirmed_now=displacement_confirmed_now,
            displacement_failed_now=displacement_failed_now,
            countertrend_candle=countertrend_candle,
            range_active=range_active,
            pullback_ratio=self.current_pullback_ratio,
        )

        if (shelf_invalidated or displacement_failed_now) and next_mode in ("RANGE", "WARMING"):
            self.active_shelf = None

        self.current_mode = next_mode
        self.current_phase = next_phase
        self.last_processed_candle_start_ts = last_candle.start_ts

        self.last_entry_flags = self._compute_entry_flags(
            phase=next_phase,
            mode=next_mode,
            shelf=self.active_shelf,
            reaction_active=reaction_active or countertrend_candle,
            displacement_confirmed_now=displacement_confirmed_now,
        )

        snapshot = TrendSnapshot(
            mode=self.current_mode,
            phase=self.current_phase,
            last_break_direction=self.last_break_direction,
            displacement=displacement,
            last_closed_candle_start_ts=last_candle.start_ts,
            last_swing_high=self.last_swing_high.price if self.last_swing_high else None,
            last_swing_low=self.last_swing_low.price if self.last_swing_low else None,
            active_shelf_price=self.active_shelf.price if self.active_shelf else None,
            active_shelf_side=self.active_shelf.side if self.active_shelf else "NONE",
            active_shelf_source=self.active_shelf.source if self.active_shelf else "NONE",
            shelf_retest_active=retest_active,
            extension_active=extension_active or resumption_active,
            reaction_active=reaction_active or countertrend_candle,
            break_event=break_event,
        )
        self.current_snapshot = snapshot
        return snapshot

    def rebuild_from_history(self, candles: list[Candle]) -> Optional[TrendSnapshot]:
        self.reset_state()

        if not candles:
            return None

        progressive: list[Candle] = []
        latest: Optional[TrendSnapshot] = None

        for candle in candles:
            progressive.append(candle)
            latest = self._build_snapshot(progressive)

        return latest

    def process_closed_candle(
        self,
        candles: list[Candle],
        candle: Candle,
    ) -> Optional[TrendSnapshot]:
        if self.last_processed_candle_start_ts == candle.start_ts:
            return self.current_snapshot
        return self._build_snapshot(candles)

    def status_line(self, price: Optional[float]) -> str:
        snapshot = self.current_snapshot
        if snapshot is None:
            return (
                f"{c('trend', Ansi.WHITE)}={c('WARMING', Ansi.BRIGHT_YELLOW)} | "
                f"{c('phase', Ansi.WHITE)}={c('WARMING', Ansi.DIM + Ansi.WHITE)} | "
                f"{c('shelf', Ansi.WHITE)}={c('NONE', Ansi.DIM + Ansi.WHITE)}"
            )

        anchor_price = price
        if anchor_price is None:
            anchor_price = (
                snapshot.active_shelf_price
                or snapshot.last_swing_high
                or snapshot.last_swing_low
            )

        point_size = infer_price_step(anchor_price)

        if snapshot.mode == "UPTREND":
            mode_color = Ansi.BRIGHT_GREEN
        elif snapshot.mode == "DOWNTREND":
            mode_color = Ansi.BRIGHT_RED
        elif snapshot.mode == "RANGE":
            mode_color = Ansi.BRIGHT_YELLOW
        else:
            mode_color = Ansi.DIM + Ansi.WHITE

        phase_color = Ansi.BRIGHT_CYAN
        if snapshot.phase == "DISPLACEMENT":
            phase_color = Ansi.BRIGHT_MAGENTA
        elif snapshot.phase in ("CONFIRMED", "RESUMPTION"):
            phase_color = Ansi.BRIGHT_GREEN
        elif snapshot.phase in ("REACTION", "PULLBACK", "DEEP_RETEST"):
            phase_color = Ansi.BRIGHT_YELLOW
        elif snapshot.phase in ("RESET", "FAILED_DISPLACEMENT"):
            phase_color = Ansi.BRIGHT_RED

        displacement_text = "YES" if snapshot.displacement else "NO"
        displacement_color = Ansi.BRIGHT_MAGENTA if snapshot.displacement else Ansi.DIM + Ansi.WHITE
        break_color = (
            Ansi.BRIGHT_GREEN if snapshot.last_break_direction == "UP"
            else Ansi.BRIGHT_RED if snapshot.last_break_direction == "DOWN"
            else Ansi.DIM + Ansi.WHITE
        )

        sh_text = (
            format_price(snapshot.last_swing_high, point_size)
            if snapshot.last_swing_high is not None
            else "-"
        )
        sl_text = (
            format_price(snapshot.last_swing_low, point_size)
            if snapshot.last_swing_low is not None
            else "-"
        )
        shelf_text = (
            f"{snapshot.active_shelf_side}@{format_price(snapshot.active_shelf_price, point_size)}"
            if snapshot.active_shelf_price is not None
            else "NONE"
        )
        shelf_color = (
            Ansi.BRIGHT_GREEN if snapshot.active_shelf_side == "BUY"
            else Ansi.BRIGHT_RED if snapshot.active_shelf_side == "SELL"
            else Ansi.DIM + Ansi.WHITE
        )
        retest_text = "YES" if snapshot.shelf_retest_active else "NO"
        retest_color = Ansi.BRIGHT_CYAN if snapshot.shelf_retest_active else Ansi.DIM + Ansi.WHITE

        extension_text = "YES" if snapshot.extension_active else "NO"
        extension_color = Ansi.BRIGHT_GREEN if snapshot.extension_active else Ansi.DIM + Ansi.WHITE

        reaction_text = "YES" if snapshot.reaction_active else "NO"
        reaction_color = Ansi.BRIGHT_YELLOW if snapshot.reaction_active else Ansi.DIM + Ansi.WHITE

        pullback_text = f"{self.current_pullback_ratio:.2f}"
        flags = self.last_entry_flags
        flags_text = (
            f"bc{int(flags['buy_continuation_ready'])}"
            f"/sc{int(flags['sell_continuation_ready'])}"
            f"/br{int(flags['buy_reversal_ready'])}"
            f"/sr{int(flags['sell_reversal_ready'])}"
        )
        flags_color = Ansi.BRIGHT_GREEN if any(flags.values()) else Ansi.DIM + Ansi.WHITE

        return (
            f"{c('trend', Ansi.WHITE)}={c(snapshot.mode, mode_color)} | "
            f"{c('phase', Ansi.WHITE)}={c(snapshot.phase, phase_color)} | "
            f"{c('break', Ansi.WHITE)}={c(snapshot.last_break_direction, break_color)} | "
            f"{c('disp', Ansi.WHITE)}={c(displacement_text, displacement_color)} | "
            f"{c('sh', Ansi.WHITE)}={c(sh_text, Ansi.BRIGHT_MAGENTA)} | "
            f"{c('sl', Ansi.WHITE)}={c(sl_text, Ansi.BRIGHT_BLUE)} | "
            f"{c('shelf', Ansi.WHITE)}={c(shelf_text, shelf_color)} | "
            f"{c('retest', Ansi.WHITE)}={c(retest_text, retest_color)} | "
            f"{c('ext', Ansi.WHITE)}={c(extension_text, extension_color)} | "
            f"{c('react', Ansi.WHITE)}={c(reaction_text, reaction_color)} | "
            f"{c('pb', Ansi.WHITE)}={c(pullback_text, Ansi.BRIGHT_YELLOW)} | "
            f"{c('flags', Ansi.WHITE)}={c(flags_text, flags_color)}"
        )


# =============================================================================
# DEVTOOLS DISCOVERY
# =============================================================================

class DevToolsDiscovery:
    def __init__(self, host: str = DEVTOOLS_HOST, port: int = DEVTOOLS_PORT) -> None:
        self.host = host
        self.port = port
        self.json_url = f"http://{host}:{port}/json"

    def is_port_open(self) -> bool:
        try:
            with socket.create_connection((self.host, self.port), timeout=2):
                return True
        except OSError:
            return False

    def fetch_targets(self) -> list[dict[str, Any]]:
        request = urllib.request.Request(
            self.json_url,
            headers={"User-Agent": "Mozilla/5.0"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            payload = response.read().decode("utf-8", errors="replace")
            parsed = json.loads(payload)
            return parsed if isinstance(parsed, list) else []

    def choose_target(self, targets: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        exact_pages: list[dict[str, Any]] = []
        cabinet_pages: list[dict[str, Any]] = []
        pocket_pages: list[dict[str, Any]] = []

        for target in targets:
            if target.get("type") != "page":
                continue

            ws_url = str(target.get("webSocketDebuggerUrl", "") or "")
            url = str(target.get("url", "") or "")
            title = str(target.get("title", "") or "")
            combined = f"{title} {url}".lower()

            if not ws_url:
                continue
            if (
                url.startswith("chrome://")
                or url.startswith("chrome-extension://")
                or url.startswith("devtools://")
                or url.startswith("about:")
            ):
                continue
            if "pocketoption.com" not in combined:
                continue

            lower_url = url.lower()
            if (
                "/cabinet/demo-quick-high-low/" in lower_url
                or "/cabinet/quick-high-low/" in lower_url
                or "/cabinet/demo-high-low/" in lower_url
                or "/cabinet/high-low/" in lower_url
            ):
                exact_pages.append(target)
            elif "/cabinet/" in lower_url:
                cabinet_pages.append(target)
            else:
                pocket_pages.append(target)

        if exact_pages:
            return exact_pages[0]
        if cabinet_pages:
            return cabinet_pages[0]
        if pocket_pages:
            return pocket_pages[0]
        return None

    def wait_for_target(self) -> dict[str, Any]:
        while True:
            try:
                if not self.is_port_open():
                    print(c(
                        f"[WAIT] DevTools port {self.host}:{self.port} is not reachable. "
                        "Open Chrome with remote debugging first.",
                        Ansi.YELLOW,
                    ))
                    time.sleep(RECONNECT_DELAY_SECONDS)
                    continue

                targets = self.fetch_targets()
                target = self.choose_target(targets)

                if target is not None:
                    mode = detect_po_mode(str(target.get("url", "")))
                    print(c(
                        f"[TARGET] mode={mode} | {target.get('title', '')} | {target.get('url', '')}",
                        Ansi.BRIGHT_GREEN,
                    ))
                    return target

                print(c("[WAIT] No Pocket Option target page found yet.", Ansi.YELLOW))
            except urllib.error.URLError as exc:
                print(c(f"[ERROR] DevTools target fetch failed: {exc}", Ansi.RED))
            except json.JSONDecodeError as exc:
                print(c(f"[ERROR] Invalid DevTools JSON: {exc}", Ansi.RED))
            except Exception as exc:
                print(c(f"[ERROR] Unexpected target discovery error: {exc}", Ansi.RED))

            time.sleep(RECONNECT_DELAY_SECONDS)


# =============================================================================
# PAYLOAD DECODER
# =============================================================================

class PayloadDecoder:
    CONTROL_EVENTS = {"auth", "changeSymbol", "loadHistoryPeriod", "ps"}

    def decode_socketio_event(self, payload: str) -> tuple[Optional[str], Any]:
        if not isinstance(payload, str) or not payload.startswith("42"):
            return None, None
        try:
            parsed = json.loads(payload[2:])
        except Exception:
            return None, None
        if isinstance(parsed, list) and parsed:
            event_name = parsed[0] if isinstance(parsed[0], str) else None
            event_data = parsed[1] if len(parsed) > 1 else None
            return event_name, event_data
        return None, None

    def decode_direct_json(self, payload: str) -> Any:
        if not isinstance(payload, str):
            return None
        stripped = payload.strip()
        if not stripped or stripped[0] not in "[{":
            return None
        try:
            return json.loads(stripped)
        except Exception:
            return None

    def decode_base64_json(self, payload: str) -> Any:
        if not isinstance(payload, str):
            return None
        stripped = payload.strip()
        if not stripped:
            return None
        try:
            padded = stripped + "=" * ((4 - len(stripped) % 4) % 4)
            decoded = base64.b64decode(padded).decode("utf-8")
            return json.loads(decoded)
        except Exception:
            return None

    def _extract_recursive(self, obj: Any) -> list[Any]:
        results: list[Any] = []
        if obj is None:
            return results

        if isinstance(obj, str):
            nested_json = self.decode_direct_json(obj)
            if nested_json is not None:
                return self._extract_recursive(nested_json)

            nested_base64 = self.decode_base64_json(obj)
            if nested_base64 is not None:
                return self._extract_recursive(nested_base64)

            return results

        results.append(obj)

        if isinstance(obj, dict):
            for value in obj.values():
                results.extend(self._extract_recursive(value))
        elif isinstance(obj, list):
            for item in obj:
                results.extend(self._extract_recursive(item))

        return results

    def extract_objects(self, payload: str) -> tuple[Optional[str], Any, list[Any]]:
        event_name, event_data = self.decode_socketio_event(payload)
        objects: list[Any] = []

        if event_name is not None:
            if event_data is not None:
                objects.extend(self._extract_recursive(event_data))
            return event_name, event_data, objects

        direct_json = self.decode_direct_json(payload)
        if direct_json is not None:
            return None, None, self._extract_recursive(direct_json)

        decoded = self.decode_base64_json(payload)
        if decoded is not None:
            return None, None, self._extract_recursive(decoded)

        return None, None, []


# =============================================================================
# DEVTOOLS SOCKET SNIFFER
# =============================================================================

class DevToolsSocketSniffer:
    def __init__(self) -> None:
        self.discovery = DevToolsDiscovery()
        self.decoder = PayloadDecoder()
        self.runtime_store = RuntimeStore(runtime_state_dir())
        self._runtime_lock = threading.RLock()
        self._heartbeat_stop = threading.Event()
        self.trade_executor = TradeExecutor(
            mode=str(get_param("executor_mode", "demo")).lower(),
            dry_run=self._bool_param("executor_dry_run", True),
            result_callback=self.on_trade_executor_result,
        )

        self.assets: dict[str, AssetRuntime] = {}

        self.current_devtools_ws_url: Optional[str] = None
        self.current_target_url = ""

        self.socket_urls: dict[str, str] = {}
        self.market_request_sessions: dict[str, int] = {}
        self.next_market_session_id = 0

        self.last_status_lines: dict[str, str] = {}
        self.last_status_ts: dict[str, float] = {}
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="POCandleHeartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def _bool_param(self, name: str, default: bool) -> bool:
        value = get_param(name, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _execution_enabled(self) -> bool:
        return self._bool_param("execution_enabled", True)

    def _signal_expiry(self) -> str:
        return str(get_param("signal_expiry", "1M")).upper()

    def reset_runtime_state(self) -> None:
        with self._runtime_lock:
            self.assets.clear()
            self.socket_urls.clear()
            self.market_request_sessions.clear()
            self.next_market_session_id = 0
            self.last_status_lines.clear()
            self.last_status_ts.clear()

    def clear_asset_status(self, asset: str) -> None:
        self.last_status_lines.pop(asset, None)
        self.last_status_ts.pop(asset, None)

    def log_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if not event_log_enabled():
            return
        try:
            self.runtime_store.append_event(event_type, payload)
        except Exception:
            pass

    def _restore_asset_runtime(self, asset: str, runtime: AssetRuntime) -> None:
        if not persist_runtime_state_enabled():
            return

        payload = self.runtime_store.load_asset_state(asset)
        if not payload:
            return

        schema_version = int(payload.get("schema_version", 0) or 0) if isinstance(payload, dict) else 0
        if schema_version != RUNTIME_STATE_SCHEMA_VERSION:
            print(c(
                f"[RESTORE SKIP] {asset} -> stale runtime state schema v{schema_version}",
                Ansi.YELLOW,
            ))
            return

        restored_candles = runtime.engine.restore_state(payload)
        runtime.restored_from_disk = restored_candles > 0 or runtime.engine.current_candle is not None

        if runtime.restored_from_disk:
            self.rebuild_runtime_from_history(runtime)
            print(c(
                f"[RESTORE] {asset} -> candles={len(runtime.engine.closed_candle_history)} | "
                f"current={'YES' if runtime.engine.current_candle is not None else 'NO'}",
                Ansi.BLUE,
            ))
            self.log_event(
                "runtime_restored",
                {
                    "asset": asset,
                    "candles": len(runtime.engine.closed_candle_history),
                    "has_current": runtime.engine.current_candle is not None,
                },
            )

    def _persist_asset_runtime(self, asset: str, runtime: AssetRuntime, force: bool = False) -> None:
        if not persist_runtime_state_enabled():
            return

        now = time.time()
        if not force and (now - runtime.last_persist_wall_ts) < state_flush_interval_seconds():
            return

        state = runtime.engine.export_state(persisted_candle_limit())
        state["history_loaded"] = runtime.history_loaded
        state["data_loaded"] = runtime.data_loaded
        state["active_session_id"] = runtime.active_session_id

        try:
            self.runtime_store.save_asset_state(asset, state)
            runtime.last_persist_wall_ts = now
        except Exception as exc:
            print(c(f"[STATE SAVE ERROR] {asset} | {exc}", Ansi.BRIGHT_RED))

    def _heartbeat_loop(self) -> None:
        while not self._heartbeat_stop.is_set():
            try:
                with self._runtime_lock:
                    assets = list(self.assets.items())

                for asset, runtime in assets:
                    with self._runtime_lock:
                        closed_candles = runtime.engine.flush_due_candles()
                        for candle in closed_candles:
                            self._handle_closed_candle(asset, runtime, candle, source="heartbeat")
                        self.maybe_print_status(asset)
                        self._persist_asset_runtime(asset, runtime)
            except Exception as exc:
                print(c(f"[HEARTBEAT ERROR] {exc}", Ansi.BRIGHT_RED))

            self._heartbeat_stop.wait(0.10)

    def get_asset_runtime(self, asset: str) -> AssetRuntime:
        with self._runtime_lock:
            runtime = self.assets.get(asset)
            if runtime is None:
                runtime = AssetRuntime(
                    engine=CandleEngine(asset),
                    trend=TrendEngine(asset),
                    sr=SREngine(asset),
                )
                self.assets[asset] = runtime
                self._restore_asset_runtime(asset, runtime)
            return runtime

    def begin_asset_session(self, asset: str, session_id: int) -> AssetRuntime:
        with self._runtime_lock:
            runtime = self.get_asset_runtime(asset)

            if runtime.active_session_id != session_id:
                previous_session_id = runtime.active_session_id
                runtime.active_session_id = session_id
                runtime.session_ids_seen.add(session_id)

                if previous_session_id == -1:
                    self.clear_asset_status(asset)
                else:
                    print(c(
                        f"[SESSION] {asset} session#{previous_session_id} -> session#{session_id} | preserving candle state",
                        Ansi.DIM + Ansi.BLUE,
                    ))

            return runtime

    def is_target_socket(self, url: str) -> bool:
        lowered = url.lower()
        if any(hint in lowered for hint in IGNORE_SOCKET_HINTS):
            return False
        return any(hint in lowered for hint in TARGET_SOCKET_HINTS)

    def is_market_socket(self, url: str) -> bool:
        lowered = url.lower()
        if any(hint in lowered for hint in IGNORE_SOCKET_HINTS):
            return False
        return any(hint in lowered for hint in MARKET_SOCKET_HINTS)

    def maybe_print_status(self, asset: str) -> None:
        runtime = self.get_asset_runtime(asset)
        candle_status = runtime.engine.status_line()
        trend_status = runtime.trend.status_line(runtime.engine.last_price)
        status = f"{candle_status} | {trend_status}"

        now = time.time()
        last_line = self.last_status_lines.get(asset, "")
        last_ts = self.last_status_ts.get(asset, 0.0)

        if status != last_line or (now - last_ts) >= status_print_interval_seconds():
            print(f"[LIVE] {status}")
            self.last_status_lines[asset] = status
            self.last_status_ts[asset] = now

    def print_closed_candle(self, asset: str, candle: Candle) -> None:
        point_size = infer_price_step(candle.close)
        ohlc_text = (
            f"{format_price(candle.open, point_size)}/"
            f"{format_price(candle.high, point_size)}/"
            f"{format_price(candle.low, point_size)}/"
            f"{format_price(candle.close, point_size)}"
        )
        candle_color = Ansi.BRIGHT_GREEN if candle.close >= candle.open else Ansi.BRIGHT_RED
        source_text = "SYN" if candle.synthetic else "LIVE"
        source_color = Ansi.BRIGHT_MAGENTA if candle.synthetic else Ansi.BRIGHT_CYAN
        print(
            f"[CLOSE] {c(asset, Ansi.BRIGHT_CYAN)} | "
            f"src={c(source_text, source_color)} | "
            f"bucket={int(candle.start_ts)} | "
            f"ohlc={c(ohlc_text, candle_color)} | "
            f"ticks={c(str(candle.tick_count), Ansi.BRIGHT_YELLOW)}"
        )

    def print_trend_snapshot(self, asset: str, runtime: AssetRuntime) -> None:
        snapshot = runtime.trend.current_snapshot
        if snapshot is None:
            return

        if snapshot.mode == "UPTREND":
            mode_color = Ansi.BRIGHT_GREEN
        elif snapshot.mode == "DOWNTREND":
            mode_color = Ansi.BRIGHT_RED
        elif snapshot.mode == "RANGE":
            mode_color = Ansi.BRIGHT_YELLOW
        else:
            mode_color = Ansi.DIM + Ansi.WHITE

        phase_color = Ansi.BRIGHT_CYAN
        if snapshot.phase == "DISPLACEMENT":
            phase_color = Ansi.BRIGHT_MAGENTA
        elif snapshot.phase in ("CONFIRMED", "RESUMPTION", "BREAKOUT"):
            phase_color = Ansi.BRIGHT_GREEN
        elif snapshot.phase in ("REACTION", "PULLBACK", "DEEP_RETEST", "RETEST"):
            phase_color = Ansi.BRIGHT_YELLOW
        elif snapshot.phase in ("RESET", "FAILED_DISPLACEMENT"):
            phase_color = Ansi.BRIGHT_RED

        shelf_text = "NONE"
        shelf_color = Ansi.DIM + Ansi.WHITE
        if snapshot.active_shelf_price is not None:
            point_size = infer_price_step(runtime.engine.last_price or snapshot.active_shelf_price)
            shelf_text = f"{snapshot.active_shelf_side}@{format_price(snapshot.active_shelf_price, point_size)}"
            shelf_color = Ansi.BRIGHT_GREEN if snapshot.active_shelf_side == "BUY" else Ansi.BRIGHT_RED

        print(
            f"[TREND] {c(asset, Ansi.BRIGHT_CYAN)} | "
            f"mode={c(snapshot.mode, mode_color)} | "
            f"phase={c(snapshot.phase, phase_color)} | "
            f"break={c(snapshot.last_break_direction, Ansi.BRIGHT_BLUE)} | "
            f"shelf={c(shelf_text, shelf_color)} | "
            f"disp={c('YES' if snapshot.displacement else 'NO', Ansi.BRIGHT_MAGENTA if snapshot.displacement else Ansi.DIM + Ansi.WHITE)}"
        )

    def _flags_text(self, flags: dict[str, bool]) -> str:
        return (
            f"bc{int(flags.get('buy_continuation_ready', False))}"
            f"/sc{int(flags.get('sell_continuation_ready', False))}"
            f"/br{int(flags.get('buy_reversal_ready', False))}"
            f"/sr{int(flags.get('sell_reversal_ready', False))}"
        )

    def _signal_setup_key(self, signal: Signal) -> str:
        shelf_price = (
            format_price(signal.shelf_price, infer_price_step(signal.price))
            if signal.shelf_price is not None
            else "-"
        )
        leg_start_ts = int(signal.leg_start_ts or 0)
        return (
            f"{signal.asset}|{signal.side}|{signal.entry_source}|{signal.reason}|"
            f"{signal.sr_reference_source}|{signal.shelf_side}|{shelf_price}|{leg_start_ts}"
        )

    def _print_signal_block(self, message: str) -> None:
        divider = c("-" * 118, Ansi.DIM + Ansi.WHITE)
        print()
        print(divider)
        print(message)
        print(divider)
        print()

    def print_signal(self, signal: Signal) -> None:
        side_color = Ansi.BRIGHT_GREEN if signal.side == "BUY" else Ansi.BRIGHT_RED
        reason_color = (
            Ansi.BRIGHT_MAGENTA if signal.entry_source == "SR_REVERSAL"
            else Ansi.BRIGHT_GREEN if "CONTINUATION" in signal.entry_source
            else Ansi.BRIGHT_CYAN
        )
        route_color = (
            Ansi.BRIGHT_MAGENTA if signal.route_mode in ("INVERSE_LOGIC", "SR_REVERSAL")
            else Ansi.BRIGHT_GREEN if signal.route_mode in ("TREND_CONTINUATION", "REGULAR_CONTINUATION", "BREAK_CONTINUATION", "BREAK_RETEST_CONTINUATION")
            else Ansi.BRIGHT_YELLOW
        )
        shelf_color = (
            Ansi.BRIGHT_GREEN if signal.shelf_side == "BUY"
            else Ansi.BRIGHT_RED if signal.shelf_side == "SELL"
            else Ansi.DIM + Ansi.WHITE
        )
        shelf_text = (
            f"{signal.shelf_side}@{format_price(signal.shelf_price, infer_price_step(signal.price))}"
            if signal.shelf_price is not None
            else "NONE"
        )
        leg_color = Ansi.BRIGHT_GREEN if signal.leg_direction == "UP" else Ansi.BRIGHT_RED
        leg_text = f"{signal.leg_direction}:{signal.leg_points:.1f}pt"
        sr_bits: list[str] = [f"state={signal.sr_state}"]
        if signal.sr_reference_source != "NONE":
            sr_bits.append(f"src={signal.sr_reference_source}")
        if signal.trigger_price is not None:
            sr_bits.append(f"trig={format_price(signal.trigger_price, infer_price_step(signal.trigger_price))}")
        if signal.support_distance_points is not None:
            sr_bits.append(f"dSup={signal.support_distance_points:.1f}")
        if signal.resistance_distance_points is not None:
            sr_bits.append(f"dRes={signal.resistance_distance_points:.1f}")
        self._print_signal_block(
            f"[ENTRY] {c(signal.side, side_color)} | "
            f"{c(signal.asset, Ansi.BRIGHT_CYAN)} | "
            f"expiry={c(signal.expiry, Ansi.BRIGHT_YELLOW)} | "
            f"src={c(signal.entry_source, reason_color)} | "
            f"setup={c(signal.reason, reason_color)} | "
            f"base={c(signal.base_side, Ansi.BRIGHT_GREEN if signal.base_side == 'BUY' else Ansi.BRIGHT_RED)} | "
            f"route={c(signal.route_mode, route_color)} | "
            f"mode={c(signal.mode, side_color)} | "
            f"phase={c(signal.phase, Ansi.BRIGHT_CYAN)} | "
            f"break={c(signal.last_break_direction, Ansi.BRIGHT_BLUE)} | "
            f"leg={c(leg_text, leg_color)} | "
            f"shelf={c(shelf_text, shelf_color)} | "
            f"sr={c(','.join(sr_bits), Ansi.BRIGHT_YELLOW)} | "
            f"pb={c(f'{signal.pullback_ratio:.2f}', Ansi.BRIGHT_YELLOW)} | "
            f"flags={c(self._flags_text(signal.flags), Ansi.BRIGHT_CYAN)}"
        )

    def print_sr_reversal_arm(self, signal: Signal) -> None:
        if signal.trigger_price is None:
            return
        trigger_color = Ansi.BRIGHT_GREEN if signal.side == "BUY" else Ansi.BRIGHT_RED
        self._print_signal_block(
            f"[ARM] {c(signal.side, trigger_color)} {c(signal.asset, Ansi.BRIGHT_CYAN)} | "
            f"src={c(signal.entry_source, Ansi.BRIGHT_MAGENTA)} | "
            f"state={c(signal.sr_state, Ansi.BRIGHT_YELLOW)} | "
            f"trig={c(format_price(signal.trigger_price, infer_price_step(signal.trigger_price)), trigger_color)}"
        )

    def print_sr_reversal_trigger(self, signal: Signal, live_price: float) -> None:
        if signal.trigger_price is None:
            return
        trigger_color = Ansi.BRIGHT_GREEN if signal.side == "BUY" else Ansi.BRIGHT_RED
        point_size = infer_price_step(signal.trigger_price)
        self._print_signal_block(
            f"[ARM FIRE] {c(signal.side, trigger_color)} {c(signal.asset, Ansi.BRIGHT_CYAN)} | "
            f"live={c(format_price(live_price, point_size), trigger_color)} | "
            f"trig={c(format_price(signal.trigger_price, point_size), trigger_color)} | "
            f"src={c(signal.entry_source, Ansi.BRIGHT_MAGENTA)}"
        )

    def print_trade_queue_result(
        self,
        signal: Signal,
        result: dict[str, Any],
        copy_index: int = 1,
        copy_total: int = 1,
    ) -> None:
        copy_text = f"copy={copy_index}/{copy_total} | " if copy_total > 1 else ""
        route_queue_color = (
            Ansi.BRIGHT_MAGENTA if signal.route_mode in ("INVERSE_LOGIC", "SR_REVERSAL")
            else Ansi.BRIGHT_GREEN if signal.route_mode in ("TREND_CONTINUATION", "REGULAR_CONTINUATION", "BREAK_CONTINUATION", "BREAK_RETEST_CONTINUATION")
            else Ansi.BRIGHT_YELLOW
        )
        setup_queue_color = (
            Ansi.BRIGHT_MAGENTA if signal.entry_source == "SR_REVERSAL"
            else Ansi.BRIGHT_GREEN if "CONTINUATION" in signal.entry_source
            else Ansi.BRIGHT_CYAN
        )
        if result.get("ok") and result.get("queued"):
            self._print_signal_block(
                f"[QUEUE] {c('#' + str(result.get('job_id', '-')), Ansi.BRIGHT_BLUE)} | "
                f"{c(signal.side, Ansi.BRIGHT_GREEN if signal.side == 'BUY' else Ansi.BRIGHT_RED)} "
                f"{c(signal.asset, Ansi.BRIGHT_CYAN)} | "
                f"{c(copy_text, Ansi.BRIGHT_MAGENTA) if copy_text else ''}"
                f"route={c(signal.route_mode, route_queue_color)} | "
                f"expiry={c(signal.expiry, Ansi.BRIGHT_YELLOW)} | "
                f"src={c(signal.entry_source, setup_queue_color)} | "
                f"setup={c(signal.reason, setup_queue_color)} | "
                f"phase={c(signal.phase, Ansi.BRIGHT_CYAN)}"
            )
            return

        self._print_signal_block(
            f"[QUEUE FAIL] {c(signal.asset, Ansi.BRIGHT_CYAN)} | "
            f"{c(copy_text, Ansi.BRIGHT_MAGENTA) if copy_text else ''}"
            f"reason={c(str(result.get('reason', 'unknown')), Ansi.BRIGHT_RED)} | "
            f"stage={c(str(result.get('stage', 'queue')), Ansi.BRIGHT_RED)}"
        )

    def on_trade_executor_result(self, result: dict[str, Any], signal: dict[str, Any]) -> None:
        status_text = "EXEC OK" if result.get("ok") else "EXEC FAIL"
        status_color = Ansi.BRIGHT_GREEN if result.get("ok") else Ansi.BRIGHT_RED
        asset_result = result.get("asset_result", {}) if isinstance(result.get("asset_result"), dict) else {}
        expiry_result = result.get("expiry_result", {}) if isinstance(result.get("expiry_result"), dict) else {}
        amount_result = result.get("amount_result", {}) if isinstance(result.get("amount_result"), dict) else {}
        action_bits: list[str] = []
        if asset_result:
            action_bits.append(f"asset={'switch' if asset_result.get('changed') else 'keep'}")
        if expiry_result:
            action_bits.append(f"expiry={'set' if expiry_result.get('changed') else 'keep'}")
        if amount_result:
            action_bits.append(f"amount={'set' if amount_result.get('changed') else 'keep'}")
        copy_index = int(to_float(signal.get("trade_copy_index")) or 1)
        copy_total = int(to_float(signal.get("trade_copy_total")) or 1)
        if copy_total > 1:
            action_bits.append(f"copy={copy_index}/{copy_total}")
        entry_source = str(signal.get("entry_source", "") or "").strip()
        if entry_source:
            action_bits.append(f"src={entry_source}")
        route_mode = str(signal.get("route_mode", "") or "").strip()
        if route_mode:
            action_bits.append(f"route={route_mode}")

        self._print_signal_block(
            f"[{status_text}] {c('#' + str(result.get('job_id', '-')), Ansi.BRIGHT_BLUE)} | "
            f"{c(str(result.get('side', signal.get('side', '-'))), Ansi.BRIGHT_GREEN if str(result.get('side', signal.get('side', '-'))) == 'BUY' else Ansi.BRIGHT_RED)} "
            f"{c(str(result.get('asset', signal.get('asset', '-'))), Ansi.BRIGHT_CYAN)} | "
            f"age={c(str(result.get('queue_age_seconds', '-')) + 's', status_color)} | "
            f"{c(', '.join(action_bits) if action_bits else str(result.get('reason', 'done')), Ansi.WHITE)}"
        )
        self.log_event(
            "trade_execution",
            {
                "asset": str(result.get("asset", signal.get("asset", "-"))),
                "side": str(result.get("side", signal.get("side", "-"))),
                "expiry": str(result.get("expiry", signal.get("expiry", "-"))),
                "ok": bool(result.get("ok")),
                "queue_age_seconds": result.get("queue_age_seconds"),
                "result": result,
            },
        )

    def rebuild_runtime_from_history(self, runtime: AssetRuntime) -> None:
        runtime.trend.rebuild_from_history(runtime.engine.closed_candle_history)
        runtime.sr.rebuild_from_history(runtime.engine.closed_candle_history)

    def _sr_signal_intent(
        self,
        sr_context: dict[str, Any],
    ) -> Optional[SignalIntent]:
        if not get_bool_param("sr_signals_enabled", True):
            return None

        state = str(sr_context.get("state", "UNKNOWN") or "UNKNOWN")
        support_source = str(sr_context.get("support_reference_source", "NONE") or "NONE")
        resistance_source = str(sr_context.get("resistance_reference_source", "NONE") or "NONE")
        support_trigger_price = to_float(sr_context.get("support_trigger_price"))
        resistance_trigger_price = to_float(sr_context.get("resistance_trigger_price"))

        if state in ("AT_FLIPPED_SUPPORT", "LEAVING_FLIPPED_SUPPORT") and get_bool_param("sr_allow_break_continuation", True):
            return SignalIntent(
                side="BUY",
                base_side="BUY",
                reason="sr_break_retest_buy",
                entry_source="SR_BREAK_RETEST_CONTINUATION",
                route_mode="BREAK_RETEST_CONTINUATION",
                route_reason="broken_resistance_retest_hold",
                sr_state=state,
                sr_reference_source=support_source,
            )

        if state in ("AT_FLIPPED_RESISTANCE", "LEAVING_FLIPPED_RESISTANCE") and get_bool_param("sr_allow_break_continuation", True):
            return SignalIntent(
                side="SELL",
                base_side="SELL",
                reason="sr_break_retest_sell",
                entry_source="SR_BREAK_RETEST_CONTINUATION",
                route_mode="BREAK_RETEST_CONTINUATION",
                route_reason="broken_support_retest_hold",
                sr_state=state,
                sr_reference_source=resistance_source,
            )

        if state in ("AT_SUPPORT", "LEAVING_SUPPORT") and get_bool_param("sr_allow_inverse_logic", True):
            return SignalIntent(
                side="BUY",
                base_side="SELL",
                reason="sr_reversal_buy",
                entry_source="SR_REVERSAL",
                route_mode="SR_REVERSAL",
                route_reason="sell_into_support",
                sr_state=state,
                sr_reference_source=support_source,
                trigger_price=support_trigger_price,
            )

        if state in ("AT_RESISTANCE", "LEAVING_RESISTANCE") and get_bool_param("sr_allow_inverse_logic", True):
            return SignalIntent(
                side="SELL",
                base_side="BUY",
                reason="sr_reversal_sell",
                entry_source="SR_REVERSAL",
                route_mode="SR_REVERSAL",
                route_reason="buy_into_resistance",
                sr_state=state,
                sr_reference_source=resistance_source,
                trigger_price=resistance_trigger_price,
            )

        return None

    def _trend_signal_intent(
        self,
        asset: str,
        candle: Candle,
        runtime: AssetRuntime,
        flags: dict[str, bool],
        trend_context: dict[str, Any],
        sr_context: dict[str, Any],
    ) -> Optional[SignalIntent]:
        chosen: Optional[tuple[str, str]] = None
        if flags.get("buy_continuation_ready"):
            chosen = ("BUY", "trend_continuation_buy")
        elif flags.get("sell_continuation_ready"):
            chosen = ("SELL", "trend_continuation_sell")

        if chosen is None:
            return None

        base_side, reason = chosen
        final_side = base_side
        route_mode = "TREND_CONTINUATION"
        route_reason = "independent_trend_lane"
        if reverse_trade_side_enabled():
            final_side = "SELL" if base_side == "BUY" else "BUY"
            route_mode = "LEGACY_INVERSE"
            route_reason = "reverse_trade_side"

        reference_source = (
            str(sr_context.get("support_reference_source", "NONE") or "NONE")
            if final_side == "BUY"
            else str(sr_context.get("resistance_reference_source", "NONE") or "NONE")
        )
        self.log_event(
            "signal_router",
            {
                "asset": asset,
                "bucket": int(candle.start_ts),
                "base_side": base_side,
                "final_side": final_side,
                "allowed": True,
                "reason": reason,
                "route_mode": route_mode,
                "route_reason": route_reason,
                "sr_state": str(sr_context.get("state", "UNKNOWN") or "UNKNOWN"),
                "trend_mode": trend_context.get("mode"),
                "trend_phase": trend_context.get("phase"),
                "sr_context": sr_context,
            },
        )
        return SignalIntent(
            side=final_side,
            base_side=base_side,
            reason=reason,
            entry_source="TREND_CONTINUATION",
            route_mode=route_mode,
            route_reason=route_reason,
            sr_state=str(sr_context.get("state", "UNKNOWN") or "UNKNOWN"),
            sr_reference_source=reference_source,
        )

    def _route_signal_decision(
        self,
        asset: str,
        candle: Candle,
        runtime: AssetRuntime,
        base_side: str,
        reason: str,
        trend_context: dict[str, Any],
    ) -> Any:
        sr_context = runtime.sr.execution_context()
        decision = route_trade_signal(
            base_side=base_side,
            trend_context=trend_context,
            sr_context=sr_context,
            legacy_reverse_trade_side=reverse_trade_side_enabled(),
        )
        self.log_event(
            "signal_router",
            {
                "asset": asset,
                "bucket": int(candle.start_ts),
                "base_side": base_side,
                "final_side": decision.final_side,
                "allowed": decision.allowed,
                "reason": reason,
                "route_mode": decision.route_mode,
                "route_reason": decision.route_reason,
                "sr_state": decision.sr_state,
                "trend_mode": trend_context.get("mode"),
                "trend_phase": trend_context.get("phase"),
                "sr_context": sr_context,
            },
        )
        if not decision.allowed and sr_router_log_decisions_enabled():
            print(
                f"[ROUTE SKIP] {c(asset, Ansi.BRIGHT_CYAN)} | "
                f"base={c(base_side, Ansi.BRIGHT_GREEN if base_side == 'BUY' else Ansi.BRIGHT_RED)} | "
                f"state={c(decision.sr_state, Ansi.BRIGHT_YELLOW)} | "
                f"reason={c(decision.route_reason, Ansi.BRIGHT_RED)}"
            )
        return decision

    def _leg_points_from_context(self, context: dict[str, Any], fallback_price: float) -> float:
        leg_direction = str(context.get("leg_direction", "NONE") or "NONE").upper()
        leg_break_price = to_float(context.get("leg_break_price"))
        leg_extreme_price = to_float(context.get("leg_extreme_price"))

        if leg_break_price is None or leg_extreme_price is None:
            return 0.0

        anchor_price = leg_extreme_price if leg_extreme_price is not None else fallback_price
        point_size = infer_price_step(anchor_price)
        if point_size <= 0.0:
            return 0.0

        if leg_direction == "UP":
            move = leg_extreme_price - leg_break_price
        elif leg_direction == "DOWN":
            move = leg_break_price - leg_extreme_price
        else:
            return 0.0

        return max(0.0, move / point_size)

    def _leg_points_allowed(self, leg_points: float) -> bool:
        minimum = trend_min_leg_points()
        maximum = trend_max_leg_points()
        if minimum > 0.0 and maximum > 0.0 and maximum < minimum:
            maximum = minimum

        if minimum > 0.0 and leg_points < minimum:
            return False

        if maximum > 0.0 and leg_points > maximum:
            return False

        return True

    def _build_signal_from_intent(
        self,
        asset: str,
        candle: Candle,
        context: dict[str, Any],
        sr_context: dict[str, Any],
        flags: dict[str, bool],
        intent: SignalIntent,
    ) -> Optional[Signal]:
        leg_points = self._leg_points_from_context(context, candle.close)

        if intent.entry_source == "TREND_CONTINUATION" and not self._leg_points_allowed(leg_points):
            self.log_event(
                "signal_filtered_leg_points",
                {
                    "asset": asset,
                    "side": intent.side,
                    "base_side": intent.base_side,
                    "entry_source": intent.entry_source,
                    "phase": context.get("phase"),
                    "reason": intent.reason,
                    "leg_direction": context.get("leg_direction"),
                    "leg_points": leg_points,
                    "min_leg_points": trend_min_leg_points(),
                    "max_leg_points": trend_max_leg_points(),
                },
            )
            return None

        if intent.entry_source != "TREND_CONTINUATION":
            self.log_event(
                "signal_router",
                {
                    "asset": asset,
                    "bucket": int(candle.start_ts),
                    "base_side": intent.base_side,
                    "final_side": intent.side,
                    "allowed": True,
                    "reason": intent.reason,
                    "route_mode": intent.route_mode,
                    "route_reason": intent.route_reason,
                    "sr_state": intent.sr_state,
                    "trend_mode": context.get("mode"),
                    "trend_phase": context.get("phase"),
                    "sr_context": sr_context,
                },
            )

        return Signal(
            asset=asset,
            side=intent.side,
            base_side=intent.base_side,
            expiry=self._signal_expiry(),
            price=candle.close,
            candle_start_ts=candle.start_ts,
            reason=intent.reason,
            mode=context["mode"],
            phase=context["phase"],
            entry_source=intent.entry_source,
            route_mode=intent.route_mode,
            route_reason=intent.route_reason,
            sr_state=intent.sr_state,
            sr_reference_source=intent.sr_reference_source,
            trigger_price=intent.trigger_price,
            shelf_price=context["active_shelf_price"],
            shelf_side=context["active_shelf_side"],
            shelf_source=context["active_shelf_source"],
            pullback_ratio=float(context["pullback_ratio"] or 0.0),
            last_break_direction=context["last_break_direction"],
            leg_start_ts=context["leg_start_ts"],
            leg_direction=str(context.get("leg_direction", "NONE") or "NONE"),
            leg_break_price=to_float(context.get("leg_break_price")),
            leg_extreme_price=to_float(context.get("leg_extreme_price")),
            leg_points=leg_points,
            support_distance_points=to_float(sr_context.get("support_distance_points")),
            resistance_distance_points=to_float(sr_context.get("resistance_distance_points")),
            nearest_support_price=to_float(sr_context.get("nearest_support_price")),
            nearest_resistance_price=to_float(sr_context.get("nearest_resistance_price")),
            armed=intent.entry_source == "SR_REVERSAL",
            flags=flags,
        )

    def _build_signals_from_runtime(
        self,
        asset: str,
        runtime: AssetRuntime,
        candle: Candle,
    ) -> list[Signal]:
        flags = runtime.trend.entry_flags()
        context = runtime.trend.execution_context()
        sr_context = runtime.sr.execution_context()

        intents: list[SignalIntent] = []

        sr_intent = self._sr_signal_intent(sr_context)
        if sr_intent is not None:
            intents.append(sr_intent)

        trend_intent = self._trend_signal_intent(asset, candle, runtime, flags, context, sr_context)
        if trend_intent is not None:
            intents.append(trend_intent)

        signals: list[Signal] = []
        for intent in intents:
            signal = self._build_signal_from_intent(
                asset=asset,
                candle=candle,
                context=context,
                sr_context=sr_context,
                flags=flags,
                intent=intent,
            )
            if signal is not None:
                signals.append(signal)
        return signals

    def _signal_key(self, signal: Signal) -> str:
        return (
            f"{signal.asset}|{signal.side}|{int(signal.candle_start_ts)}|"
            f"{signal.entry_source}|{signal.reason}|{signal.mode}|{signal.phase}"
        )

    def _signal_track_key(self, signal: Signal) -> str:
        return f"{signal.asset}|{signal.entry_source}|{signal.reason}|{signal.side}"

    def _release_signal_setup_cooldown(
        self,
        runtime: AssetRuntime,
        setup_key: str,
        candle_start_ts: float,
    ) -> None:
        stored_ts = runtime.last_signal_setup_ts_by_key.get(setup_key)
        if stored_ts == candle_start_ts:
            runtime.last_signal_setup_ts_by_key.pop(setup_key, None)

    def _clear_pending_sr_reversal(
        self,
        asset: str,
        runtime: AssetRuntime,
        reason: str,
        release_setup_cooldown: bool = False,
    ) -> None:
        pending = runtime.pending_sr_reversal
        if pending is None:
            return
        if release_setup_cooldown:
            self._release_signal_setup_cooldown(
                runtime,
                pending.setup_key,
                pending.signal.candle_start_ts,
            )
        runtime.pending_sr_reversal = None
        self.log_event(
            "sr_reversal_arm_cleared",
            {
                "asset": asset,
                "side": pending.signal.side,
                "reason": reason,
                "trigger_price": pending.signal.trigger_price,
                "signal_bucket": int(pending.signal.candle_start_ts),
            },
        )

    def _expire_pending_sr_reversal(
        self,
        asset: str,
        runtime: AssetRuntime,
        closed_candle_start_ts: float,
    ) -> None:
        pending = runtime.pending_sr_reversal
        if pending is None:
            return
        if closed_candle_start_ts > pending.signal.candle_start_ts:
            self._clear_pending_sr_reversal(
                asset,
                runtime,
                reason="retest_window_closed",
                release_setup_cooldown=True,
            )

    def _arm_sr_reversal(
        self,
        asset: str,
        runtime: AssetRuntime,
        signal: Signal,
        setup_key: str,
    ) -> None:
        trigger_price = to_float(signal.trigger_price)
        if trigger_price is None:
            print(c(f"[ARM SKIP] {asset} | missing reversal trigger", Ansi.BRIGHT_RED))
            self._release_signal_setup_cooldown(runtime, setup_key, signal.candle_start_ts)
            self.log_event(
                "sr_reversal_arm_skipped",
                {
                    "asset": asset,
                    "side": signal.side,
                    "reason": "missing_trigger_price",
                    "signal_bucket": int(signal.candle_start_ts),
                },
            )
            return

        runtime.pending_sr_reversal = ArmedSRReversal(signal=signal, setup_key=setup_key)
        self.print_sr_reversal_arm(signal)
        self.log_event(
            "sr_reversal_armed",
            {
                "asset": asset,
                "side": signal.side,
                "trigger_price": trigger_price,
                "signal_bucket": int(signal.candle_start_ts),
                "sr_state": signal.sr_state,
                "sr_reference_source": signal.sr_reference_source,
            },
        )

    def _queue_signal(self, signal: Signal) -> None:
        copies = trades_per_signal()

        try:
            for copy_index in range(1, copies + 1):
                signal_payload = {
                    "asset": signal.asset,
                    "side": signal.side,
                    "base_side": signal.base_side,
                    "expiry": signal.expiry,
                    "price": signal.price,
                    "candle_start_ts": signal.candle_start_ts,
                    "reason": signal.reason,
                    "entry_source": signal.entry_source,
                    "armed": signal.armed,
                    "mode": signal.mode,
                    "phase": signal.phase,
                    "route_mode": signal.route_mode,
                    "route_reason": signal.route_reason,
                    "sr_state": signal.sr_state,
                    "sr_reference_source": signal.sr_reference_source,
                    "trigger_price": signal.trigger_price,
                    "shelf_price": signal.shelf_price,
                    "shelf_side": signal.shelf_side,
                    "pullback_ratio": signal.pullback_ratio,
                    "leg_direction": signal.leg_direction,
                    "leg_break_price": signal.leg_break_price,
                    "leg_extreme_price": signal.leg_extreme_price,
                    "leg_points": signal.leg_points,
                    "support_distance_points": signal.support_distance_points,
                    "resistance_distance_points": signal.resistance_distance_points,
                    "nearest_support_price": signal.nearest_support_price,
                    "nearest_resistance_price": signal.nearest_resistance_price,
                    "flags": dict(signal.flags),
                    "trade_copy_index": copy_index,
                    "trade_copy_total": copies,
                }
                result = self.trade_executor.place_trade(signal_payload)
                self.print_trade_queue_result(signal, result, copy_index=copy_index, copy_total=copies)
                self.log_event(
                    "trade_queue",
                    {
                        "asset": signal.asset,
                        "side": signal.side,
                        "expiry": signal.expiry,
                        "reason": signal.reason,
                        "entry_source": signal.entry_source,
                        "phase": signal.phase,
                        "route_mode": signal.route_mode,
                        "route_reason": signal.route_reason,
                        "sr_state": signal.sr_state,
                        "sr_reference_source": signal.sr_reference_source,
                        "trigger_price": signal.trigger_price,
                        "leg_direction": signal.leg_direction,
                        "leg_points": signal.leg_points,
                        "trade_copy_index": copy_index,
                        "trade_copy_total": copies,
                        "queue_result": result,
                    },
                )
        except Exception as exc:
            print(c(f"[TRADE ERROR] {exc}", Ansi.BRIGHT_RED))

    def maybe_execute_live_sr_reversal(
        self,
        asset: str,
        runtime: AssetRuntime,
        ts: float,
        price: float,
    ) -> None:
        pending = runtime.pending_sr_reversal
        if pending is None:
            return

        trigger_price = to_float(pending.signal.trigger_price)
        if trigger_price is None:
            self._clear_pending_sr_reversal(
                asset,
                runtime,
                reason="missing_trigger_price",
                release_setup_cooldown=True,
            )
            return

        if pending.signal.side == "BUY":
            trigger_hit = price <= trigger_price
        else:
            trigger_hit = price >= trigger_price

        if not trigger_hit:
            return

        if not self._execution_enabled():
            print(c("[TRADE SKIP] execution disabled", Ansi.YELLOW))
            self._clear_pending_sr_reversal(
                asset,
                runtime,
                reason="execution_disabled",
                release_setup_cooldown=True,
            )
            return

        current_candle = runtime.engine.current_candle
        triggered_signal = replace(
            pending.signal,
            price=price,
            candle_start_ts=current_candle.start_ts if current_candle is not None else pending.signal.candle_start_ts,
            armed=False,
        )
        runtime.pending_sr_reversal = None
        self.print_sr_reversal_trigger(triggered_signal, price)
        self.log_event(
            "sr_reversal_triggered",
            {
                "asset": asset,
                "side": triggered_signal.side,
                "price": price,
                "trigger_price": trigger_price,
                "tick_ts": ts,
                "signal_bucket": int(pending.signal.candle_start_ts),
                "trigger_bucket": int(triggered_signal.candle_start_ts),
            },
        )
        self._queue_signal(triggered_signal)

    def maybe_execute_closed_candle_signal(
        self,
        asset: str,
        runtime: AssetRuntime,
        candle: Candle,
    ) -> None:
        self._expire_pending_sr_reversal(asset, runtime, candle.start_ts)
        signals = self._build_signals_from_runtime(asset, runtime, candle)
        for signal in signals:
            signal_key = self._signal_key(signal)
            signal_track_key = self._signal_track_key(signal)
            if runtime.last_signal_keys_by_track.get(signal_track_key) == signal_key:
                continue

            setup_key = self._signal_setup_key(signal)
            last_setup_ts = runtime.last_signal_setup_ts_by_key.get(setup_key)
            if last_setup_ts is not None:
                elapsed_candles = int(
                    max(0.0, signal.candle_start_ts - last_setup_ts) / candle_seconds()
                )
                if elapsed_candles < entry_same_setup_cooldown_candles():
                    continue

            runtime.last_signal_key = signal_key
            runtime.last_signal_setup_key = setup_key
            runtime.last_signal_setup_ts = signal.candle_start_ts
            runtime.last_signal_keys_by_track[signal_track_key] = signal_key
            runtime.last_signal_setup_ts_by_key[setup_key] = signal.candle_start_ts
            self.print_signal(signal)

            if signal.entry_source == "SR_REVERSAL":
                if not self._execution_enabled():
                    print(c("[ARM SKIP] execution disabled", Ansi.YELLOW))
                    self._release_signal_setup_cooldown(runtime, setup_key, signal.candle_start_ts)
                    continue
                self._arm_sr_reversal(asset, runtime, signal, setup_key)
                continue

            if not self._execution_enabled():
                print(c("[TRADE SKIP] execution disabled", Ansi.YELLOW))
                continue

            self._queue_signal(signal)

    def try_seed_history_ticks(self, engine: CandleEngine, items: list[Any]) -> int:
        ticks: list[tuple[float, float]] = []

        for item in items:
            if item_looks_like_candle(item):
                continue

            if isinstance(item, dict):
                ts = to_float(
                    first_not_none(
                        item.get("time"),
                        item.get("ts"),
                        item.get("timestamp"),
                        item.get("created_at"),
                    )
                )
                price = to_float(
                    first_not_none(
                        item.get("price"),
                        item.get("value"),
                        item.get("last"),
                        item.get("last_price"),
                        item.get("mid"),
                    )
                )
                if ts is not None and price is not None:
                    ticks.append((ts, price))
                    continue

            if isinstance(item, (list, tuple)):
                if len(item) == 2:
                    ts = to_float(item[0])
                    price = to_float(item[1])
                    if ts is not None and price is not None:
                        ticks.append((ts, price))
                        continue

                if len(item) >= 3 and isinstance(item[0], str):
                    ts = to_float(item[1])
                    price = to_float(item[2])
                    if ts is not None and price is not None:
                        ticks.append((ts, price))
                        continue

        if not ticks:
            return 0

        ticks.sort(key=lambda x: x[0])
        return engine.seed_ticks(ticks)

    def try_seed_history_candles(
        self,
        engine: CandleEngine,
        items: list[Any],
        *,
        strict_spacing: bool = False,
    ) -> int:
        candles: list[Candle] = []

        for item in items:
            ts: Optional[float] = None
            o: Optional[float] = None
            h: Optional[float] = None
            l: Optional[float] = None
            c_: Optional[float] = None

            if isinstance(item, dict):
                ts = to_float(first_not_none(item.get("time"), item.get("ts"), item.get("timestamp")))
                o = to_float(first_not_none(item.get("open"), item.get("o")))
                h = to_float(first_not_none(item.get("high"), item.get("h")))
                l = to_float(first_not_none(item.get("low"), item.get("l")))
                c_ = to_float(first_not_none(item.get("close"), item.get("c")))
            elif isinstance(item, (list, tuple)) and len(item) >= 5:
                raw_ts = to_float(item[0])
                raw_o = to_float(item[1])
                raw_h = to_float(item[2])
                raw_l = to_float(item[3])
                raw_c = to_float(item[4])

                if (
                    raw_ts is not None
                    and raw_o is not None
                    and raw_h is not None
                    and raw_l is not None
                    and raw_c is not None
                ):
                    ts = raw_ts
                    o = raw_o
                    h = raw_h
                    l = raw_l
                    c_ = raw_c

            if (
                ts is not None
                and o is not None
                and h is not None
                and l is not None
                and c_ is not None
            ):
                candles.append(
                    Candle(
                        asset=engine.asset,
                        start_ts=engine._bucket_start(normalize_ts(ts)),
                        open=o,
                        high=h,
                        low=l,
                        close=c_,
                        tick_count=0,
                        synthetic=False,
                    )
                )

        if not candles:
            return 0

        candles.sort(key=lambda candle: candle.start_ts)

        sanitized: list[Candle] = []
        expected_spacing = candle_seconds()
        for candle in candles:
            if sanitized and candle.start_ts == sanitized[-1].start_ts:
                sanitized[-1] = candle
                continue

            if strict_spacing and sanitized:
                spacing = int(round(candle.start_ts - sanitized[-1].start_ts))
                if spacing != expected_spacing:
                    return 0

            sanitized.append(candle)

        return engine.merge_closed_candles(sanitized)

    def bootstrap_asset_payload(
        self,
        asset: str,
        session_id: int,
        source: str,
        items: list[Any],
    ) -> None:
        with self._runtime_lock:
            runtime = self.begin_asset_session(asset, session_id)

            if source == "history":
                if runtime.history_loaded:
                    return

                ticks_loaded = self.try_seed_history_ticks(runtime.engine, items)
                candles_loaded = 0
                policy = "ticks-first"
                if not ticks_loaded:
                    candles_loaded = self.try_seed_history_candles(
                        runtime.engine,
                        items,
                        strict_spacing=True,
                    )
                    policy = "strict-candle-fallback" if candles_loaded else "no-compatible-history"

                if candles_loaded or ticks_loaded:
                    runtime.history_loaded = True
                    self.rebuild_runtime_from_history(runtime)
                    self._persist_asset_runtime(asset, runtime, force=True)
                    print(c(
                        f"[HISTORY] {asset} session#{session_id} -> loaded "
                        f"{candles_loaded} candles / {ticks_loaded} ticks "
                        f"({policy})",
                        Ansi.BLUE,
                    ))
                    self.log_event(
                        "history_loaded",
                        {
                            "asset": asset,
                            "session_id": session_id,
                            "candles_loaded": candles_loaded,
                            "ticks_loaded": ticks_loaded,
                            "policy": policy,
                            "source": source,
                        },
                    )
                return

            if source == "data":
                if runtime.data_loaded:
                    return

                ticks_loaded = self.try_seed_history_ticks(runtime.engine, items)
                candles_loaded = 0
                policy = "ticks-only" if ticks_loaded else "skip-candle-bootstrap"

                if candles_loaded or ticks_loaded:
                    runtime.data_loaded = True
                    self.rebuild_runtime_from_history(runtime)
                    self._persist_asset_runtime(asset, runtime, force=True)
                    print(c(
                        f"[DATA] {asset} session#{session_id} -> loaded "
                        f"{candles_loaded} candles / {ticks_loaded} ticks "
                        f"({policy})",
                        Ansi.BLUE,
                    ))
                    self.log_event(
                        "data_loaded",
                        {
                            "asset": asset,
                            "session_id": session_id,
                            "candles_loaded": candles_loaded,
                            "ticks_loaded": ticks_loaded,
                            "policy": policy,
                            "source": source,
                        },
                    )
                elif items_look_like_candles(items):
                    runtime.data_loaded = True
                    print(c(
                        f"[DATA] {asset} session#{session_id} -> skipped candle bootstrap to preserve live "
                        f"{candle_seconds()}s cadence",
                        Ansi.YELLOW,
                    ))
                    self.log_event(
                        "data_loaded",
                        {
                            "asset": asset,
                            "session_id": session_id,
                            "candles_loaded": 0,
                            "ticks_loaded": 0,
                            "policy": policy,
                            "source": source,
                        },
                    )
                return

    def _handle_closed_candle(
        self,
        asset: str,
        runtime: AssetRuntime,
        candle: Candle,
        source: str,
    ) -> None:
        runtime.trend.process_closed_candle(runtime.engine.closed_candle_history, candle)
        runtime.sr.process_closed_candle(runtime.engine.closed_candle_history, candle)
        self.print_closed_candle(asset, candle)
        self.print_trend_snapshot(asset, runtime)
        self.maybe_execute_closed_candle_signal(asset, runtime, candle)
        self.log_event(
            "candle_close",
            {
                "asset": asset,
                "bucket": int(candle.start_ts),
                "close": candle.close,
                "ticks": candle.tick_count,
                "synthetic": candle.synthetic,
                "source": source,
                "phase": runtime.trend.current_phase,
                "mode": runtime.trend.current_mode,
            },
        )
        self._persist_asset_runtime(asset, runtime, force=True)

    def process_live_tick(self, asset: str, session_id: int, ts: float, price: float) -> None:
        with self._runtime_lock:
            runtime = self.begin_asset_session(asset, session_id)
            closed_candles = runtime.engine.ingest_tick(ts, price)

            for closed_candle in closed_candles:
                self._handle_closed_candle(asset, runtime, closed_candle, source="tick")

            self.maybe_execute_live_sr_reversal(asset, runtime, ts, price)
            self.maybe_print_status(asset)
            self._persist_asset_runtime(asset, runtime)

    def handle_tick_triplets(self, items: list[Any], session_id: int) -> None:
        for asset_raw, ts_raw, price_raw in items:
            asset = str(asset_raw)
            ts = to_float(ts_raw)
            price = to_float(price_raw)

            if ts is None or price is None:
                continue

            self.process_live_tick(asset=asset, session_id=session_id, ts=ts, price=price)

    def handle_object(self, obj: Any, session_id: int) -> None:
        if isinstance(obj, list):
            if obj and all(looks_numeric_triplet(item) for item in obj):
                self.handle_tick_triplets(obj, session_id)
                return

            for item in obj:
                self.handle_object(item, session_id)
            return

        if not isinstance(obj, dict):
            return

        asset_raw = obj.get("asset")
        asset = str(asset_raw) if isinstance(asset_raw, str) else None

        if asset and isinstance(obj.get("history"), list):
            self.bootstrap_asset_payload(
                asset=asset,
                session_id=session_id,
                source="history",
                items=obj["history"],
            )
            return

        if asset and isinstance(obj.get("data"), list):
            self.bootstrap_asset_payload(
                asset=asset,
                session_id=session_id,
                source="data",
                items=obj["data"],
            )
            return

        for value in obj.values():
            if isinstance(value, (list, dict)):
                self.handle_object(value, session_id)

    def handle_market_payload(self, payload: str, session_id: int) -> None:
        event_name, event_data, objects = self.decoder.extract_objects(payload)

        if event_name in self.decoder.CONTROL_EVENTS:
            print(c(f"[EVENT] session#{session_id} {event_name}", Ansi.MAGENTA))
            if event_data is not None:
                print(safe_json_preview(event_data))
            self.log_event(
                "control_event",
                {
                    "session_id": session_id,
                    "event_name": event_name,
                    "preview": safe_json_preview(event_data) if event_data is not None else "",
                },
            )

        for obj in objects:
            self.handle_object(obj, session_id)

    def on_open(self, ws: websocket.WebSocketApp) -> None:
        mode = detect_po_mode(self.current_target_url)
        print(c(f"[CONNECTED] mode={mode} | {self.current_devtools_ws_url}", Ansi.BRIGHT_GREEN))
        ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
        ws.send(json.dumps({"id": 2, "method": "Page.enable"}))

    def on_message(self, ws: websocket.WebSocketApp, message: str) -> None:
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            return

        method = data.get("method")
        params = data.get("params", {})

        if method == "Network.webSocketCreated":
            request_id = params.get("requestId")
            url = str(params.get("url", "") or "")

            if request_id:
                self.socket_urls[request_id] = url

            if self.is_target_socket(url):
                print(c(f"[WS CREATED] {url}", Ansi.CYAN))

            if request_id and self.is_market_socket(url):
                self.next_market_session_id += 1
                session_id = self.next_market_session_id
                self.market_request_sessions[request_id] = session_id
                print(c(f"[MARKET SESSION] #{session_id} started | {url}", Ansi.BRIGHT_BLUE))
            return

        if method == "Network.webSocketClosed":
            request_id = params.get("requestId")

            if request_id and request_id in self.socket_urls:
                url = self.socket_urls.pop(request_id, "")
                if self.is_target_socket(url):
                    print(c(f"[WS CLOSED] {url}", Ansi.YELLOW))

            if request_id and request_id in self.market_request_sessions:
                session_id = self.market_request_sessions.pop(request_id)
                print(c(f"[MARKET SESSION] #{session_id} closed", Ansi.YELLOW))
            return

        if method not in ("Network.webSocketFrameReceived", "Network.webSocketFrameSent"):
            return

        request_id = params.get("requestId")
        if not request_id:
            return

        url = self.socket_urls.get(request_id, "")
        if not url or request_id not in self.market_request_sessions:
            return

        payload = params.get("response", {}).get("payloadData", "")
        if not isinstance(payload, str):
            return

        session_id = self.market_request_sessions[request_id]

        if method == "Network.webSocketFrameSent":
            event_name, _ = self.decoder.decode_socketio_event(payload)
            if event_name in self.decoder.CONTROL_EVENTS:
                print(c(f"[SEND EVENT] session#{session_id} {event_name}", Ansi.MAGENTA))
            return

        self.handle_market_payload(payload, session_id)

    def on_error(self, ws: websocket.WebSocketApp, error: Any) -> None:
        print(c(f"[ERROR] {error}", Ansi.BRIGHT_RED))
        self.log_event("socket_error", {"message": str(error)})

    def on_close(self, ws: websocket.WebSocketApp, close_status_code: Any, close_msg: Any) -> None:
        print(c(f"[CLOSED] {close_status_code} {close_msg}", Ansi.YELLOW))
        self.log_event(
            "socket_closed",
            {
                "status_code": close_status_code,
                "message": str(close_msg),
            },
        )

    def close(self) -> None:
        self._heartbeat_stop.set()
        if self._heartbeat_thread.is_alive():
            self._heartbeat_thread.join(timeout=1.0)
        try:
            self.trade_executor.close()
        except Exception:
            pass

    def connect_once(self, devtools_ws_url: str, target_url: str) -> None:
        self.current_devtools_ws_url = devtools_ws_url
        self.current_target_url = target_url
        self.reset_runtime_state()

        app = websocket.WebSocketApp(
            devtools_ws_url,
            on_open=self.on_open,
            on_message=self.on_message,
            on_error=self.on_error,
            on_close=self.on_close,
        )
        app.run_forever(
            ping_interval=PING_INTERVAL_SECONDS,
            ping_timeout=PING_TIMEOUT_SECONDS,
            suppress_origin=True,
        )

    def run(self) -> None:
        enable_windows_ansi()
        size = candle_seconds()

        print(c("═" * 84, Ansi.BRIGHT_CYAN))
        print(c("  PO TREND FOUNDATION", Ansi.BRIGHT_CYAN))
        print(c("  websocket + persistent candle engine + signal hook", Ansi.BRIGHT_CYAN))
        print(c(f"  Candle size   : {size}s", Ansi.BRIGHT_CYAN))
        print(c(f"  Close grace   : {candle_close_grace_seconds():.2f}s", Ansi.BRIGHT_CYAN))
        print(c(f"  Max candles   : {max_candles()}", Ansi.BRIGHT_CYAN))
        print(c(f"  Persisted     : {persisted_candle_limit()}", Ansi.BRIGHT_CYAN))
        print(c(f"  Status every  : {status_print_interval_seconds():.1f}s max", Ansi.BRIGHT_CYAN))
        print(c(f"  Execution     : {'ON' if self._execution_enabled() else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  Dry run       : {'ON' if self._bool_param('executor_dry_run', True) else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  Trades/signal : {trades_per_signal()}", Ansi.BRIGHT_CYAN))
        print(c(f"  Side flip     : {'ON' if reverse_trade_side_enabled() else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  S/R signals   : {'ON' if get_bool_param('sr_signals_enabled', True) else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  Leg filter    : min={trend_min_leg_points():.1f}pt max={trend_max_leg_points():.1f}pt (0=off)", Ansi.BRIGHT_CYAN))
        print(c(f"  Config        : {PARAM_MANAGER.config_path()}", Ansi.BRIGHT_CYAN))
        print(c(f"  Runtime state : {runtime_state_dir()}", Ansi.BRIGHT_CYAN))
        print(c("  Asset mode    : dynamic per asset seen in stream", Ansi.BRIGHT_CYAN))
        print(c("═" * 84, Ansi.BRIGHT_CYAN))

        while True:
            try:
                target = self.discovery.wait_for_target()
                devtools_ws_url = str(target["webSocketDebuggerUrl"])
                target_url = str(target.get("url", ""))
                self.connect_once(devtools_ws_url, target_url)
            except KeyboardInterrupt:
                self.close()
                print(c("Stopped by user.", Ansi.YELLOW))
                return
            except Exception as exc:
                print(c(f"[FATAL LOOP ERROR] {exc}", Ansi.BRIGHT_RED))

            print(c(f"Reconnecting in {RECONNECT_DELAY_SECONDS:.1f} seconds...", Ansi.YELLOW))
            time.sleep(RECONNECT_DELAY_SECONDS)


# =============================================================================
# ENTRY POINT
# =============================================================================

if __name__ == "__main__":
    instance_guard = SingleInstanceGuard(os.path.join(runtime_state_dir(), "app.lock"))
    if not instance_guard.acquire():
        print(c("[STARTUP BLOCKED] Another MoneyGlitch app.py instance is already running.", Ansi.BRIGHT_RED))
        raise SystemExit(1)

    try:
        DevToolsSocketSniffer().run()
    finally:
        instance_guard.close()
