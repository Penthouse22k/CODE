# app.py
import base64
import ctypes
import json
import math
import msvcrt
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

import websocket

from config import CONFIG_STORE, get_config_bool, get_config_value
from sr_engine import SREngine
from trade_executor import TradeExecutor, expiry_to_seconds
from trend_engine import TrendEngine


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
STATUS_PRINT_INTERVAL_SECONDS = 0.35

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

CONFIG_EXECUTOR_REBUILD_FIELDS = frozenset({
    "executor_mode",
    "executor_queue_max_pending_trades",
    "executor_queue_max_pending_trades_minimum",
    "executor_devtools_host",
    "executor_devtools_port",
})
CONFIG_RECONNECT_RECOMMENDED_FIELDS = frozenset({
    "candle_seconds",
})


def configure_console_output() -> None:
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass

    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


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


def normalize_asset_symbol(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().upper()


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


def get_param(name: str) -> Any:
    return get_config_value(name)


def get_bool_param(name: str) -> bool:
    return get_config_bool(name)


def candle_seconds() -> int:
    return max(1, int(get_param("candle_seconds")))


def candle_close_grace_seconds() -> float:
    return max(0.0, float(get_param("candle_close_grace_seconds")))


def trend_swing_left_bars() -> int:
    return max(1, int(get_param("trend_swing_left_bars")))


def trend_swing_right_bars() -> int:
    return max(0, int(get_param("trend_swing_right_bars")))


def sr_swing_left_bars() -> int:
    return max(1, int(get_param("sr_swing_left_bars")))


def sr_swing_right_bars() -> int:
    return max(0, int(get_param("sr_swing_right_bars")))


def trades_per_signal() -> int:
    return max(1, int(get_param("trades_per_signal")))


def project_root() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def app_lock_path() -> str:
    return os.path.join(project_root(), "app.lock")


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
    entry_source: str = "TREND"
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
    debug_context: dict[str, Any] = field(default_factory=dict)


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
class PendingTradeAudit:
    job_id: int
    asset: str
    strategy_side: str
    executed_side: str
    expiry: str
    entry_price: float
    resolve_after_ts: float
    entry_source: str
    route_mode: str
    entry_price_source: str = "signal_close"
    signal_price: Optional[float] = None
    executed_at_ts: Optional[float] = None
    copy_index: int = 1
    copy_total: int = 1
    debug_context: dict[str, Any] = field(default_factory=dict)


@dataclass
class SignalTrackingDecision:
    allowed: bool
    signal_key: str
    signal_track_key: str
    setup_key: str
    reason: str = "allowed"
    elapsed_candles: Optional[int] = None
    cooldown_candles: Optional[int] = None


@dataclass
class AssetRuntime:
    engine: "CandleEngine"
    trend: "TrendEngine"
    sr: Optional["SREngine"]
    active_session_id: int = -1
    session_ids_seen: set[int] = field(default_factory=set)
    history_loaded: bool = False
    data_loaded: bool = False
    last_signal_key: Optional[str] = None
    last_signal_setup_key: Optional[str] = None
    last_signal_setup_ts: Optional[float] = None
    last_signal_keys_by_track: dict[str, str] = field(default_factory=dict)
    pending_trade_audits: list[PendingTradeAudit] = field(default_factory=list)


# =============================================================================
# CANDLE ENGINE
# =============================================================================

class CandleEngine:
    def __init__(self, asset: str) -> None:
        self.asset = normalize_asset_symbol(asset)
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

        self.closed_candles = len(self.closed_candle_history)

    def _advance_to_bucket(self, target_bucket_start: float) -> list[Candle]:
        candle = self.current_candle
        if candle is None or target_bucket_start <= candle.start_ts:
            return []

        closed = self._clone_candle(candle)
        self._append_closed_candle(closed)
        self.current_candle = None
        return [closed]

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
            if self.closed_candle_history and bucket_start <= self.closed_candle_history[-1].start_ts:
                return []
            self._start_new_candle(bucket_start, price, tick_count=1, synthetic=False)
            self.last_tick_ts = ts
            self.last_price = price
            return []

        closed_candles: list[Candle] = []

        if bucket_start > self.current_candle.start_ts:
            closed_candles = self._advance_to_bucket(bucket_start)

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

        return self._advance_to_bucket(due_bucket)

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
        self.closed_candle_history = ordered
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
        self._runtime_lock = threading.RLock()
        self._heartbeat_stop = threading.Event()
        self._config_generation = CONFIG_STORE.reload_generation()
        self.trade_executor = self._create_trade_executor()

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

    def _bool_param(self, name: str) -> bool:
        return get_bool_param(name)

    def _execution_enabled(self) -> bool:
        return self._bool_param("execution_enabled")

    def _sr_enabled(self) -> bool:
        return self._bool_param("sr_enabled")

    def _debug_reason_logging(self) -> bool:
        return self._bool_param("debug_reason_logging")

    def _allow_parallel_strategy_signals(self) -> bool:
        return self._bool_param("allow_parallel_strategy_signals")

    def _signal_expiry(self) -> str:
        return str(get_param("signal_expiry")).upper()

    def _empty_sr_context(self) -> dict[str, Any]:
        return {
            "state": "OFF",
            "support_distance_points": None,
            "resistance_distance_points": None,
            "support_trigger_price": None,
            "resistance_trigger_price": None,
            "nearest_support_price": None,
            "nearest_resistance_price": None,
            "support_reference_source": "NONE",
            "resistance_reference_source": "NONE",
            "in_support_zone": False,
            "in_resistance_zone": False,
            "leaving_support": False,
            "leaving_resistance": False,
            "breaking_support": False,
            "breaking_resistance": False,
        }

    def _create_trade_executor(self) -> TradeExecutor:
        return TradeExecutor(
            mode=str(get_param("executor_mode")).lower(),
            dry_run=self._bool_param("executor_dry_run"),
            result_callback=self.on_trade_executor_result,
        )

    def _maybe_apply_config_reload(self) -> None:
        CONFIG_STORE.get()
        generation = CONFIG_STORE.reload_generation()
        if generation == self._config_generation:
            return

        changed_fields = set(CONFIG_STORE.last_changed_fields())
        self._config_generation = generation
        if not changed_fields:
            return

        preview = ", ".join(sorted(changed_fields))
        print(c(f"[CONFIG APPLY] {preview}", Ansi.BRIGHT_BLUE))

        reconnect_notice = changed_fields & CONFIG_RECONNECT_RECOMMENDED_FIELDS
        with self._runtime_lock:
            if changed_fields & CONFIG_EXECUTOR_REBUILD_FIELDS:
                pending_jobs = 0
                try:
                    pending_jobs = self.trade_executor._task_queue.qsize()
                except Exception:
                    pending_jobs = 0

                if pending_jobs > 0:
                    print(c(
                        f"[CONFIG NOTICE] dropping {pending_jobs} queued trade(s) during executor reload",
                        Ansi.YELLOW,
                    ))

                try:
                    self.trade_executor.close()
                except Exception as exc:
                    print(c(f"[EXECUTOR RELOAD WARN] {exc}", Ansi.YELLOW))

                self.trade_executor = self._create_trade_executor()
                print(c(
                    f"[CONFIG APPLY] trade_executor -> mode={self.trade_executor.mode} | "
                    f"queue={self.trade_executor._task_queue.maxsize}",
                    Ansi.BRIGHT_BLUE,
                ))

        if reconnect_notice:
            notice = ", ".join(sorted(reconnect_notice))
            print(c(
                f"[CONFIG NOTICE] reconnect recommended after: {notice} | "
                f"in-memory candle history keeps the old bucket shape",
                Ansi.YELLOW,
            ))

    def reset_stream_state(self) -> None:
        with self._runtime_lock:
            self.assets.clear()
            self.socket_urls.clear()
            self.market_request_sessions.clear()
            self.next_market_session_id = 0
            self.last_status_lines.clear()
            self.last_status_ts.clear()

    def clear_asset_status(self, asset: str) -> None:
        asset = normalize_asset_symbol(asset)
        self.last_status_lines.pop(asset, None)
        self.last_status_ts.pop(asset, None)

    def _heartbeat_loop(self) -> None:
        while not self._heartbeat_stop.is_set():
            try:
                self._maybe_apply_config_reload()
                with self._runtime_lock:
                    assets = list(self.assets.items())

                for asset, runtime in assets:
                    with self._runtime_lock:
                        closed_candles = runtime.engine.flush_due_candles()
                        for candle in closed_candles:
                            self._handle_closed_candle(asset, runtime, candle, source="heartbeat")
                        self.maybe_print_status(asset)
            except Exception as exc:
                print(c(f"[HEARTBEAT ERROR] {exc}", Ansi.BRIGHT_RED))

            self._heartbeat_stop.wait(0.10)

    def get_asset_runtime(self, asset: str) -> AssetRuntime:
        asset = normalize_asset_symbol(asset)
        with self._runtime_lock:
            runtime = self.assets.get(asset)
            if runtime is None:
                runtime = AssetRuntime(
                    engine=CandleEngine(asset),
                    trend=TrendEngine(asset),
                    sr=SREngine(asset) if self._sr_enabled() else None,
                )
                self.assets[asset] = runtime
            elif self._sr_enabled() and runtime.sr is None:
                runtime.sr = SREngine(asset)
                runtime.sr.rebuild_from_history(runtime.engine.closed_candle_history)
            elif not self._sr_enabled() and runtime.sr is not None:
                runtime.sr = None
            return runtime

    def begin_asset_session(self, asset: str, session_id: int) -> AssetRuntime:
        asset = normalize_asset_symbol(asset)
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
        asset = normalize_asset_symbol(asset)
        runtime = self.get_asset_runtime(asset)
        candle_status = runtime.engine.status_line()
        trend_status = runtime.trend.status_line(runtime.engine.last_price)
        status = f"{candle_status} | {trend_status}"
        if runtime.sr is not None:
            sr_status = runtime.sr.status_line(runtime.engine.last_price)
            status = f"{status} | {sr_status}"

        now = time.time()
        last_line = self.last_status_lines.get(asset, "")
        last_ts = self.last_status_ts.get(asset, 0.0)

        if status != last_line or (now - last_ts) >= STATUS_PRINT_INTERVAL_SECONDS:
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
        return

    def _flags_text(self, flags: dict[str, bool]) -> str:
        return (
            f"bc{int(flags.get('buy_continuation_ready', False))}"
            f"/sc{int(flags.get('sell_continuation_ready', False))}"
            f"/br{int(flags.get('buy_reversal_ready', False))}"
            f"/sr{int(flags.get('sell_reversal_ready', False))}"
        )

    def _format_optional_price(self, value: Optional[float]) -> str:
        if value is None:
            return "-"
        return format_price(value, infer_price_step(value))

    def _format_ohlc_text(
        self,
        open_price: Optional[float],
        high_price: Optional[float],
        low_price: Optional[float],
        close_price: Optional[float],
    ) -> str:
        anchor_price = first_not_none(close_price, high_price, low_price, open_price)
        if anchor_price is None:
            return "-/-/-/-"
        step = infer_price_step(anchor_price)
        parts: list[str] = []
        for value in (open_price, high_price, low_price, close_price):
            parts.append(format_price(value, step) if value is not None else "-")
        return "/".join(parts)

    def _build_signal_debug_context(
        self,
        candle: Candle,
        context: dict[str, Any],
        sr_context: dict[str, Any],
        intent: SignalIntent,
        sr_enabled: bool,
    ) -> dict[str, Any]:
        return {
            "candle": {
                "start_ts": candle.start_ts,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
            },
            "intent": {
                "entry_source": intent.entry_source,
                "route_mode": intent.route_mode,
                "route_reason": intent.route_reason,
                "trigger_price": intent.trigger_price,
                "sr_state": intent.sr_state,
                "sr_reference_source": intent.sr_reference_source,
            },
            "trend": {
                "swing_left_bars": trend_swing_left_bars(),
                "swing_right_bars": trend_swing_right_bars(),
                "raw_mode": str(context.get("raw_mode", "RANGE") or "RANGE"),
                "mode": str(context.get("mode", "RANGE") or "RANGE"),
                "phase": str(context.get("phase", "RANGE") or "RANGE"),
                "trend_side": str(context.get("trend_side", "NONE") or "NONE"),
                "last_break_direction": str(context.get("last_break_direction", "NONE") or "NONE"),
                "break_event_direction": str(context.get("break_event_direction", "NONE") or "NONE"),
                "break_event_price": to_float(context.get("break_event_price")),
                "break_event_close_price": to_float(context.get("break_event_close_price")),
                "break_event_swing_kind": str(context.get("break_event_swing_kind", "NONE") or "NONE"),
                "high_trend": str(context.get("high_trend", "NONE") or "NONE"),
                "low_trend": str(context.get("low_trend", "NONE") or "NONE"),
                "last_swing_high": to_float(context.get("last_swing_high")),
                "last_swing_low": to_float(context.get("last_swing_low")),
                "active_level_side": str(context.get("active_shelf_side", "NONE") or "NONE"),
                "active_level_price": to_float(context.get("active_shelf_price")),
            },
            "sr": {
                "enabled": sr_enabled,
                "swing_left_bars": sr_swing_left_bars() if sr_enabled else None,
                "swing_right_bars": sr_swing_right_bars() if sr_enabled else None,
                "state": str(sr_context.get("state", "OFF") or "OFF"),
                "support_trigger_price": to_float(sr_context.get("support_trigger_price")),
                "resistance_trigger_price": to_float(sr_context.get("resistance_trigger_price")),
                "nearest_support_price": to_float(sr_context.get("nearest_support_price")),
                "nearest_resistance_price": to_float(sr_context.get("nearest_resistance_price")),
                "support_reference_source": str(sr_context.get("support_reference_source", "NONE") or "NONE"),
                "resistance_reference_source": str(sr_context.get("resistance_reference_source", "NONE") or "NONE"),
                "in_support_zone": bool(sr_context.get("in_support_zone")),
                "in_resistance_zone": bool(sr_context.get("in_resistance_zone")),
                "breaking_support": bool(sr_context.get("breaking_support")),
                "breaking_resistance": bool(sr_context.get("breaking_resistance")),
            },
        }

    def _signal_rule_text(
        self,
        signal: Signal,
        intent: dict[str, Any],
        trend: dict[str, Any],
        sr: dict[str, Any],
    ) -> str:
        trigger_price = to_float(intent.get("trigger_price"))
        trigger_text = self._format_optional_price(trigger_price)

        if signal.entry_source == "TREND":
            relation = "above" if signal.side == "BUY" else "below"
            swing_kind = str(trend.get("break_event_swing_kind", "swing") or "swing").lower()
            return (
                f"{signal.reason} fired because the closed candle broke {relation} "
                f"the prior {swing_kind} at {trigger_text} using trend L/R "
                f"{trend.get('swing_left_bars', '-')} / {trend.get('swing_right_bars', '-')}."
            )

        if signal.route_mode == "SUPPORT":
            return (
                f"{signal.reason} fired because S/R marked support at {trigger_text} "
                f"and the candle still closed at or above that trigger with S/R L/R "
                f"{sr.get('swing_left_bars', '-')} / {sr.get('swing_right_bars', '-')}."
            )

        if signal.route_mode == "RESISTANCE":
            return (
                f"{signal.reason} fired because S/R marked resistance at {trigger_text} "
                f"and the candle still closed at or below that trigger with S/R L/R "
                f"{sr.get('swing_left_bars', '-')} / {sr.get('swing_right_bars', '-')}."
            )

        return (
            f"{signal.reason} fired from the closed-candle snapshot captured at entry."
        )

    def _signal_reason_lines(self, signal: Signal) -> list[str]:
        if not self._debug_reason_logging():
            return []

        debug = signal.debug_context if isinstance(signal.debug_context, dict) else {}
        candle = debug.get("candle", {}) if isinstance(debug.get("candle"), dict) else {}
        trend = debug.get("trend", {}) if isinstance(debug.get("trend"), dict) else {}
        sr = debug.get("sr", {}) if isinstance(debug.get("sr"), dict) else {}
        intent = debug.get("intent", {}) if isinstance(debug.get("intent"), dict) else {}

        candle_bucket = int(to_float(candle.get("start_ts")) or signal.candle_start_ts)
        candle_ohlc = self._format_ohlc_text(
            to_float(candle.get("open")),
            to_float(candle.get("high")),
            to_float(candle.get("low")),
            to_float(candle.get("close")),
        )

        trend_bits = [
            f"L/R={trend.get('swing_left_bars', '-')}/{trend.get('swing_right_bars', '-')}",
            f"raw={trend.get('raw_mode', 'RANGE')}",
            f"phase={trend.get('phase', signal.phase)}",
            f"bias={trend.get('trend_side', 'NONE')}",
            f"last_break={trend.get('last_break_direction', 'NONE')}",
            (
                "evt="
                f"{trend.get('break_event_direction', 'NONE')}@"
                f"{self._format_optional_price(to_float(trend.get('break_event_price')))}"
            ),
            (
                "swings="
                f"H{self._format_optional_price(to_float(trend.get('last_swing_high')))}"
                f"/L{self._format_optional_price(to_float(trend.get('last_swing_low')))}"
            ),
            (
                "active="
                f"{trend.get('active_level_side', 'NONE')}@"
                f"{self._format_optional_price(to_float(trend.get('active_level_price')))}"
            ),
        ]

        lines = [
            f"[WHY] close_bucket={candle_bucket} | ohlc={candle_ohlc}",
            f"[WHY] trend {' | '.join(trend_bits)}",
        ]

        if bool(sr.get("enabled")):
            sr_bits = [
                f"L/R={sr.get('swing_left_bars', '-')}/{sr.get('swing_right_bars', '-')}",
                f"state={sr.get('state', 'OFF')}",
                f"in_support={int(bool(sr.get('in_support_zone')))}",
                f"in_resistance={int(bool(sr.get('in_resistance_zone')))}",
                (
                    "support="
                    f"{self._format_optional_price(to_float(sr.get('support_trigger_price')))}"
                    f"({sr.get('support_reference_source', 'NONE')})"
                ),
                (
                    "resistance="
                    f"{self._format_optional_price(to_float(sr.get('resistance_trigger_price')))}"
                    f"({sr.get('resistance_reference_source', 'NONE')})"
                ),
            ]
            lines.append(f"[WHY] sr {' | '.join(sr_bits)}")
        else:
            lines.append("[WHY] sr OFF")

        lines.append(f"[WHY] {self._signal_rule_text(signal, intent, trend, sr)}")
        return lines

    def _result_reason_text(
        self,
        audit: PendingTradeAudit,
        outcome: str,
        exit_price: float,
        step: float,
        move_points: float,
    ) -> str:
        debug = audit.debug_context if isinstance(audit.debug_context, dict) else {}
        trend = debug.get("trend", {}) if isinstance(debug.get("trend"), dict) else {}
        sr = debug.get("sr", {}) if isinstance(debug.get("sr"), dict) else {}
        intent = debug.get("intent", {}) if isinstance(debug.get("intent"), dict) else {}

        trigger_price = to_float(intent.get("trigger_price"))
        if trigger_price is None or step <= 0.0:
            return (
                f"{outcome.lower()} on the candle-close proxy because expiry finished "
                f"{move_points:+.1f}pt from entry."
            )

        raw_trigger_delta_points = (exit_price - trigger_price) / step
        if audit.executed_side == "BUY":
            trigger_side_text = (
                f"{abs(raw_trigger_delta_points):.1f}pt "
                f"{'above' if raw_trigger_delta_points >= 0 else 'below'} trigger "
                f"{format_price(trigger_price, step)}"
            )
        else:
            trigger_side_text = (
                f"{abs(raw_trigger_delta_points):.1f}pt "
                f"{'below' if raw_trigger_delta_points <= 0 else 'above'} trigger "
                f"{format_price(trigger_price, step)}"
            )

        if audit.entry_source == "TREND":
            trend_lr = (
                f"L{trend.get('swing_left_bars', '-')}/R{trend.get('swing_right_bars', '-')}"
            )
            if outcome == "WIN":
                return (
                    f"trend breakout win on the candle-close proxy because expiry finished "
                    f"{move_points:+.1f}pt from entry and {trigger_side_text}; the {trend_lr} "
                    f"break held into proxy expiry."
                )
            if outcome == "LOSS":
                return (
                    f"trend breakout loss on the candle-close proxy because expiry finished "
                    f"{move_points:+.1f}pt from entry and {trigger_side_text}; the {trend_lr} "
                    f"break failed back through the same swing level."
                )
            return (
                f"trend breakout draw on the candle-close proxy because expiry finished "
                f"flat from entry while ending {trigger_side_text}."
            )

        sr_lr = f"L{sr.get('swing_left_bars', '-')}/R{sr.get('swing_right_bars', '-')}"
        if audit.route_mode == "SUPPORT":
            if outcome == "WIN":
                return (
                    f"support fade win on the candle-close proxy because expiry stayed "
                    f"{trigger_side_text}; the {sr_lr} support level held."
                )
            if outcome == "LOSS":
                return (
                    f"support fade loss on the candle-close proxy because expiry ended "
                    f"{trigger_side_text}; the {sr_lr} support level failed."
                )
            return (
                f"support fade draw on the candle-close proxy because expiry finished "
                f"flat from entry while ending {trigger_side_text}."
            )

        if audit.route_mode == "RESISTANCE":
            if outcome == "WIN":
                return (
                    f"resistance fade win on the candle-close proxy because expiry stayed "
                    f"{trigger_side_text}; the {sr_lr} resistance level held."
                )
            if outcome == "LOSS":
                return (
                    f"resistance fade loss on the candle-close proxy because expiry ended "
                    f"{trigger_side_text}; the {sr_lr} resistance level failed."
                )
            return (
                f"resistance fade draw on the candle-close proxy because expiry finished "
                f"flat from entry while ending {trigger_side_text}."
            )

        return (
            f"{outcome.lower()} on the candle-close proxy because expiry finished "
            f"{move_points:+.1f}pt from entry and ended {trigger_side_text}."
        )

    def _result_reason_lines(
        self,
        audit: PendingTradeAudit,
        candle: Candle,
        exit_price: float,
        step: float,
        move_points: float,
        outcome: str,
    ) -> list[str]:
        if not self._debug_reason_logging():
            return []

        debug = audit.debug_context if isinstance(audit.debug_context, dict) else {}
        entry_candle = debug.get("candle", {}) if isinstance(debug.get("candle"), dict) else {}
        trend = debug.get("trend", {}) if isinstance(debug.get("trend"), dict) else {}
        sr = debug.get("sr", {}) if isinstance(debug.get("sr"), dict) else {}

        entry_bucket = int(to_float(entry_candle.get("start_ts")) or 0)
        entry_ohlc = self._format_ohlc_text(
            to_float(entry_candle.get("open")),
            to_float(entry_candle.get("high")),
            to_float(entry_candle.get("low")),
            to_float(entry_candle.get("close")),
        )

        trend_bits = [
            f"L/R={trend.get('swing_left_bars', '-')}/{trend.get('swing_right_bars', '-')}",
            f"raw={trend.get('raw_mode', 'RANGE')}",
            f"phase={trend.get('phase', 'RANGE')}",
            f"bias={trend.get('trend_side', 'NONE')}",
            f"last_break={trend.get('last_break_direction', 'NONE')}",
            (
                "swings="
                f"H{self._format_optional_price(to_float(trend.get('last_swing_high')))}"
                f"/L{self._format_optional_price(to_float(trend.get('last_swing_low')))}"
            ),
        ]

        lines = [
            (
                f"[WHY] entry_bucket={entry_bucket} | entry_ohlc={entry_ohlc} | "
                f"resolve_bucket={int(candle.start_ts)} | proxy_close={format_price(exit_price, step)}"
            ),
            f"[WHY] trend {' | '.join(trend_bits)}",
        ]

        if bool(sr.get("enabled")):
            sr_bits = [
                f"L/R={sr.get('swing_left_bars', '-')}/{sr.get('swing_right_bars', '-')}",
                f"state={sr.get('state', 'OFF')}",
                (
                    "support="
                    f"{self._format_optional_price(to_float(sr.get('support_trigger_price')))}"
                    f"({sr.get('support_reference_source', 'NONE')})"
                ),
                (
                    "resistance="
                    f"{self._format_optional_price(to_float(sr.get('resistance_trigger_price')))}"
                    f"({sr.get('resistance_reference_source', 'NONE')})"
                ),
            ]
            lines.append(f"[WHY] sr {' | '.join(sr_bits)}")
        else:
            lines.append("[WHY] sr OFF")

        lines.append(
            f"[WHY] {self._result_reason_text(audit, outcome, exit_price, step, move_points)}"
        )
        return lines

    def _leg_window_text(self) -> str:
        return "off"

    def _collect_signal_intents(
        self,
        asset: str,
        candle: Candle,
        runtime: AssetRuntime,
        flags: dict[str, bool],
        context: dict[str, Any],
        sr_context: dict[str, Any],
    ) -> list[SignalIntent]:
        intents: list[SignalIntent] = []
        mode = str(context.get("mode", "RANGE") or "RANGE")
        allow_parallel = self._allow_parallel_strategy_signals()

        if runtime.sr is not None:
            sr_intent = self._sr_signal_intent(
                candle,
                sr_context,
                mode=mode,
                allow_trend_mode=allow_parallel,
            )
            if sr_intent is not None:
                if not allow_parallel:
                    return [sr_intent]
                intents.append(sr_intent)

        if mode == "TREND":
            trend_intent = self._trend_signal_intent(asset, candle, runtime, flags, context)
            if trend_intent is not None:
                intents.append(trend_intent)

        return intents

    def _evaluate_signal_tracking(
        self,
        runtime: AssetRuntime,
        signal: Signal,
    ) -> SignalTrackingDecision:
        signal_key = self._signal_key(signal)
        signal_track_key = self._signal_track_key(signal)
        setup_key = self._signal_setup_key(signal)

        if runtime.last_signal_keys_by_track.get(signal_track_key) == signal_key:
            return SignalTrackingDecision(
                allowed=False,
                signal_key=signal_key,
                signal_track_key=signal_track_key,
                setup_key=setup_key,
                reason="duplicate_signal_key",
            )

        return SignalTrackingDecision(
            allowed=True,
            signal_key=signal_key,
            signal_track_key=signal_track_key,
            setup_key=setup_key,
        )

    def _remember_signal_tracking(
        self,
        runtime: AssetRuntime,
        signal: Signal,
        decision: SignalTrackingDecision,
    ) -> None:
        runtime.last_signal_key = decision.signal_key
        runtime.last_signal_setup_key = decision.setup_key
        runtime.last_signal_setup_ts = signal.candle_start_ts
        runtime.last_signal_keys_by_track[decision.signal_track_key] = decision.signal_key

    def _print_signal_tracking_skip(
        self,
        signal: Signal,
        decision: SignalTrackingDecision,
    ) -> None:
        suffix = ""
        if decision.elapsed_candles is not None and decision.cooldown_candles is not None:
            suffix = f" | elapsed={decision.elapsed_candles}/{decision.cooldown_candles} candles"
        print(c(
            f"[SIGNAL SKIP] {signal.asset} | src={signal.entry_source} | "
            f"setup={signal.reason} | reason={decision.reason}{suffix}",
            Ansi.YELLOW,
        ))

    def _dispatch_signal(
        self,
        asset: str,
        runtime: AssetRuntime,
        signal: Signal,
    ) -> None:
        if not self._execution_enabled():
            print(c(
                f"[TRADE SKIP] {asset} | execution disabled | "
                f"src={signal.entry_source} | setup={signal.reason}",
                Ansi.YELLOW,
            ))
            return

        self._queue_signal(signal)

    def _signal_setup_key(self, signal: Signal) -> str:
        return (
            f"{signal.asset}|{signal.side}|{signal.entry_source}|{signal.reason}|"
            f"{signal.sr_reference_source}"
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
        details = (
            f"[ENTRY] {c(signal.side, side_color)} | "
            f"{c(signal.asset, Ansi.BRIGHT_CYAN)} | "
            f"expiry={c(signal.expiry, Ansi.BRIGHT_YELLOW)} | "
            f"type={c(signal.entry_source, Ansi.BRIGHT_CYAN)} | "
            f"setup={c(signal.reason, Ansi.BRIGHT_CYAN)} | "
            f"mode={c(signal.mode, Ansi.BRIGHT_YELLOW)} | "
            f"phase={c(signal.phase, Ansi.BRIGHT_YELLOW)} | "
            f"trend_break={c(signal.last_break_direction, Ansi.BRIGHT_BLUE)}"
        )
        if signal.trigger_price is not None:
            details += (
                f" | trig={c(format_price(signal.trigger_price, infer_price_step(signal.trigger_price)), Ansi.BRIGHT_YELLOW)}"
            )
        if signal.sr_state not in {"OFF", "NONE", "UNKNOWN"}:
            sr_bits: list[str] = [f"state={signal.sr_state}"]
            if signal.sr_reference_source != "NONE":
                sr_bits.append(f"src={signal.sr_reference_source}")
            details += f" | sr={c(','.join(sr_bits), Ansi.BRIGHT_YELLOW)}"
        reason_lines = self._signal_reason_lines(signal)
        self._print_signal_block("\n".join([details, *reason_lines]))

    def print_trade_queue_result(
        self,
        signal: Signal,
        result: dict[str, Any],
        copy_index: int = 1,
        copy_total: int = 1,
    ) -> None:
        copy_text = f"copy={copy_index}/{copy_total} | " if copy_total > 1 else ""
        if result.get("ok") and result.get("queued"):
            self._print_signal_block(
                f"[QUEUE] {c('#' + str(result.get('job_id', '-')), Ansi.BRIGHT_BLUE)} | "
                f"{c(signal.side, Ansi.BRIGHT_GREEN if signal.side == 'BUY' else Ansi.BRIGHT_RED)} "
                f"{c(signal.asset, Ansi.BRIGHT_CYAN)} | "
                f"{c(copy_text, Ansi.BRIGHT_MAGENTA) if copy_text else ''}"
                f"expiry={c(signal.expiry, Ansi.BRIGHT_YELLOW)} | "
                f"type={c(signal.entry_source, Ansi.BRIGHT_CYAN)} | "
                f"setup={c(signal.reason, Ansi.BRIGHT_CYAN)}"
            )
            return

        self._print_signal_block(
            f"[QUEUE FAIL] {c(signal.asset, Ansi.BRIGHT_CYAN)} | "
            f"{c(copy_text, Ansi.BRIGHT_MAGENTA) if copy_text else ''}"
            f"reason={c(str(result.get('reason', 'unknown')), Ansi.BRIGHT_RED)} | "
            f"stage={c(str(result.get('stage', 'queue')), Ansi.BRIGHT_RED)}"
        )

    def _register_trade_audit(self, result: dict[str, Any], signal: dict[str, Any]) -> None:
        if not result.get("ok"):
            return

        asset = normalize_asset_symbol(signal.get("asset", ""))
        if not asset:
            return

        expiry = str(result.get("expiry") or signal.get("expiry", "") or "").strip().upper()
        expiry_seconds = expiry_to_seconds(expiry)
        if expiry_seconds is None:
            return

        runtime = self.get_asset_runtime(asset)
        signal_price = to_float(signal.get("price"))
        live_price = runtime.engine.last_price if runtime is not None else None
        entry_price = live_price if live_price is not None else signal_price
        entry_price_source = "live_tick_at_exec" if live_price is not None else "signal_close"
        if entry_price is None:
            return

        side_result = result.get("side_result", {}) if isinstance(result.get("side_result"), dict) else {}
        strategy_side = str(signal.get("side", result.get("side", "")) or "").strip().upper()
        executed_side = str(side_result.get("mapped_side", strategy_side) or strategy_side).strip().upper()
        if strategy_side not in {"BUY", "SELL"} or executed_side not in {"BUY", "SELL"}:
            return

        executed_at_ts = to_float(result.get("executed_at_ts")) or time.time()
        runtime.pending_trade_audits.append(
            PendingTradeAudit(
                job_id=int(to_float(result.get("job_id")) or -1),
                asset=asset,
                strategy_side=strategy_side,
                executed_side=executed_side,
                expiry=expiry,
                entry_price=float(entry_price),
                resolve_after_ts=float(executed_at_ts) + expiry_seconds,
                entry_source=str(signal.get("entry_source", "") or "").strip(),
                route_mode=str(signal.get("route_mode", "") or "").strip(),
                entry_price_source=entry_price_source,
                signal_price=signal_price,
                executed_at_ts=executed_at_ts,
                copy_index=int(to_float(signal.get("trade_copy_index")) or 1),
                copy_total=int(to_float(signal.get("trade_copy_total")) or 1),
                debug_context=dict(signal.get("debug_context", {}))
                if isinstance(signal.get("debug_context"), dict)
                else {},
            )
        )

    def _resolve_trade_audits(self, asset: str, runtime: AssetRuntime, candle: Candle) -> None:
        if not runtime.pending_trade_audits:
            return

        candle_close_ts = candle.start_ts + candle_seconds()
        remaining: list[PendingTradeAudit] = []

        for audit in runtime.pending_trade_audits:
            if candle_close_ts + 1e-9 < audit.resolve_after_ts:
                remaining.append(audit)
                continue

            step = infer_price_step(audit.entry_price or candle.close)
            exit_price = candle.close
            raw_move = exit_price - audit.entry_price
            signed_move = raw_move if audit.executed_side == "BUY" else -raw_move
            move_points = signed_move / step if step > 0 else signed_move

            if abs(move_points) < 1e-9:
                outcome = "DRAW"
                outcome_color = Ansi.BRIGHT_YELLOW
            elif move_points > 0:
                outcome = "WIN"
                outcome_color = Ansi.BRIGHT_GREEN
            else:
                outcome = "LOSS"
                outcome_color = Ansi.BRIGHT_RED

            detail_bits = [
                f"strategy={audit.strategy_side}",
                f"exec={audit.executed_side}",
                f"entry={format_price(audit.entry_price, step)}",
                f"exit={format_price(exit_price, step)}",
                f"move={move_points:+.1f}pt",
                "basis=candle_close_proxy",
                f"entry_basis={audit.entry_price_source}",
            ]
            if audit.signal_price is not None and abs(audit.signal_price - audit.entry_price) >= step:
                detail_bits.append(f"signal_close={format_price(audit.signal_price, step)}")
            if audit.copy_total > 1:
                detail_bits.append(f"copy={audit.copy_index}/{audit.copy_total}")
            if audit.entry_source:
                detail_bits.append(f"src={audit.entry_source}")
            if audit.route_mode:
                detail_bits.append(f"route={audit.route_mode}")

            result_details = (
                f"[RESULT] {c(outcome, outcome_color)} | "
                f"{c('#' + str(audit.job_id), Ansi.BRIGHT_BLUE)} | "
                f"{c(asset, Ansi.BRIGHT_CYAN)} | "
                f"{c(audit.expiry, Ansi.BRIGHT_YELLOW)} | "
                f"{c(', '.join(detail_bits), Ansi.WHITE)}"
            )
            reason_lines = self._result_reason_lines(
                audit=audit,
                candle=candle,
                exit_price=exit_price,
                step=step,
                move_points=move_points,
                outcome=outcome,
            )
            self._print_signal_block("\n".join([result_details, *reason_lines]))

        runtime.pending_trade_audits = remaining

    def on_trade_executor_result(self, result: dict[str, Any], signal: dict[str, Any]) -> None:
        status_text = "EXEC OK" if result.get("ok") else "EXEC FAIL"
        status_color = Ansi.BRIGHT_GREEN if result.get("ok") else Ansi.BRIGHT_RED
        asset_result = result.get("asset_result", {}) if isinstance(result.get("asset_result"), dict) else {}
        expiry_result = result.get("expiry_result", {}) if isinstance(result.get("expiry_result"), dict) else {}
        amount_result = result.get("amount_result", {}) if isinstance(result.get("amount_result"), dict) else {}
        side_result = result.get("side_result", {}) if isinstance(result.get("side_result"), dict) else {}
        action_bits: list[str] = []
        target_expiry = str(result.get("expiry", signal.get("expiry", "-")) or "-")
        if asset_result:
            action_bits.append(f"asset={'switch' if asset_result.get('changed') else 'keep'}")
        if expiry_result:
            requested_expiry = str(expiry_result.get("requested_expiry", "") or "").strip()
            resolved_expiry = str(expiry_result.get("resolved_expiry", "") or "").strip()
            if requested_expiry and resolved_expiry and requested_expiry != resolved_expiry:
                action_bits.append(f"expiry_req={requested_expiry}")
                target_expiry = resolved_expiry
            action_bits.append(f"expiry={'set' if expiry_result.get('changed') else 'keep'}:{target_expiry}")
            current_expiry = str(expiry_result.get("current", "") or "").strip()
            if current_expiry:
                action_bits.append(f"expiry_ui={current_expiry}")
        if amount_result:
            action_bits.append(f"amount={'set' if amount_result.get('changed') else 'keep'}")
        if side_result:
            requested_side = str(side_result.get("requested_side", result.get("side", signal.get("side", "-"))) or "-")
            mapped_side = str(side_result.get("mapped_side", requested_side) or requested_side)
            action_bits.append(f"click={requested_side}->{mapped_side}")
            selector = str(side_result.get("selector", "") or "").strip()
            if selector:
                action_bits.append(f"selector={selector}")
            matched_text = str(side_result.get("matched_text", "") or "").strip()
            if matched_text:
                action_bits.append(f"ui={matched_text}")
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
        if not result.get("ok"):
            stage = str(result.get("stage", "") or "").strip()
            reason = str(result.get("reason", "") or "").strip()
            if stage:
                action_bits.append(f"stage={stage}")
            if reason:
                action_bits.append(f"reason={reason}")
            message = str(result.get("message", "") or "").strip()
            if message:
                action_bits.append(f"detail={message}")

        self._print_signal_block(
            f"[{status_text}] {c('#' + str(result.get('job_id', '-')), Ansi.BRIGHT_BLUE)} | "
            f"{c(str(result.get('side', signal.get('side', '-'))), Ansi.BRIGHT_GREEN if str(result.get('side', signal.get('side', '-'))) == 'BUY' else Ansi.BRIGHT_RED)} "
            f"{c(str(result.get('asset', signal.get('asset', '-'))), Ansi.BRIGHT_CYAN)} | "
            f"age={c(str(result.get('queue_age_seconds', '-')) + 's', status_color)} | "
            f"{c(', '.join(action_bits) if action_bits else str(result.get('reason', 'done')), Ansi.WHITE)}"
        )
        self._register_trade_audit(result, signal)

    def rebuild_runtime_from_history(self, runtime: AssetRuntime) -> None:
        runtime.trend.rebuild_from_history(runtime.engine.closed_candle_history)
        if runtime.sr is not None:
            runtime.sr.rebuild_from_history(runtime.engine.closed_candle_history)

    def _sr_signal_intent(
        self,
        candle: Candle,
        sr_context: dict[str, Any],
        mode: str,
        allow_trend_mode: bool = False,
    ) -> Optional[SignalIntent]:
        if mode != "RANGE" and not allow_trend_mode:
            return None

        state = str(sr_context.get("state", "UNKNOWN") or "UNKNOWN")
        support_source = str(sr_context.get("support_reference_source", "NONE") or "NONE")
        resistance_source = str(sr_context.get("resistance_reference_source", "NONE") or "NONE")
        support_trigger_price = to_float(sr_context.get("support_trigger_price"))
        resistance_trigger_price = to_float(sr_context.get("resistance_trigger_price"))
        in_support_zone = bool(sr_context.get("in_support_zone"))
        in_resistance_zone = bool(sr_context.get("in_resistance_zone"))

        if (
            support_trigger_price is not None
            and resistance_trigger_price is not None
            and support_trigger_price >= resistance_trigger_price
        ):
            return None

        if state == "AT_SUPPORT":
            if not in_support_zone or support_trigger_price is None:
                return None
            if candle.close < support_trigger_price:
                return None
            return SignalIntent(
                side="BUY",
                base_side="BUY",
                reason="support_buy",
                entry_source="SUPPORT_RESISTANCE",
                route_mode="SUPPORT",
                route_reason="support_touch",
                sr_state=state,
                sr_reference_source=support_source,
                trigger_price=support_trigger_price,
            )

        if state == "AT_RESISTANCE":
            if not in_resistance_zone or resistance_trigger_price is None:
                return None
            if candle.close > resistance_trigger_price:
                return None
            return SignalIntent(
                side="SELL",
                base_side="SELL",
                reason="resistance_sell",
                entry_source="SUPPORT_RESISTANCE",
                route_mode="RESISTANCE",
                route_reason="resistance_touch",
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
    ) -> Optional[SignalIntent]:
        _ = asset, candle, runtime, flags

        break_event_direction = str(
            trend_context.get("break_event_direction", "NONE") or "NONE"
        ).upper()
        if break_event_direction == "UP":
            trend_side = "BUY"
        elif break_event_direction == "DOWN":
            trend_side = "SELL"
        else:
            return None

        return SignalIntent(
            side=trend_side,
            base_side=trend_side,
            reason="trend_buy" if trend_side == "BUY" else "trend_sell",
            entry_source="TREND",
            route_mode="TREND",
            route_reason="swing_break",
            sr_state="OFF",
            sr_reference_source="NONE",
            trigger_price=to_float(trend_context.get("break_event_price")),
        )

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

    def _build_signal_from_intent(
        self,
        asset: str,
        candle: Candle,
        context: dict[str, Any],
        sr_context: dict[str, Any],
        sr_enabled: bool,
        flags: dict[str, bool],
        intent: SignalIntent,
    ) -> Optional[Signal]:
        leg_points = self._leg_points_from_context(context, candle.close)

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
            armed=False,
            flags=flags,
            debug_context=self._build_signal_debug_context(
                candle=candle,
                context=context,
                sr_context=sr_context,
                intent=intent,
                sr_enabled=sr_enabled,
            ),
        )

    def _build_signals_from_runtime(
        self,
        asset: str,
        runtime: AssetRuntime,
        candle: Candle,
    ) -> list[Signal]:
        flags = runtime.trend.entry_flags()
        context = runtime.trend.execution_context()
        sr_context = runtime.sr.execution_context() if runtime.sr is not None else self._empty_sr_context()
        intents = self._collect_signal_intents(asset, candle, runtime, flags, context, sr_context)

        signals: list[Signal] = []
        for intent in intents:
            signal = self._build_signal_from_intent(
                asset=asset,
                candle=candle,
                context=context,
                sr_context=sr_context,
                sr_enabled=runtime.sr is not None,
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

    def _queue_signal(self, signal: Signal) -> None:
        try:
            copy_total = trades_per_signal()
            for copy_index in range(1, copy_total + 1):
                signal_payload = {
                    "asset": signal.asset,
                    "side": signal.side,
                    "base_side": signal.base_side,
                    "expiry": signal.expiry,
                    "price": signal.price,
                    "candle_start_ts": signal.candle_start_ts,
                    "reason": signal.reason,
                    "entry_source": signal.entry_source,
                    "armed": False,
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
                    "debug_context": dict(signal.debug_context),
                    "trade_copy_index": copy_index,
                    "trade_copy_total": copy_total,
                }
                result = self.trade_executor.place_trade(signal_payload)
                self.print_trade_queue_result(signal, result, copy_index=copy_index, copy_total=copy_total)
        except Exception as exc:
            print(c(f"[TRADE ERROR] {exc}", Ansi.BRIGHT_RED))

    def maybe_execute_closed_candle_signal(
        self,
        asset: str,
        runtime: AssetRuntime,
        candle: Candle,
    ) -> None:
        signals = self._build_signals_from_runtime(asset, runtime, candle)
        for signal in signals:
            decision = self._evaluate_signal_tracking(runtime, signal)
            if not decision.allowed:
                self._print_signal_tracking_skip(signal, decision)
                continue

            self._remember_signal_tracking(runtime, signal, decision)
            self.print_signal(signal)
            self._dispatch_signal(asset, runtime, signal)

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
        asset = normalize_asset_symbol(asset)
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
                    print(c(
                        f"[HISTORY] {asset} session#{session_id} -> loaded "
                        f"{candles_loaded} candles / {ticks_loaded} ticks "
                        f"({policy})",
                        Ansi.BLUE,
                    ))
                return

            if source == "data":
                if runtime.data_loaded:
                    return

                ticks_loaded = self.try_seed_history_ticks(runtime.engine, items)
                candles_loaded = 0
                policy = "ticks-only" if ticks_loaded else "no-compatible-data"

                if not ticks_loaded and items_look_like_candles(items):
                    candles_loaded = self.try_seed_history_candles(
                        runtime.engine,
                        items,
                        strict_spacing=True,
                    )
                    policy = (
                        "strict-candle-bootstrap"
                        if candles_loaded
                        else "skip-incompatible-candle-bootstrap"
                    )

                if candles_loaded or ticks_loaded:
                    runtime.data_loaded = True
                    self.rebuild_runtime_from_history(runtime)
                    print(c(
                        f"[DATA] {asset} session#{session_id} -> loaded "
                        f"{candles_loaded} candles / {ticks_loaded} ticks "
                        f"({policy})",
                        Ansi.BLUE,
                    ))
                elif items_look_like_candles(items):
                    runtime.data_loaded = True
                    print(c(
                        f"[DATA] {asset} session#{session_id} -> skipped candle bootstrap "
                        f"({policy}) for {candle_seconds()}s cadence",
                        Ansi.YELLOW,
                    ))
                return

    def _handle_closed_candle(
        self,
        asset: str,
        runtime: AssetRuntime,
        candle: Candle,
        source: str,
    ) -> None:
        runtime.trend.process_closed_candle(runtime.engine.closed_candle_history, candle)
        if runtime.sr is not None:
            runtime.sr.process_closed_candle(runtime.engine.closed_candle_history, candle)
        self.print_closed_candle(asset, candle)
        self.print_trend_snapshot(asset, runtime)
        self.maybe_execute_closed_candle_signal(asset, runtime, candle)
        self._resolve_trade_audits(asset, runtime, candle)

    def process_live_tick(self, asset: str, session_id: int, ts: float, price: float) -> None:
        asset = normalize_asset_symbol(asset)
        with self._runtime_lock:
            runtime = self.begin_asset_session(asset, session_id)
            closed_candles = runtime.engine.ingest_tick(ts, price)

            for closed_candle in closed_candles:
                self._handle_closed_candle(asset, runtime, closed_candle, source="tick")

            self.maybe_print_status(asset)

    def handle_tick_triplets(self, items: list[Any], session_id: int) -> None:
        for asset_raw, ts_raw, price_raw in items:
            asset = normalize_asset_symbol(asset_raw)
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
        asset = normalize_asset_symbol(asset_raw) if isinstance(asset_raw, str) else None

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

    def on_close(self, ws: websocket.WebSocketApp, close_status_code: Any, close_msg: Any) -> None:
        print(c(f"[CLOSED] {close_status_code} {close_msg}", Ansi.YELLOW))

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
        self.reset_stream_state()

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
        print(c("  websocket + candle engine + signal hook", Ansi.BRIGHT_CYAN))
        print(c(f"  Candle size   : {size}s", Ansi.BRIGHT_CYAN))
        print(c(f"  Close grace   : {candle_close_grace_seconds():.2f}s", Ansi.BRIGHT_CYAN))
        print(c(f"  Expiry        : {self._signal_expiry()}", Ansi.BRIGHT_CYAN))
        print(c(f"  Trades/signal : {trades_per_signal()}", Ansi.BRIGHT_CYAN))
        print(c(f"  Parallel sigs : {'ON' if self._allow_parallel_strategy_signals() else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  Debug reasons : {'ON' if self._debug_reason_logging() else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  Trend swings  : L{trend_swing_left_bars()} / R{trend_swing_right_bars()}", Ansi.BRIGHT_CYAN))
        if self._sr_enabled():
            print(c(
                f"  S/R swings    : L{sr_swing_left_bars()} / "
                f"R{sr_swing_right_bars()}",
                Ansi.BRIGHT_CYAN,
            ))
        else:
            print(c("  S/R           : OFF", Ansi.BRIGHT_CYAN))
        print(c(f"  Execution     : {'ON' if self._execution_enabled() else 'OFF'}", Ansi.BRIGHT_CYAN))
        print(c(f"  Dry run       : {'ON' if self._bool_param('executor_dry_run') else 'OFF'}", Ansi.BRIGHT_CYAN))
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
    configure_console_output()
    instance_guard = SingleInstanceGuard(app_lock_path())
    if not instance_guard.acquire():
        print(c("[STARTUP BLOCKED] Another MoneyGlitch app.py instance is already running.", Ansi.BRIGHT_RED))
        raise SystemExit(1)

    try:
        DevToolsSocketSniffer().run()
    finally:
        instance_guard.close()
