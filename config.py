import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any


CONFIG_FILENAME = "bot_config.json"


@dataclass(frozen=True)
class BotConfig:
    candle_seconds: int = 5
    candle_close_grace_seconds: float = 0.20
    trades_per_signal: int = 5
    signal_expiry: str = "15S"
    allow_parallel_strategy_signals: bool = True
    debug_reason_logging: bool = True

    trend_swing_left_bars: int = 1
    trend_swing_right_bars: int = 0

    sr_enabled: bool = False
    sr_swing_left_bars: int = 1
    sr_swing_right_bars: int = 0

    execution_enabled: bool = True
    executor_mode: str = "demo"
    executor_dry_run: bool = False
    executor_skip_asset_if_cached: bool = True
    executor_ignore_asset_switching: bool = False
    executor_invert_click_side: bool = False
    executor_skip_expiry_if_cached: bool = True
    executor_post_action_delay_seconds: float = 0.03
    executor_ui_stabilize_delay_seconds: float = 0.05
    executor_retry_backoff_seconds: float = 0.10
    executor_max_signal_age_seconds: float = 2.0
    executor_max_signal_age_minimum_seconds: float = 0.25
    executor_max_signal_age_expiry_floor_seconds: float = 0.35
    executor_max_signal_age_expiry_fraction: float = 0.75
    executor_max_execution_attempts: int = 2
    executor_queue_max_pending_trades: int = 32
    executor_queue_max_pending_trades_minimum: int = 5
    executor_queue_get_timeout_seconds: float = 0.25
    executor_worker_join_timeout_seconds: float = 2.0
    executor_page_reset_delay_seconds: float = 0.10
    executor_devtools_host: str = "127.0.0.1"
    executor_devtools_port: int = 9222
    executor_http_timeout_seconds: float = 3.0
    executor_ws_timeout_seconds: float = 10.0

    trade_amount_mode: str = "keep_current"
    fixed_trade_amount: float = 1.00
    balance_percent_per_trade: float = 1.0
    amount_decimals: int = 2

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ConfigStore:
    def __init__(self) -> None:
        self._config_path = Path(__file__).with_name(CONFIG_FILENAME)
        self._current = BotConfig()
        self._field_types = {field.name: field.type for field in fields(BotConfig)}
        self._last_mtime: float | None = None
        self._reload_generation = 0
        self._last_changed_fields: tuple[str, ...] = ()
        self._load(force=True)

    def reload_generation(self) -> int:
        return self._reload_generation

    def last_changed_fields(self) -> tuple[str, ...]:
        return self._last_changed_fields

    def _defaults(self) -> dict[str, Any]:
        return self._current.to_dict()

    def _grouped_defaults(self) -> dict[str, Any]:
        defaults = self._defaults()
        return {
            "market": {
                "candle_seconds": defaults["candle_seconds"],
                "candle_close_grace_seconds": defaults["candle_close_grace_seconds"],
            },
            "signals": {
                "trades_per_signal": defaults["trades_per_signal"],
                "signal_expiry": defaults["signal_expiry"],
                "allow_parallel_strategy_signals": defaults["allow_parallel_strategy_signals"],
            },
            "debug": {
                "debug_reason_logging": defaults["debug_reason_logging"],
            },
            "trend": {
                "trend_swing_left_bars": defaults["trend_swing_left_bars"],
                "trend_swing_right_bars": defaults["trend_swing_right_bars"],
            },
            "support_resistance": {
                "sr_enabled": defaults["sr_enabled"],
                "sr_swing_left_bars": defaults["sr_swing_left_bars"],
                "sr_swing_right_bars": defaults["sr_swing_right_bars"],
            },
            "execution": {
                "execution_enabled": defaults["execution_enabled"],
                "executor_mode": defaults["executor_mode"],
                "executor_dry_run": defaults["executor_dry_run"],
            },
            "executor": {
                "executor_skip_asset_if_cached": defaults["executor_skip_asset_if_cached"],
                "executor_ignore_asset_switching": defaults["executor_ignore_asset_switching"],
                "executor_invert_click_side": defaults["executor_invert_click_side"],
                "executor_skip_expiry_if_cached": defaults["executor_skip_expiry_if_cached"],
                "executor_post_action_delay_seconds": defaults["executor_post_action_delay_seconds"],
                "executor_ui_stabilize_delay_seconds": defaults["executor_ui_stabilize_delay_seconds"],
                "executor_retry_backoff_seconds": defaults["executor_retry_backoff_seconds"],
                "executor_max_signal_age_seconds": defaults["executor_max_signal_age_seconds"],
                "executor_max_signal_age_minimum_seconds": defaults["executor_max_signal_age_minimum_seconds"],
                "executor_max_signal_age_expiry_floor_seconds": defaults["executor_max_signal_age_expiry_floor_seconds"],
                "executor_max_signal_age_expiry_fraction": defaults["executor_max_signal_age_expiry_fraction"],
                "executor_max_execution_attempts": defaults["executor_max_execution_attempts"],
                "executor_queue_max_pending_trades": defaults["executor_queue_max_pending_trades"],
                "executor_queue_max_pending_trades_minimum": defaults["executor_queue_max_pending_trades_minimum"],
                "executor_queue_get_timeout_seconds": defaults["executor_queue_get_timeout_seconds"],
                "executor_worker_join_timeout_seconds": defaults["executor_worker_join_timeout_seconds"],
                "executor_page_reset_delay_seconds": defaults["executor_page_reset_delay_seconds"],
                "executor_devtools_host": defaults["executor_devtools_host"],
                "executor_devtools_port": defaults["executor_devtools_port"],
                "executor_http_timeout_seconds": defaults["executor_http_timeout_seconds"],
                "executor_ws_timeout_seconds": defaults["executor_ws_timeout_seconds"],
            },
            "risk": {
                "trade_amount_mode": defaults["trade_amount_mode"],
                "fixed_trade_amount": defaults["fixed_trade_amount"],
                "balance_percent_per_trade": defaults["balance_percent_per_trade"],
                "amount_decimals": defaults["amount_decimals"],
            },
        }

    def _ensure_file(self) -> None:
        if self._config_path.exists():
            return
        self._config_path.write_text(
            json.dumps(self._grouped_defaults(), indent=2) + "\n",
            encoding="utf-8",
        )

    def _coerce_bool(self, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
        raise ValueError(f"invalid boolean value: {value!r}")

    def _coerce_value(self, name: str, value: Any) -> Any:
        field_type = self._field_types[name]
        if field_type is bool:
            return self._coerce_bool(value)
        if field_type is int:
            return int(value)
        if field_type is float:
            return float(value)
        if field_type is str:
            return str(value)
        return value

    def _collect_fields(self, node: Any, payload: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return

        for key, value in node.items():
            if key in self._field_types and not isinstance(value, dict):
                payload[key] = value
            elif isinstance(value, dict):
                self._collect_fields(value, payload)

    def _load(self, force: bool = False) -> None:
        self._ensure_file()

        try:
            stat = self._config_path.stat()
        except OSError:
            return

        if not force and self._last_mtime is not None and stat.st_mtime <= self._last_mtime:
            return

        try:
            raw = self._config_path.read_text(encoding="utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                raise ValueError("config root must be a JSON object")

            payload = BotConfig().to_dict()
            discovered: dict[str, Any] = {}
            self._collect_fields(parsed, discovered)

            for name in payload:
                if name in discovered:
                    payload[name] = self._coerce_value(name, discovered[name])

            previous = self._current
            next_config = BotConfig(**payload)
            changed_fields = tuple(
                name
                for name in self._field_types
                if getattr(previous, name) != getattr(next_config, name)
            )

            self._current = next_config
            self._last_mtime = stat.st_mtime
            if changed_fields:
                self._reload_generation += 1
                self._last_changed_fields = changed_fields
        except Exception:
            self._last_mtime = stat.st_mtime

    def get(self) -> BotConfig:
        self._load()
        return self._current

    def value(self, name: str) -> Any:
        config = self.get()
        if not hasattr(config, name):
            raise AttributeError(f"Unknown config field: {name}")
        return getattr(config, name)

    def bool_value(self, name: str) -> bool:
        return self._coerce_bool(self.value(name))


def get_config_value(name: str) -> Any:
    return CONFIG_STORE.value(name)


def get_config_bool(name: str) -> bool:
    return CONFIG_STORE.bool_value(name)


CONFIG_STORE = ConfigStore()
