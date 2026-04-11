import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any


CONFIG_FILENAME = "bot_config.json"


@dataclass(frozen=True)
class StrategyParams:
    config_version: int = 1

    candle_seconds: int = 15
    candle_close_grace_seconds: float = 0.20
    max_candles: int = 1200
    persisted_candle_limit: int = 1500
    status_print_interval_seconds: float = 0.35
    state_flush_interval_seconds: float = 1.0

    trend_swing_left_bars: int = 3
    trend_swing_right_bars: int = 3
    trend_retest_buffer_points: int = 4
    trend_extension_buffer_points: int = 8
    trend_displacement_buffer_points: int = 6
    trend_followthrough_buffer_points: int = 6
    trend_range_reaction_limit: int = 3
    trend_resumption_buffer_points: int = 5
    trend_pullback_activation_ratio: float = 0.25
    trend_deep_pullback_ratio: float = 0.66
    trend_displacement_body_ratio: float = 0.60
    trend_min_leg_points: float = 0.0
    trend_max_leg_points: float = 0.0
    reverse_trade_side: bool = False
    replace_shelf_on_continuation_break: bool = True
    entry_same_setup_cooldown_candles: int = 2
    trades_per_signal: int = 1

    sr_signals_enabled: bool = True
    sr_zone_lookback_candles: int = 20
    sr_swing_left_bars: int = 2
    sr_swing_right_bars: int = 2
    sr_zone_half_width_points: int = 5
    sr_zone_merge_distance_points: int = 8
    sr_zone_min_touches: int = 1
    sr_level_reaction_confirm_points: int = 4
    sr_level_break_confirm_points: int = 4
    sr_allow_inverse_logic: bool = True
    sr_allow_regular_continuation: bool = True
    sr_allow_break_continuation: bool = True
    sr_router_skip_middle_trades: bool = True
    sr_router_log_decisions: bool = True

    execution_enabled: bool = True
    executor_mode: str = "demo"
    executor_dry_run: bool = False
    executor_skip_asset_if_cached: bool = True
    executor_ignore_asset_switching: bool = False
    executor_skip_expiry_if_cached: bool = True
    signal_expiry: str = "3S"

    executor_post_action_delay_seconds: float = 0.05
    executor_ui_stabilize_delay_seconds: float = 0.04
    executor_retry_backoff_seconds: float = 0.15
    executor_max_signal_age_seconds: float = 2.0
    executor_max_execution_attempts: int = 2
    executor_queue_max_pending_trades: int = 32
    executor_log_worker_results: bool = False

    trade_amount_mode: str = "keep_current"
    fixed_trade_amount: float = 1.00
    balance_percent_per_trade: float = 1.0
    amount_decimals: int = 2

    persist_runtime_state: bool = True
    event_log_enabled: bool = True
    runtime_state_dir: str = "runtime_data"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ParamManager:
    _LEGACY_FIELD_ALIASES: dict[str, str] = {
        "sr_router_enabled": "sr_signals_enabled",
    }

    _CONFIG_SECTIONS: dict[str, list[str]] = {
        "meta": [
            "config_version",
        ],
        "market_data": [
            "candle_seconds",
            "candle_close_grace_seconds",
            "max_candles",
            "persisted_candle_limit",
            "status_print_interval_seconds",
            "state_flush_interval_seconds",
        ],
        "signal_logic": [
            "signal_expiry",
            "trades_per_signal",
            "entry_same_setup_cooldown_candles",
            "trend_swing_left_bars",
            "trend_swing_right_bars",
            "trend_retest_buffer_points",
            "trend_extension_buffer_points",
            "trend_displacement_buffer_points",
            "trend_followthrough_buffer_points",
            "trend_range_reaction_limit",
            "trend_resumption_buffer_points",
            "trend_pullback_activation_ratio",
            "trend_deep_pullback_ratio",
            "trend_displacement_body_ratio",
            "trend_min_leg_points",
            "trend_max_leg_points",
            "reverse_trade_side",
            "replace_shelf_on_continuation_break",
        ],
        "support_resistance": [
            "sr_signals_enabled",
            "sr_zone_lookback_candles",
            "sr_swing_left_bars",
            "sr_swing_right_bars",
            "sr_zone_half_width_points",
            "sr_zone_merge_distance_points",
            "sr_zone_min_touches",
            "sr_level_reaction_confirm_points",
            "sr_level_break_confirm_points",
            "sr_allow_inverse_logic",
            "sr_allow_regular_continuation",
            "sr_allow_break_continuation",
            "sr_router_skip_middle_trades",
            "sr_router_log_decisions",
        ],
        "execution": [
            "execution_enabled",
            "executor_mode",
            "executor_dry_run",
            "executor_skip_asset_if_cached",
            "executor_ignore_asset_switching",
            "executor_skip_expiry_if_cached",
            "executor_post_action_delay_seconds",
            "executor_ui_stabilize_delay_seconds",
            "executor_retry_backoff_seconds",
            "executor_max_signal_age_seconds",
            "executor_max_execution_attempts",
            "executor_queue_max_pending_trades",
            "executor_log_worker_results",
        ],
        "risk": [
            "trade_amount_mode",
            "fixed_trade_amount",
            "balance_percent_per_trade",
            "amount_decimals",
        ],
        "runtime": [
            "persist_runtime_state",
            "event_log_enabled",
            "runtime_state_dir",
        ],
    }

    def __init__(self) -> None:
        self._config_path = Path(__file__).with_name(CONFIG_FILENAME)
        self._current_params = StrategyParams()
        self._last_mtime: float | None = None
        self._field_types = {field.name: field.type for field in fields(StrategyParams)}
        self._load(force=True)

    def config_path(self) -> str:
        return str(self._config_path.resolve())

    def _default_payload(self) -> dict[str, Any]:
        return StrategyParams().to_dict()

    def _default_grouped_payload(self) -> dict[str, Any]:
        defaults = self._default_payload()
        grouped: dict[str, Any] = {}
        used_names: set[str] = set()

        for section, names in self._CONFIG_SECTIONS.items():
            section_payload: dict[str, Any] = {}
            for name in names:
                if name not in defaults:
                    continue
                section_payload[name] = defaults[name]
                used_names.add(name)
            grouped[section] = section_payload

        extra = {name: value for name, value in defaults.items() if name not in used_names}
        if extra:
            grouped["advanced"] = extra

        return grouped

    def _ensure_config_file(self) -> None:
        if self._config_path.exists():
            return
        self._config_path.write_text(
            json.dumps(self._default_grouped_payload(), indent=2) + "\n",
            encoding="utf-8",
        )

    def _collect_known_fields(self, node: Any, collected: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return

        for key, value in node.items():
            if key in self._field_types and not isinstance(value, dict):
                collected[key] = value
            if isinstance(value, dict):
                self._collect_known_fields(value, collected)

    def _find_nested_value(self, node: Any, target_key: str) -> Any:
        if not isinstance(node, dict):
            return None

        for key, value in node.items():
            if key == target_key and not isinstance(value, dict):
                return value
            if isinstance(value, dict):
                nested = self._find_nested_value(value, target_key)
                if nested is not None:
                    return nested
        return None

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

    def _load(self, force: bool = False) -> None:
        self._ensure_config_file()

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

            payload = self._default_payload()
            parsed_values: dict[str, Any] = {}
            self._collect_known_fields(parsed, parsed_values)

            for legacy_name, current_name in self._LEGACY_FIELD_ALIASES.items():
                if current_name in parsed_values:
                    continue
                legacy_value = self._find_nested_value(parsed, legacy_name)
                if legacy_value is not None:
                    parsed_values[current_name] = legacy_value

            for name in payload:
                if name not in parsed_values:
                    continue
                payload[name] = self._coerce_value(name, parsed_values[name])

            self._current_params = StrategyParams(**payload)
            self._last_mtime = stat.st_mtime
        except Exception as exc:
            self._last_mtime = stat.st_mtime
            print(f"[CONFIG] Failed to load {self._config_path.name}: {exc}")

    def get(self) -> StrategyParams:
        self._load()
        return self._current_params


PARAM_MANAGER = ParamManager()
