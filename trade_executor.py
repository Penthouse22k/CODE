# trade_executor.py
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Callable, Optional

import websocket

from config import get_config_bool, get_config_value


# =============================================================================
# TRANSPORT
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


def normalize_asset(value: str) -> str:
    return re.sub(r"\s+", "", (value or "")).upper()


def normalize_ui_text(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def executor_devtools_host() -> str:
    host = str(get_config_value("executor_devtools_host") or "").strip()
    return host or "127.0.0.1"


def executor_devtools_port() -> int:
    return max(1, int(get_config_value("executor_devtools_port")))


def executor_devtools_json_url() -> str:
    return f"http://{executor_devtools_host()}:{executor_devtools_port()}/json"


def executor_http_timeout_seconds() -> float:
    return max(0.0, float(get_config_value("executor_http_timeout_seconds")))


def executor_ws_timeout_seconds() -> float:
    return max(0.0, float(get_config_value("executor_ws_timeout_seconds")))


def executor_queue_get_timeout_seconds() -> float:
    return max(0.0, float(get_config_value("executor_queue_get_timeout_seconds")))


def executor_invert_click_side_enabled() -> bool:
    return get_config_bool("executor_invert_click_side")


def normalize_expiry_label(value: str) -> str:
    raw = (value or "").strip().upper().replace(" ", "")
    mapping = {
        "3S": "3S",
        "3SEC": "3S",
        "3SECS": "3S",
        "3SECOND": "3S",
        "3SECONDS": "3S",
        "00:03": "3S",
        "0:03": "3S",
        "00:00:03": "3S",
        "S3": "3S",
        "4S": "4S",
        "4SEC": "4S",
        "4SECS": "4S",
        "4SECOND": "4S",
        "4SECONDS": "4S",
        "00:04": "4S",
        "0:04": "4S",
        "00:00:04": "4S",
        "S4": "4S",
        "5S": "5S",
        "5SEC": "5S",
        "5SECS": "5S",
        "5SECOND": "5S",
        "5SECONDS": "5S",
        "00:05": "5S",
        "0:05": "5S",
        "00:00:05": "5S",
        "S5": "5S",
        "6S": "6S",
        "6SEC": "6S",
        "6SECS": "6S",
        "6SECOND": "6S",
        "6SECONDS": "6S",
        "00:06": "6S",
        "0:06": "6S",
        "00:00:06": "6S",
        "S6": "6S",
        "7S": "7S",
        "7SEC": "7S",
        "7SECS": "7S",
        "7SECOND": "7S",
        "7SECONDS": "7S",
        "00:07": "7S",
        "0:07": "7S",
        "00:00:07": "7S",
        "S7": "7S",
        "8S": "8S",
        "8SEC": "8S",
        "8SECS": "8S",
        "8SECOND": "8S",
        "8SECONDS": "8S",
        "00:08": "8S",
        "0:08": "8S",
        "00:00:08": "8S",
        "S8": "8S",
        "15S": "15S",
        "15SEC": "15S",
        "15SECS": "15S",
        "15SECOND": "15S",
        "15SECONDS": "15S",
        "00:15": "15S",
        "0:15": "15S",
        "00:00:15": "15S",
        "S15": "15S",
        "30S": "30S",
        "30SEC": "30S",
        "30SECS": "30S",
        "30SECOND": "30S",
        "30SECONDS": "30S",
        "00:30": "30S",
        "0:30": "30S",
        "00:00:30": "30S",
        "S30": "30S",
        "1M": "1M",
        "1MIN": "1M",
        "1MINS": "1M",
        "1MINUTE": "1M",
        "1MINUTES": "1M",
        "01:00": "1M",
        "1:00": "1M",
        "00:01:00": "1M",
        "60S": "1M",
        "M1": "1M",
        "2M": "2M",
        "2MIN": "2M",
        "2MINS": "2M",
        "2MINUTE": "2M",
        "2MINUTES": "2M",
        "02:00": "2M",
        "2:00": "2M",
        "00:02:00": "2M",
        "120S": "2M",
        "M2": "2M",
        "3M": "3M",
        "3MIN": "3M",
        "3MINS": "3M",
        "3MINUTE": "3M",
        "3MINUTES": "3M",
        "03:00": "3M",
        "3:00": "3M",
        "00:03:00": "3M",
        "M3": "3M",
        "5M": "5M",
        "5MIN": "5M",
        "5MINS": "5M",
        "5MINUTE": "5M",
        "5MINUTES": "5M",
        "05:00": "5M",
        "5:00": "5M",
        "00:05:00": "5M",
        "300S": "5M",
        "M5": "5M",
        "15M": "15M",
        "15:00": "15M",
        "00:15:00": "15M",
        "M15": "15M",
        "30M": "30M",
        "30:00": "30M",
        "00:30:00": "30M",
        "M30": "30M",
        "1H": "1H",
        "60:00": "1H",
        "01:00:00": "1H",
        "H1": "1H",
        "4H": "4H",
        "04:00:00": "4H",
        "H4": "4H",
    }
    return mapping.get(raw, raw)


def format_trade_amount(value: float) -> str:
    decimals = max(0, int(get_config_value("amount_decimals")))
    rounded = round(float(value), decimals)
    return f"{rounded:.{decimals}f}"


def signal_to_dict(signal: Any) -> dict[str, Any]:
    if isinstance(signal, dict):
        return dict(signal)

    if is_dataclass(signal) and not isinstance(signal, type):
        return asdict(signal)

    payload: dict[str, Any] = {}
    for field in (
        "asset",
        "side",
        "expiry",
        "price",
        "candle_start_ts",
        "reason",
        "entry_source",
        "armed",
        "base_side",
        "mode",
        "phase",
        "route_mode",
        "route_reason",
        "sr_state",
        "sr_reference_source",
        "trigger_price",
        "shelf_price",
        "shelf_side",
        "pullback_ratio",
        "leg_direction",
        "leg_break_price",
        "leg_extreme_price",
        "leg_points",
        "support_distance_points",
        "resistance_distance_points",
        "nearest_support_price",
        "nearest_resistance_price",
        "flags",
        "debug_context",
    ):
        if hasattr(signal, field):
            payload[field] = getattr(signal, field)
    return payload


def to_float(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def build_asset_query_variants(asset: str) -> list[str]:
    raw = (asset or "").strip()
    upper = raw.upper()

    base = upper.replace("_OTC", "").replace(" OTC", "")
    has_otc = "_OTC" in upper or " OTC" in upper

    variants: list[str] = []

    def add(value: str) -> None:
        cleaned = value.strip()
        if cleaned and cleaned not in variants:
            variants.append(cleaned)

    add(raw)
    add(upper)

    if re.fullmatch(r"[A-Z]{6}", base):
        left = base[:3]
        right = base[3:]
        add(base)
        add(f"{left}/{right}")
        add(f"{left}{right}")
        if has_otc:
            add(f"{left}/{right} OTC")
            add(f"{left}{right} OTC")
            add(f"{left}/{right}_OTC")
            add(f"{left}{right}_OTC")
    else:
        add(base)
        add(base.replace("/", ""))
        add(base.replace("/", " "))

    if has_otc:
        add(base + " OTC")
        add(base + "_OTC")

    return variants


def trade_amount_mode() -> str:
    return str(get_config_value("trade_amount_mode") or "keep_current").strip().lower()


def fixed_trade_amount() -> float:
    return max(0.0, float(get_config_value("fixed_trade_amount")))


def balance_percent_per_trade() -> float:
    return max(0.0, float(get_config_value("balance_percent_per_trade")))


def expiry_to_seconds(expiry: str) -> Optional[float]:
    mapping = {
        "3S": 3.0,
        "4S": 4.0,
        "5S": 5.0,
        "6S": 6.0,
        "7S": 7.0,
        "8S": 8.0,
        "15S": 15.0,
        "30S": 30.0,
        "1M": 60.0,
        "2M": 120.0,
        "3M": 180.0,
        "5M": 300.0,
        "15M": 900.0,
        "30M": 1800.0,
        "1H": 3600.0,
        "4H": 14400.0,
    }
    return mapping.get(normalize_expiry_label(expiry))


# =============================================================================
# TASK MODEL
# =============================================================================

@dataclass
class TradeTask:
    job_id: int
    signal: dict[str, Any]
    enqueued_at: float


# =============================================================================
# DEVTOOLS PAGE CLIENT
# =============================================================================

class DevToolsPageClient:
    def __init__(self, mode: Optional[str] = None) -> None:
        self.mode = (mode or str(get_config_value("executor_mode"))).lower()
        self.ws: Optional[websocket.WebSocket] = None
        self.ws_url: Optional[str] = None
        self.target_url: str = ""
        self.target_title: str = ""
        self._msg_id = 0

    def _next_id(self) -> int:
        self._msg_id += 1
        return self._msg_id

    def _fetch_targets(self) -> list[dict[str, Any]]:
        request = urllib.request.Request(
            executor_devtools_json_url(),
            headers={"User-Agent": "Mozilla/5.0"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=executor_http_timeout_seconds()) as response:
            payload = response.read().decode("utf-8", errors="replace")
            parsed = json.loads(payload)
            return parsed if isinstance(parsed, list) else []

    def _choose_target(self, targets: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        preferred: list[dict[str, Any]] = []
        fallback: list[dict[str, Any]] = []

        for target in targets:
            if target.get("type") != "page":
                continue

            ws_url = str(target.get("webSocketDebuggerUrl", "") or "")
            url = str(target.get("url", "") or "")
            if not ws_url or "pocketoption.com" not in url.lower():
                continue

            page_mode = detect_po_mode(url)
            if self.mode == "demo" and page_mode == "DEMO":
                preferred.append(target)
            elif self.mode == "live" and page_mode == "LIVE":
                preferred.append(target)
            elif page_mode in ("DEMO", "LIVE", "CABINET"):
                fallback.append(target)

        if preferred:
            return preferred[0]
        if fallback:
            return fallback[0]
        return None

    def connect(self, force_reconnect: bool = False) -> None:
        if force_reconnect:
            self.close()

        if self.ws is not None:
            try:
                self.ws.ping()
                return
            except Exception:
                self.close()

        try:
            targets = self._fetch_targets()
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Could not reach DevTools at {executor_devtools_json_url()}: {exc}") from exc

        target = self._choose_target(targets)
        if not target:
            raise RuntimeError("Pocket Option page not found in Chrome DevTools targets.")

        self.ws_url = str(target["webSocketDebuggerUrl"])
        self.target_url = str(target.get("url", "") or "")
        self.target_title = str(target.get("title", "") or "")
        self.ws = websocket.create_connection(self.ws_url, timeout=executor_ws_timeout_seconds())

        self.send_command("Runtime.enable")
        self.send_command("Page.enable")

    def close(self) -> None:
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
        self.ws = None
        self.ws_url = None
        self.target_url = ""
        self.target_title = ""

    def send_command(self, method: str, params: Optional[dict[str, Any]] = None) -> Any:
        if self.ws is None:
            self.connect()

        assert self.ws is not None

        message_id = self._next_id()
        payload = {"id": message_id, "method": method, "params": params or {}}
        self.ws.send(json.dumps(payload))

        while True:
            raw = self.ws.recv()
            data = json.loads(raw)

            if data.get("id") != message_id:
                continue

            if "error" in data:
                raise RuntimeError(f"DevTools command failed: {data['error']}")

            return data.get("result", {})

    def evaluate(self, expression: str, await_promise: bool = True) -> Any:
        result = self.send_command(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
            },
        )
        return result.get("result", {}).get("value")

    def page_info(self) -> dict[str, Any]:
        self.connect()
        return {
            "ok": True,
            "mode": detect_po_mode(self.target_url),
            "title": self.target_title,
            "url": self.target_url,
            "ws_url": self.ws_url,
        }


# =============================================================================
# TRADE EXECUTOR
# =============================================================================

class TradeExecutor:
    def __init__(
        self,
        mode: Optional[str] = None,
        dry_run: bool = False,
        result_callback: Optional[Callable[[dict[str, Any], dict[str, Any]], None]] = None,
    ) -> None:
        self.mode = (mode or str(get_config_value("executor_mode"))).lower()
        self.dry_run = dry_run
        self.page = DevToolsPageClient(mode=self.mode)
        self._active_asset: Optional[str] = None
        self._active_expiry: Optional[str] = None
        self._result_callback = result_callback

        self._page_lock = threading.RLock()
        queue_max = max(
            self._int_param("executor_queue_max_pending_trades_minimum"),
            self._int_param("executor_queue_max_pending_trades"),
        )
        self._task_queue: queue.Queue[Optional[TradeTask]] = queue.Queue(maxsize=queue_max)
        self._stop_event = threading.Event()
        self._job_counter = 0
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="POTradeExecutorWorker",
            daemon=True,
        )
        self._worker.start()

    def _next_job_id(self) -> int:
        self._job_counter += 1
        return self._job_counter

    def _emit_worker_result(self, result: dict[str, Any], signal: dict[str, Any]) -> None:
        if self._result_callback is None:
            return
        try:
            self._result_callback(dict(result), dict(signal))
        except Exception as exc:
            print(f"[EXECUTOR CALLBACK ERROR] {exc}")

    def connect(self) -> dict[str, Any]:
        with self._page_lock:
            self.page.connect()
            return self.page.page_info()

    def close(self) -> None:
        self._stop_event.set()
        try:
            self._task_queue.put_nowait(None)
        except Exception:
            pass

        if self._worker.is_alive():
            self._worker.join(timeout=max(0.0, self._float_param("executor_worker_join_timeout_seconds")))

        with self._page_lock:
            self._active_asset = None
            self._active_expiry = None
            self.page.close()

    def evaluate(self, expression: str, await_promise: bool = True) -> Any:
        with self._page_lock:
            self.page.connect()
            return self.page.evaluate(expression, await_promise=await_promise)

    def _bool_param(self, name: str) -> bool:
        return get_config_bool(name)

    def _float_param(self, name: str) -> float:
        return float(get_config_value(name))

    def _int_param(self, name: str) -> int:
        return int(get_config_value(name))

    def _dry_run_enabled(self) -> bool:
        return self.dry_run or self._bool_param("executor_dry_run")

    def _skip_asset_if_cached(self) -> bool:
        return self._bool_param("executor_skip_asset_if_cached")

    def _ignore_asset_switching(self) -> bool:
        return self._bool_param("executor_ignore_asset_switching")

    def _skip_expiry_if_cached(self) -> bool:
        return self._bool_param("executor_skip_expiry_if_cached")

    def _post_action_delay_seconds(self) -> float:
        return max(0.0, self._float_param("executor_post_action_delay_seconds"))

    def _retry_backoff_seconds(self) -> float:
        return max(0.0, self._float_param("executor_retry_backoff_seconds"))

    def _ui_stabilize_delay_seconds(self) -> float:
        return max(0.0, self._float_param("executor_ui_stabilize_delay_seconds"))

    def _max_execution_attempts(self) -> int:
        return max(1, self._int_param("executor_max_execution_attempts"))

    def _max_signal_age_seconds(self, expiry: str) -> float:
        configured = max(
            max(0.0, self._float_param("executor_max_signal_age_minimum_seconds")),
            self._float_param("executor_max_signal_age_seconds"),
        )
        expiry_seconds = expiry_to_seconds(expiry)
        if expiry_seconds is None:
            return configured
        return min(
            configured,
            max(
                max(0.0, self._float_param("executor_max_signal_age_expiry_floor_seconds")),
                expiry_seconds * max(0.0, self._float_param("executor_max_signal_age_expiry_fraction")),
            ),
        )

    def _asset_matches(self, left: Optional[str], right: Optional[str]) -> bool:
        if not left or not right:
            return False
        return normalize_ui_text(left) == normalize_ui_text(right)

    def _expiry_matches(self, left: Optional[str], right: Optional[str]) -> bool:
        if not left or not right:
            return False
        return normalize_expiry_label(left) == normalize_expiry_label(right)

    def _cached_asset_result(self, asset: str, reason: str) -> dict[str, Any]:
        return {
            "ok": True,
            "changed": False,
            "asset": asset,
            "reason": reason,
            "active_asset": self._active_asset,
        }

    def _cached_expiry_result(self, expiry: str, reason: str) -> dict[str, Any]:
        return {
            "ok": True,
            "changed": False,
            "expiry": expiry,
            "reason": reason,
            "current": self._active_expiry,
        }

    def _open_expiry_modal_and_read_labels(self) -> dict[str, Any]:
        js = """
(async () => {
    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const opener =
        document.querySelector('.block--expiration-inputs .control__value[data-toggle-dropdown="true"]') ||
        document.querySelector('#put-call-buttons-chart-1 .block--expiration-inputs .value__val') ||
        document.querySelector('.block--expiration-inputs .control__value') ||
        document.querySelector('.block--expiration-inputs');

    const current = clean(opener?.innerText || opener?.textContent || '');
    if (!opener || !visible(opener)) {
        return { ok: false, reason: 'expiry_opener_not_found', current };
    }

    const modalSelector = '.drop-down-modal.trading-panel-modal.expiration-inputs-list-modal';
    const modalOpen = () => {
        const modal = document.querySelector(modalSelector);
        return !!modal && visible(modal);
    };

    opener.setAttribute('data-toggle-dropdown', 'true');
    opener.click();

    const waitUntil = Date.now() + 1500;
    while (!modalOpen() && Date.now() < waitUntil) {
        await sleep(50);
    }

    const modal = document.querySelector(modalSelector);
    if (!modal || !visible(modal)) {
        return { ok: false, reason: 'expiry_modal_not_open', current };
    }

    const labels = Array.from(
        modal.querySelectorAll('.dops__timeframes-item, .expiration-inputs-list__item, .rw, [role="option"]')
    )
        .filter(visible)
        .map(el => clean(el.innerText || el.textContent || ''))
        .filter(Boolean);

    opener.click();

    return { ok: true, current, labels };
})()
"""
        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_expiry_labels_result"}

    def _resolve_supported_expiry(
        self,
        requested_expiry: str,
    ) -> dict[str, Any]:
        requested = normalize_expiry_label(requested_expiry)
        labels_result = self._open_expiry_modal_and_read_labels()
        if not labels_result.get("ok"):
            return {
                "ok": False,
                "requested": requested,
                "resolved": requested,
                "reason": str(labels_result.get("reason", "expiry_labels_unavailable") or "expiry_labels_unavailable"),
                "current": labels_result.get("current"),
                "available": [],
            }

        available_labels: list[str] = []
        seen: set[str] = set()
        for raw_label in labels_result.get("labels", []):
            normalized = normalize_expiry_label(str(raw_label))
            if expiry_to_seconds(normalized) is None:
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            available_labels.append(normalized)

        requested_seconds = expiry_to_seconds(requested)
        resolved = requested
        resolution_reason = "requested_expiry_supported"

        if available_labels and requested not in seen:
            if requested_seconds is not None:
                longer = [
                    label for label in available_labels
                    if (expiry_to_seconds(label) or -1.0) >= requested_seconds
                ]
                if longer:
                    resolved = min(longer, key=lambda label: expiry_to_seconds(label) or float("inf"))
                else:
                    resolved = max(available_labels, key=lambda label: expiry_to_seconds(label) or -1.0)
            else:
                resolved = available_labels[0]
            resolution_reason = "requested_expiry_unavailable"

        return {
            "ok": True,
            "requested": requested,
            "resolved": resolved,
            "reason": resolution_reason,
            "current": labels_result.get("current"),
            "available": available_labels,
        }

    def _labels_for_expiry(self, expiry: str) -> list[str]:
        normalized = normalize_expiry_label(expiry)

        if normalized == "3S":
            return ["S3", "3S", "3SEC", "3SECS", "3SECOND", "3SECONDS", "00:00:03", "00:03", "0:03"]
        if normalized == "4S":
            return ["S4", "4S", "4SEC", "4SECS", "4SECOND", "4SECONDS", "00:00:04", "00:04", "0:04"]
        if normalized == "5S":
            return ["S5", "5S", "5SEC", "5SECS", "5SECOND", "5SECONDS", "00:00:05", "00:05", "0:05"]
        if normalized == "6S":
            return ["S6", "6S", "6SEC", "6SECS", "6SECOND", "6SECONDS", "00:00:06", "00:06", "0:06"]
        if normalized == "7S":
            return ["S7", "7S", "7SEC", "7SECS", "7SECOND", "7SECONDS", "00:00:07", "00:07", "0:07"]
        if normalized == "8S":
            return ["S8", "8S", "8SEC", "8SECS", "8SECOND", "8SECONDS", "00:00:08", "00:08", "0:08"]
        if normalized == "15S":
            return ["S15", "15S", "15SEC", "15SECS", "15SECOND", "15SECONDS", "00:00:15", "00:15", "0:15"]
        if normalized == "30S":
            return ["S30", "30S", "30SEC", "30SECS", "30SECOND", "30SECONDS", "00:00:30", "00:30", "0:30"]
        if normalized == "1M":
            return ["M1", "1M", "1MIN", "1MINS", "1MINUTE", "1MINUTES", "00:01:00", "01:00", "1:00"]
        if normalized == "2M":
            return ["M2", "2M", "2MIN", "2MINS", "2MINUTE", "2MINUTES", "00:02:00", "02:00", "2:00"]
        if normalized == "3M":
            return ["M3", "3M", "3MIN", "3MINS", "3MINUTE", "3MINUTES", "00:03:00", "03:00", "3:00"]
        if normalized == "5M":
            return ["M5", "5M", "5MIN", "5MINS", "5MINUTE", "5MINUTES", "00:05:00", "05:00", "5:00"]
        if normalized == "15M":
            return ["M15", "15M", "00:15:00", "15:00"]
        if normalized == "30M":
            return ["M30", "30M", "00:30:00", "30:00"]
        if normalized == "1H":
            return ["H1", "1H", "01:00:00"]
        if normalized == "4H":
            return ["H4", "4H", "04:00:00"]
        return [normalized]

    def read_balance(self) -> dict[str, Any]:
        js = """
(() => {
    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const textOf = (el) => (el?.innerText || el?.textContent || '').trim();
    const exactCandidates = [
        '.balance-info-block .balance-info-block__data .js-hd.js-balance-demo',
        '.balance-info-block .balance-info-block__data .js-hd.js-balance-real',
        '.js-hd.js-balance-demo',
        '.js-hd.js-balance-real'
    ];

    let balanceText = '';
    let selector = null;

    for (const candidate of exactCandidates) {
        const el = document.querySelector(candidate);
        if (!visible(el)) continue;
        const raw = textOf(el);
        if (!raw) continue;
        balanceText = raw;
        selector = candidate;
        break;
    }

    if (!balanceText) {
        const allVisible = Array.from(document.querySelectorAll('body *')).filter(visible);
        balanceText = allVisible
            .map(el => textOf(el))
            .find(txt => /balance/i.test(txt) && /\\$?\\s*[0-9,.]+/.test(txt)) || '';
    }

    if (!balanceText) {
        return { ok: false, reason: 'balance_text_not_found' };
    }

    const match = balanceText.replace(/,/g, '').match(/([0-9]+(?:\\.[0-9]+)?)/);
    if (!match) {
        return { ok: false, reason: 'balance_number_not_found', balanceText };
    }

    return { ok: true, balance: Number(match[1]), balanceText, selector };
})()
"""
        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_balance_result"}

    def stabilize_ui(self) -> dict[str, Any]:
        js = f"""
(async () => {{
    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

    const visible = (el) => {{
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    }};

    const modalSelectors = [
        '.drop-down-modal.drop-down-modal--quotes-list',
        '.drop-down-modal.trading-panel-modal.expiration-inputs-list-modal',
    ];

    const getVisibleModals = () =>
        modalSelectors
            .map(sel => document.querySelector(sel))
            .filter(el => el && visible(el));

    const clickOutside = () => {{
        const target = document.body || document.documentElement;
        if (!target) return;
        for (const type of ['mousemove', 'mousedown', 'mouseup', 'click']) {{
            target.dispatchEvent(new MouseEvent(type, {{
                bubbles: true,
                cancelable: true,
                view: window,
                clientX: 12,
                clientY: 12,
            }}));
        }}
    }};

    let attempts = 0;
    while (getVisibleModals().length && attempts < 3) {{
        attempts += 1;
        document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Escape', bubbles: true }}));
        document.dispatchEvent(new KeyboardEvent('keyup', {{ key: 'Escape', bubbles: true }}));
        clickOutside();
        await sleep({int(self._ui_stabilize_delay_seconds() * 1000)});
    }}

    return {{
        ok: true,
        reason: 'ui_stabilized',
        modals_open: getVisibleModals().length,
        attempts
    }};
}})()
"""
        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_ui_stabilize_result"}

    def read_current_asset(self) -> dict[str, Any]:
        js = """
(() => {
    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
    const norm = (s) => (s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const active = document.querySelector('.assets-favorites-item--active');
    const activeLabel = clean(active?.querySelector('.assets-favorites-item__label')?.textContent || '');
    const activeDataId = clean(active?.getAttribute('data-id') || '');
    const activeText = clean(active?.innerText || active?.textContent || '');

    const candidates = [
        { source: 'favorite_active_label', text: activeLabel },
        { source: 'favorite_active_data_id', text: activeDataId },
        { source: 'favorite_active_text', text: activeText },
        { source: 'current_symbol', text: clean(document.querySelector('.current-symbol')?.innerText || '') },
        { source: 'pair', text: clean(document.querySelector('.pair')?.innerText || '') },
        { source: 'pair_number_wrap', text: clean(document.querySelector('.pair-number-wrap')?.innerText || '') },
    ].filter(item => item.text);

    const preferred = candidates.find(item => /[A-Z]{6}|OTC/i.test(item.text)) || candidates[0] || null;
    if (!preferred) {
        return { ok: false, reason: 'current_asset_not_found' };
    }

    return {
        ok: true,
        asset: preferred.text,
        normalized: norm(preferred.text),
        source: preferred.source
    };
})()
"""
        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_current_asset_result"}

    def ensure_asset(self, asset: str) -> dict[str, Any]:
        target = normalize_asset(asset)
        target_ui = normalize_ui_text(asset)
        query_variants = build_asset_query_variants(asset)

        js_template = """
(async () => {
    const target = __TARGET__;
    const targetUi = __TARGET_UI__;
    const queryVariants = __QUERY_VARIANTS__;
    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
    const norm = (s) => (s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const textOf = (el) => clean(el?.innerText || el?.textContent || '');

    const clickEl = (el) => {
        if (!el) return false;
        const targetEl =
            el.closest('a') ||
            el.closest('button') ||
            el.closest('[role="button"]') ||
            el;
        targetEl.scrollIntoView({ block: 'center', inline: 'center' });
        targetEl.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, cancelable: true, view: window }));
        targetEl.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
        targetEl.click();
        targetEl.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
        return true;
    };

    const modal = () => document.querySelector('.drop-down-modal.drop-down-modal--quotes-list');
    const modalOpen = () => {
        const m = modal();
        const input = document.querySelector('.drop-down-modal.drop-down-modal--quotes-list input.search__field');
        return !!m && visible(m) && !!input && visible(input);
    };

    const currentActiveFavorite = () => {
        const active = document.querySelector('.assets-favorites-item--active');
        const label = active?.querySelector('.assets-favorites-item__label');
        const dataId = active?.getAttribute('data-id') || '';
        const buttonText = clean(active?.innerText || active?.textContent || '');
        return {
            label: clean(label?.textContent || buttonText),
            dataId: clean(dataId),
            normalizedLabel: norm(clean(label?.textContent || buttonText)),
            normalizedDataId: norm(clean(dataId)),
        };
    };

    const currentAssetMatches = () => {
        const current = currentActiveFavorite();
        return current.normalizedLabel === targetUi || current.normalizedDataId === targetUi;
    };

    if (currentAssetMatches()) {
        return { ok: true, changed: false, asset: target, reason: 'already_active' };
    }

    if (!modalOpen()) {
        const openerCandidates = [
            document.querySelector('.current-symbol'),
            document.querySelector('.pair'),
            document.querySelector('.pair-number-wrap'),
            document.querySelector('.assets-favorites-item--active .assets-favorites-item__label'),
            document.querySelector('.assets-favorites-item--active'),
            ...Array.from(document.querySelectorAll('.assets-favorites-item')),
            ...Array.from(document.querySelectorAll('button, a, div, span'))
        ]
            .filter(Boolean)
            .filter(visible)
            .filter(el => !el.closest('.drop-down-modal--quotes-list'))
            .map(el => {
                const rect = el.getBoundingClientRect();
                const text = textOf(el);
                const normalized = norm(text);
                let score = 0;
                if (el.matches?.('.current-symbol')) score += 200;
                if (el.matches?.('.pair')) score += 150;
                if (el.matches?.('.pair-number-wrap')) score += 100;
                if (el.matches?.('.assets-favorites-item--active')) score += 40;
                if (el.matches?.('.assets-favorites-item')) score += 20;
                if (normalized && /[A-Z]{6,}/.test(normalized)) score += 4;
                if (normalized.includes('OTC')) score += 8;
                if (rect.left < 420) score += 4;
                if (rect.top >= 20 && rect.top <= 180) score += 6;
                return { el, score };
            })
            .filter(x => x.score > 0)
            .sort((a, b) => b.score - a.score);

        const opener = openerCandidates[0]?.el || null;
        if (!opener || !clickEl(opener)) {
            return { ok: false, changed: false, asset: target, reason: 'asset_opener_not_found' };
        }

        const started = Date.now();
        while (!modalOpen() && (Date.now() - started) < 3000) {
            await sleep(50);
        }
    }

    if (!modalOpen()) {
        return { ok: false, changed: false, asset: target, reason: 'asset_modal_not_open' };
    }

    const searchInput = document.querySelector('.drop-down-modal.drop-down-modal--quotes-list input.search__field');
    if (!searchInput || !visible(searchInput)) {
        return { ok: false, changed: false, asset: target, reason: 'asset_search_input_not_found' };
    }

    const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
    const setInputValue = (input, value) => {
        input.focus();
        input.select?.();
        if (nativeSetter) {
            nativeSetter.call(input, value);
        } else {
            input.value = value;
        }
        input.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
    };

    const findBestRow = () => {
        const root = modal();
        if (!root) return null;

        const rows = Array.from(root.querySelectorAll('a.alist__link'))
            .filter(visible)
            .map(link => {
                const labelEl = link.querySelector('.alist__label');
                const rawText = clean(labelEl?.textContent || textOf(link));
                const normalized = norm(rawText);
                let score = 0;
                if (normalized === targetUi) score += 100;
                if (targetUi.includes(normalized) || normalized.includes(targetUi)) score += 40;
                if (rawText.includes('/')) score += 4;
                if (rawText.toUpperCase().includes('OTC')) score += 4;
                return { link, rawText, normalized, score };
            })
            .filter(x => x.score > 0)
            .sort((a, b) => b.score - a.score);

        return rows[0] || null;
    };

    let matched = null;

    for (const query of queryVariants) {
        setInputValue(searchInput, '');
        await sleep(80);
        setInputValue(searchInput, query);
        await sleep(250);

        matched = findBestRow();
        if (matched) {
            clickEl(matched.link);
            break;
        }
    }

    if (!matched) {
        const preview = Array.from(document.querySelectorAll('.drop-down-modal.drop-down-modal--quotes-list a.alist__link'))
            .filter(visible)
            .slice(0, 12)
            .map(el => clean(el.innerText || el.textContent || ''));

        return {
            ok: false,
            changed: false,
            asset: target,
            reason: 'asset_not_found_after_search',
            preview
        };
    }

    const waitStart = Date.now();
    while (modalOpen() && (Date.now() - waitStart) < 2000) {
        await sleep(50);
    }

    const current = currentActiveFavorite();
    if (current.normalizedLabel === targetUi || current.normalizedDataId === targetUi) {
        return {
            ok: true,
            changed: true,
            asset: target,
            reason: 'clicked_asset_match',
            selected_label: current.label,
            selected_data_id: current.dataId
        };
    }

    return {
        ok: true,
        changed: true,
        asset: target,
        reason: 'clicked_asset_match_unverified',
        selected_text: matched.rawText
    };
})()
"""
        js = (
            js_template
            .replace("__TARGET__", json.dumps(target))
            .replace("__TARGET_UI__", json.dumps(target_ui))
            .replace("__QUERY_VARIANTS__", json.dumps(query_variants))
        )

        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_asset_result"}

    def read_current_expiry(self) -> dict[str, Any]:
        js = """
(() => {
    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
    const norm = (s) => (s || '').replace(/\\s+/g, '').toUpperCase();
    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const currentValueEl =
        document.querySelector('.block--expiration-inputs .control__value[data-toggle-dropdown="true"]') ||
        document.querySelector('#put-call-buttons-chart-1 .block--expiration-inputs .value__val') ||
        document.querySelector('.block--expiration-inputs .control__value') ||
        document.querySelector('.block--expiration-inputs');

    if (!currentValueEl || !visible(currentValueEl)) {
        return { ok: false, reason: 'current_expiry_not_found' };
    }

    const text = clean(currentValueEl.innerText || currentValueEl.textContent || '');
    if (!text) {
        return { ok: false, reason: 'current_expiry_empty' };
    }

    return {
        ok: true,
        expiry: text,
        normalized: norm(text)
    };
})()
"""
        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_current_expiry_result"}

    def ensure_expiry(self, expiry: str) -> dict[str, Any]:
        labels = self._labels_for_expiry(expiry)

        js_template = """
(async () => {
    const labels = __LABELS__;
    const labelSet = new Set(labels.map(v => (v || '').replace(/\\s+/g, '').toUpperCase()));
    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
    const norm = (s) => (s || '').replace(/\\s+/g, '').toUpperCase();

    const clickEl = (el) => {
        if (!el) return false;
        const targetEl =
            el.closest('a') ||
            el.closest('button') ||
            el.closest('[role="button"]') ||
            el;
        targetEl.scrollIntoView({ block: 'center', inline: 'center' });
        targetEl.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, cancelable: true, view: window }));
        targetEl.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
        targetEl.click();
        targetEl.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
        return true;
    };

    const currentValueEl = () =>
        document.querySelector('.block--expiration-inputs .control__value[data-toggle-dropdown="true"]') ||
        document.querySelector('#put-call-buttons-chart-1 .block--expiration-inputs .value__val') ||
        document.querySelector('.block--expiration-inputs .control__value') ||
        document.querySelector('.block--expiration-inputs');

    const currentValueText = () => clean(currentValueEl()?.innerText || currentValueEl()?.textContent || '');

    if (labelSet.has(norm(currentValueText()))) {
        return { ok: true, changed: false, expiry: labels[0], reason: 'expiry_already_set', current: currentValueText() };
    }

    const modalSelector = '.drop-down-modal.trading-panel-modal.expiration-inputs-list-modal';
    const modalOpen = () => {
        const m = document.querySelector(modalSelector);
        return !!m && visible(m);
    };

    if (!modalOpen()) {
        const opener = currentValueEl();
        if (!opener || !visible(opener)) {
            return { ok: false, changed: false, expiry: labels[0], reason: 'expiry_opener_not_found' };
        }

        opener.setAttribute('data-toggle-dropdown', 'true');
        opener.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, cancelable: true, view: window }));
        opener.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
        opener.click();
        opener.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
        await sleep(100);

        const waitStart = Date.now();
        while (!modalOpen() && (Date.now() - waitStart) < 2000) {
            await sleep(50);
        }
    }

    const modal = document.querySelector(modalSelector);
    if (!modal || !visible(modal)) {
        return { ok: false, changed: false, expiry: labels[0], reason: 'expiry_modal_not_open' };
    }

    const rows = Array.from(
        modal.querySelectorAll('.dops__timeframes-item, .expiration-inputs-list__item, .rw, [role="option"], button')
    )
        .filter(visible)
        .map(el => {
            const rawText = clean(el.innerText || el.textContent || '');
            const normalized = norm(rawText);
            const pieces = rawText
                .split(/[^A-Za-z0-9:]+/)
                .map(part => norm(part))
                .filter(Boolean);
            const exactVariants = new Set([normalized, ...pieces]);
            for (let index = 0; index < pieces.length - 1; index += 1) {
                exactVariants.add(pieces[index] + pieces[index + 1]);
            }
            for (let index = 0; index < pieces.length - 2; index += 1) {
                exactVariants.add(pieces[index] + pieces[index + 1] + pieces[index + 2]);
            }
            let score = 0;
            if (labelSet.has(normalized)) {
                score = 200;
            } else {
                for (const variant of exactVariants) {
                    if (labelSet.has(variant)) {
                        score = 100;
                        break;
                    }
                }
            }
            return { el, rawText, normalized, score };
        })
        .filter(x => x.score > 0)
        .sort((a, b) => b.score - a.score);

    const match = rows[0] || null;
    if (!match || !clickEl(match.el)) {
        const preview = Array.from(
            modal.querySelectorAll('.dops__timeframes-item, .expiration-inputs-list__item, .rw, [role="option"], button')
        )
            .filter(visible)
            .map(el => clean(el.innerText || el.textContent || ''))
            .filter(Boolean);

        return {
            ok: false,
            changed: false,
            expiry: labels[0],
            reason: 'expiry_not_found',
            preview,
            message: preview.join(' / '),
            current: currentValueText()
        };
    }

    const verifyStart = Date.now();
    while ((Date.now() - verifyStart) < 2000) {
        await sleep(50);
        const current = currentValueText();
        if (labelSet.has(norm(current))) {
            return {
                ok: true,
                changed: true,
                expiry: labels[0],
                reason: 'clicked_exact_expiry',
                current
            };
        }
    }

    return {
        ok: false,
        changed: false,
        expiry: labels[0],
        reason: 'expiry_verify_failed',
        current: currentValueText(),
        selected_text: match.rawText,
        message: 'clicked=' + match.rawText + ', current=' + currentValueText()
    };
})()
"""
        js = js_template.replace("__LABELS__", json.dumps(labels))

        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_expiry_result"}

    def resolve_trade_amount(self) -> dict[str, Any]:
        mode = trade_amount_mode()

        if mode == "keep_current":
            return {"ok": True, "mode": mode, "amount": None, "reason": "keep_current"}

        if mode == "fixed":
            amount = fixed_trade_amount()
            return {"ok": True, "mode": mode, "amount": amount, "reason": "fixed_amount"}

        if mode == "balance_percent":
            result = self.read_balance()
            if not isinstance(result, dict) or not result.get("ok"):
                return {"ok": False, "mode": mode, "reason": "balance_lookup_failed", "raw": result}

            balance = float(result["balance"])
            amount = max(0.0, balance * (balance_percent_per_trade() / 100.0))
            return {
                "ok": True,
                "mode": mode,
                "amount": amount,
                "balance": balance,
                "reason": "percent_of_balance",
            }

        return {"ok": False, "mode": mode, "reason": f"unsupported_amount_mode:{mode}"}

    def ensure_amount(self) -> dict[str, Any]:
        resolved = self.resolve_trade_amount()
        if not resolved.get("ok"):
            return resolved

        if resolved.get("amount") is None:
            return {"ok": True, "changed": False, "reason": "keep_current_amount"}

        amount_text = format_trade_amount(float(resolved["amount"]))

        js_template = """
(async () => {
    const targetAmount = __TARGET_AMOUNT__;
    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;

    const setInputValue = (input, value) => {
        if (!input) return false;
        input.focus();
        input.select?.();
        if (nativeSetter) {
            nativeSetter.call(input, value);
        } else {
            input.value = value;
        }
        input.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
        input.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' }));
        input.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true, key: 'Enter' }));
        return true;
    };

    const amountInput =
        document.querySelector('.block.block--bet-amount input') ||
        document.querySelector('.block--bet-amount input') ||
        Array.from(document.querySelectorAll('input'))
            .filter(visible)
            .find(el => {
                const meta = [
                    el.placeholder || '',
                    el.getAttribute('aria-label') || '',
                    el.name || '',
                    el.id || '',
                    el.className || ''
                ].join(' ').toLowerCase();

                const insideAmountBlock = !!el.closest('.block--bet-amount');
                const looksLikeAmount =
                    insideAmountBlock ||
                    meta.includes('amount') ||
                    meta.includes('sum') ||
                    meta.includes('stake') ||
                    meta.includes('investment') ||
                    meta.includes('price');

                const notSearch =
                    !meta.includes('search') &&
                    !meta.includes('asset') &&
                    !meta.includes('pair') &&
                    !meta.includes('symbol');

                return looksLikeAmount && notSearch;
            });

    if (!amountInput || !visible(amountInput)) {
        return { ok: false, changed: false, reason: 'amount_input_not_found' };
    }

    const before = amountInput.value;
    setInputValue(amountInput, '');
    await sleep(100);
    setInputValue(amountInput, targetAmount);
    await sleep(150);

    return {
        ok: true,
        changed: true,
        reason: 'amount_set',
        before,
        after: amountInput.value,
        target: targetAmount
    };
})()
"""
        js = js_template.replace("__TARGET_AMOUNT__", json.dumps(amount_text))

        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)

        if not isinstance(result, dict):
            return {"ok": False, "reason": "bad_amount_result"}

        result["resolved"] = resolved
        return result

    def click_side(self, side: str) -> dict[str, Any]:
        side_normalized = (side or "").strip().upper()
        if side_normalized not in ("BUY", "SELL"):
            return {"ok": False, "reason": f"invalid_side:{side}"}

        requested_side = side_normalized
        if executor_invert_click_side_enabled():
            mapped_side = "SELL" if requested_side == "BUY" else "BUY"
        else:
            mapped_side = requested_side
        mapping_mode = "inverted" if mapped_side != requested_side else "normal"
        exact_selector = "a.btn.btn-call" if mapped_side == "BUY" else "a.btn.btn-put"
        wanted_tokens = {
            "BUY": ["BUY", "CALL", "UP", "HIGH"],
            "SELL": ["SELL", "PUT", "DOWN", "LOW"],
        }[mapped_side]

        js_template = """
(async () => {
    const exactSelector = __EXACT_SELECTOR__;
    const wanted = __WANTED__;
    const requestedSide = __REQUESTED_SIDE__;
    const mappedSide = __MAPPED_SIDE__;
    const mappingMode = __MAPPING_MODE__;
    const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

    const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return style &&
               style.visibility !== 'hidden' &&
               style.display !== 'none' &&
               Number(style.opacity || 1) !== 0 &&
               rect.width > 0 &&
               rect.height > 0;
    };

    const textOf = (el) => (el?.innerText || el?.textContent || '').trim().toUpperCase();

    const clickEl = (el) => {
        if (!el) return false;
        const targetEl = el.closest('a') || el.closest('button') || el;
        targetEl.scrollIntoView({ block: 'center', inline: 'center' });
        targetEl.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, cancelable: true, view: window }));
        targetEl.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
        targetEl.click();
        targetEl.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
        return true;
    };

    const exact = document.querySelector(exactSelector);
    if (exact && visible(exact)) {
        clickEl(exact);
        await sleep(250);
        return {
            ok: true,
            requested_side: requestedSide,
            mapped_side: mappedSide,
            mapping_mode: mappingMode,
            reason: 'clicked_exact_trade_button',
            selector: exactSelector,
            matched_text: textOf(exact)
        };
    }

    const candidates = Array.from(document.querySelectorAll('button, [role="button"], a, div, span'))
        .filter(visible);

    const scored = candidates.map(el => {
        const txt = textOf(el);
        let score = 0;

        for (const token of wanted) {
            if (txt.includes(token)) score += 10;
        }

        const meta = (
            (el.className || '') + ' ' +
            (el.getAttribute?.('data-action') || '') + ' ' +
            (el.getAttribute?.('aria-label') || '') + ' ' +
            (el.getAttribute?.('data-test') || '')
        ).toUpperCase();

        for (const token of wanted) {
            if (meta.includes(token)) score += 6;
        }

        const rect = el.getBoundingClientRect();
        if (rect.left > window.innerWidth * 0.55) score += 2;
        if (rect.width >= 40 && rect.height >= 20) score += 1;

        return { el, score, txt, meta };
    })
    .filter(x => x.score > 0)
    .sort((a, b) => b.score - a.score);

    const best = scored[0];
    if (!best) {
        return {
            ok: false,
            requested_side: requestedSide,
            mapped_side: mappedSide,
            mapping_mode: mappingMode,
            reason: 'trade_button_not_found'
        };
    }

    clickEl(best.el);
    await sleep(300);

    return {
        ok: true,
        requested_side: requestedSide,
        mapped_side: mappedSide,
        mapping_mode: mappingMode,
        reason: 'clicked_trade_button',
        matched_text: best.txt,
        matched_meta: best.meta
    };
})()
"""
        js = (
            js_template
            .replace("__EXACT_SELECTOR__", json.dumps(exact_selector))
            .replace("__WANTED__", json.dumps(wanted_tokens))
            .replace("__REQUESTED_SIDE__", json.dumps(requested_side))
            .replace("__MAPPED_SIDE__", json.dumps(mapped_side))
            .replace("__MAPPING_MODE__", json.dumps(mapping_mode))
        )

        with self._page_lock:
            self.page.connect()
            result = self.page.evaluate(js)
        return result if isinstance(result, dict) else {"ok": False, "reason": "bad_side_result"}

    def _normalize_trade_request(self, signal: Any) -> dict[str, Any]:
        payload = signal_to_dict(signal)

        asset = normalize_asset(str(payload.get("asset", "") or ""))
        side = str(payload.get("side", "") or "").strip().upper()
        expiry = normalize_expiry_label(str(payload.get("expiry", "") or ""))

        if not asset:
            return {"ok": False, "reason": "missing_asset"}
        if side not in ("BUY", "SELL"):
            return {"ok": False, "reason": f"invalid_side:{side or 'missing'}"}
        if not expiry:
            return {"ok": False, "reason": "missing_expiry"}

        normalized_payload = dict(payload)
        normalized_payload["asset"] = asset
        normalized_payload["side"] = side
        normalized_payload["expiry"] = expiry
        normalized_payload["reason"] = str(payload.get("reason", "") or "").strip() or "signal"

        candle_start_ts = to_float(payload.get("candle_start_ts"))
        if candle_start_ts is not None:
            normalized_payload["candle_start_ts"] = candle_start_ts

        price = to_float(payload.get("price"))
        if price is not None:
            normalized_payload["price"] = price

        return {"ok": True, "signal": normalized_payload}

    def _hard_reset_page(self) -> None:
        with self._page_lock:
            self._active_asset = None
            self._active_expiry = None
            self.page.close()
            time.sleep(max(0.0, self._float_param("executor_page_reset_delay_seconds")))
            self.page.connect(force_reconnect=True)

    def _sleep_after_change(self, changed: bool) -> None:
        if not changed:
            return
        delay = self._post_action_delay_seconds()
        if delay > 0.0:
            time.sleep(delay)

    def _execute_trade_now(self, payload: dict[str, Any]) -> dict[str, Any]:
        asset = payload["asset"]
        side = payload["side"]
        requested_expiry = str(payload["expiry"])
        expiry = requested_expiry

        with self._page_lock:
            self.page.connect()

            ui_result = self.stabilize_ui()
            if not ui_result.get("ok"):
                return {"ok": False, "stage": "ui", **ui_result}

            if self._ignore_asset_switching():
                current_asset = self.read_current_asset()
                if current_asset.get("ok") and current_asset.get("asset"):
                    self._active_asset = str(current_asset["asset"])
                asset_result = self._cached_asset_result(asset, "asset_switch_ignored")
            elif self._skip_asset_if_cached() and self._asset_matches(self._active_asset, asset):
                asset_result = self._cached_asset_result(asset, "cached_active_asset")
            else:
                current_asset = self.read_current_asset()
                if current_asset.get("ok") and current_asset.get("asset"):
                    self._active_asset = str(current_asset["asset"])

                if self._asset_matches(self._active_asset, asset):
                    asset_result = self._cached_asset_result(asset, "page_asset_already_active")
                else:
                    asset_result = self.ensure_asset(asset)
            if not asset_result.get("ok"):
                return {"ok": False, "stage": "asset", **asset_result}

            if asset_result.get("ok") and asset_result.get("reason") != "asset_switch_ignored":
                self._active_asset = asset
            if asset_result.get("changed"):
                self._sleep_after_change(True)
                self.stabilize_ui()

            current_expiry = self.read_current_expiry()
            current_expiry_value: Optional[str] = None
            if current_expiry.get("ok") and current_expiry.get("expiry"):
                current_expiry_value = str(current_expiry["expiry"])
                self._active_expiry = current_expiry_value

            expiry_resolution = {
                "ok": True,
                "requested": normalize_expiry_label(requested_expiry),
                "resolved": normalize_expiry_label(requested_expiry),
                "reason": "requested_expiry_supported",
                "current": current_expiry_value,
                "available": [],
            }
            if not self._expiry_matches(current_expiry_value, requested_expiry):
                expiry_resolution = self._resolve_supported_expiry(requested_expiry)
                if not expiry_resolution.get("ok"):
                    return {"ok": False, "stage": "expiry", **expiry_resolution}
                expiry = str(expiry_resolution.get("resolved", requested_expiry) or requested_expiry)
                if not self._expiry_matches(expiry, requested_expiry):
                    available = "/".join(expiry_resolution.get("available", []))
                    return {
                        "ok": False,
                        "stage": "expiry",
                        "requested_expiry": normalize_expiry_label(requested_expiry),
                        "resolved_expiry": normalize_expiry_label(expiry),
                        "reason": "requested_expiry_unavailable",
                        "current": current_expiry_value,
                        "available": expiry_resolution.get("available", []),
                        "message": (
                            f"requested={normalize_expiry_label(requested_expiry)}, "
                            f"resolved={normalize_expiry_label(expiry)}, "
                            f"available={available}"
                        ),
                    }

            if self._expiry_matches(current_expiry_value, expiry):
                cache_reason = (
                    "cached_active_expiry_verified"
                    if self._skip_expiry_if_cached() and self._expiry_matches(self._active_expiry, expiry)
                    else "page_expiry_already_set"
                )
                expiry_result = self._cached_expiry_result(expiry, cache_reason)
                expiry_result["current"] = current_expiry_value
            else:
                expiry_result = self.ensure_expiry(expiry)
            if not expiry_result.get("ok"):
                expiry_result["requested_expiry"] = normalize_expiry_label(requested_expiry)
                expiry_result["resolved_expiry"] = normalize_expiry_label(expiry)
                return {"ok": False, "stage": "expiry", **expiry_result}
            if expiry_result.get("ok"):
                self._active_expiry = str(expiry_result.get("current", "") or expiry)
            expiry_result["requested_expiry"] = normalize_expiry_label(requested_expiry)
            expiry_result["resolved_expiry"] = normalize_expiry_label(expiry)
            if expiry_resolution.get("reason") == "requested_expiry_unavailable":
                available = "/".join(expiry_resolution.get("available", []))
                expiry_result["message"] = (
                    f"requested={expiry_resolution.get('requested')}, "
                    f"used={expiry_resolution.get('resolved')}, "
                    f"available={available}"
                )
            if expiry_result.get("changed"):
                self._sleep_after_change(True)
                self.stabilize_ui()

            amount_result = self.ensure_amount()
            if not amount_result.get("ok"):
                return {"ok": False, "stage": "amount", **amount_result}
            self._sleep_after_change(bool(amount_result.get("changed")))

            side_result = self.click_side(side)
            if not side_result.get("ok"):
                return {"ok": False, "stage": "side", **side_result}

            return {
                "ok": True,
                "asset": asset,
                "side": side,
                "expiry": expiry,
                "amount_mode": trade_amount_mode(),
                "asset_result": asset_result,
                "expiry_result": expiry_result,
                "amount_result": amount_result,
                "side_result": side_result,
            }

    def _execute_task(self, task: TradeTask) -> dict[str, Any]:
        age_seconds = time.time() - task.enqueued_at
        payload = task.signal

        if age_seconds > self._max_signal_age_seconds(payload["expiry"]):
            return {
                "ok": False,
                "job_id": task.job_id,
                "asset": payload["asset"],
                "side": payload["side"],
                "expiry": payload["expiry"],
                "stage": "queue",
                "reason": "stale_trade_dropped",
                "queue_age_seconds": round(age_seconds, 3),
            }

        last_result: dict[str, Any] = {}

        max_attempts = self._max_execution_attempts()

        for attempt in range(1, max_attempts + 1):
            try:
                last_result = self._execute_trade_now(payload)
            except Exception as exc:
                last_result = {
                    "ok": False,
                    "job_id": task.job_id,
                    "asset": payload["asset"],
                    "side": payload["side"],
                    "expiry": payload["expiry"],
                    "stage": "exception",
                    "reason": "executor_exception",
                    "message": str(exc),
                }

            if last_result.get("ok"):
                executed_at_ts = time.time()
                last_result["job_id"] = task.job_id
                last_result["attempt"] = attempt
                last_result["executed_at_ts"] = executed_at_ts
                last_result["queue_age_seconds"] = round(executed_at_ts - task.enqueued_at, 3)
                return last_result

            if attempt < max_attempts:
                self._hard_reset_page()
                time.sleep(self._retry_backoff_seconds())

        last_result["job_id"] = task.job_id
        last_result["attempt"] = max_attempts
        last_result["queue_age_seconds"] = round(time.time() - task.enqueued_at, 3)
        return last_result

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                task = self._task_queue.get(timeout=executor_queue_get_timeout_seconds())
            except queue.Empty:
                continue

            if task is None:
                self._task_queue.task_done()
                break

            try:
                result = self._execute_task(task)
                self._emit_worker_result(result, task.signal)
            finally:
                self._task_queue.task_done()

    def place_trade(self, signal: Any) -> dict[str, Any]:
        normalized = self._normalize_trade_request(signal)
        if not normalized.get("ok"):
            return normalized

        payload = normalized["signal"]

        if self._dry_run_enabled():
            return {
                "ok": True,
                "dry_run": True,
                "queued": False,
                "asset": payload["asset"],
                "side": payload["side"],
                "expiry": payload["expiry"],
                "reason": "dry_run_only",
            }

        if self._stop_event.is_set():
            return {
                "ok": False,
                "queued": False,
                "asset": payload["asset"],
                "side": payload["side"],
                "expiry": payload["expiry"],
                "reason": "executor_stopped",
            }

        task = TradeTask(
            job_id=self._next_job_id(),
            signal=payload,
            enqueued_at=time.time(),
        )

        try:
            self._task_queue.put_nowait(task)
        except queue.Full:
            return {
                "ok": False,
                "queued": False,
                "asset": payload["asset"],
                "side": payload["side"],
                "expiry": payload["expiry"],
                "reason": "trade_queue_full",
                "queue_size": self._task_queue.qsize(),
            }

        return {
            "ok": True,
            "queued": True,
            "job_id": task.job_id,
            "asset": payload["asset"],
            "side": payload["side"],
            "expiry": payload["expiry"],
            "queue_size": self._task_queue.qsize(),
            "reason": "trade_queued",
        }
