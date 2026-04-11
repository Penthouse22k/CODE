from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from param_manager import PARAM_MANAGER


@dataclass
class RouterDecision:
    allowed: bool
    final_side: str
    route_mode: str
    route_reason: str
    sr_state: str


def get_router_param(name: str, default: Any) -> Any:
    params = PARAM_MANAGER.get()
    return getattr(params, name, default)


def get_bool_param(name: str, default: bool) -> bool:
    value = get_router_param(name, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def normalize_side(side: str) -> str:
    return str(side or "").strip().upper()


def invert_side(side: str) -> str:
    normalized = normalize_side(side)
    if normalized == "BUY":
        return "SELL"
    if normalized == "SELL":
        return "BUY"
    return normalized


def route_trade_signal(
    base_side: str,
    trend_context: dict[str, Any],
    sr_context: dict[str, Any],
    legacy_reverse_trade_side: bool,
) -> RouterDecision:
    side = normalize_side(base_side)
    sr_state = str(sr_context.get("state", "UNKNOWN") or "UNKNOWN")

    if not get_bool_param("sr_signals_enabled", True):
        final_side = invert_side(side) if legacy_reverse_trade_side else side
        route_mode = "LEGACY_INVERSE" if legacy_reverse_trade_side else "LEGACY_CONTINUATION"
        return RouterDecision(True, final_side, route_mode, "sr_signals_disabled", sr_state)

    allow_inverse = get_bool_param("sr_allow_inverse_logic", True)
    allow_regular = get_bool_param("sr_allow_regular_continuation", True)
    allow_break = get_bool_param("sr_allow_break_continuation", True)
    skip_middle = get_bool_param("sr_router_skip_middle_trades", True)

    in_support = bool(sr_context.get("in_support_zone"))
    in_resistance = bool(sr_context.get("in_resistance_zone"))
    leaving_support = bool(sr_context.get("leaving_support"))
    leaving_resistance = bool(sr_context.get("leaving_resistance"))
    breaking_support = bool(sr_context.get("breaking_support"))
    breaking_resistance = bool(sr_context.get("breaking_resistance"))
    held_below_support = bool(sr_context.get("held_below_broken_support"))
    held_above_resistance = bool(sr_context.get("held_above_broken_resistance"))
    support_source = str(sr_context.get("support_reference_source", "NONE") or "NONE")
    resistance_source = str(sr_context.get("resistance_reference_source", "NONE") or "NONE")
    support_is_flipped = support_source == "BROKEN_RESISTANCE_FLIP"
    resistance_is_flipped = resistance_source == "BROKEN_SUPPORT_FLIP"

    if breaking_resistance or held_above_resistance:
        if side == "BUY" and allow_break:
            return RouterDecision(True, "BUY", "BREAK_CONTINUATION", "resistance_break_up", sr_state)
        return RouterDecision(False, side, "SKIP", "break_conflicts_with_signal", sr_state)

    if breaking_support or held_below_support:
        if side == "SELL" and allow_break:
            return RouterDecision(True, "SELL", "BREAK_CONTINUATION", "support_break_down", sr_state)
        return RouterDecision(False, side, "SKIP", "break_conflicts_with_signal", sr_state)

    if in_support or leaving_support:
        if support_is_flipped:
            if side == "BUY" and allow_break:
                return RouterDecision(True, "BUY", "BREAK_RETEST_CONTINUATION", "broken_resistance_retest_hold", sr_state)
            return RouterDecision(False, side, "SKIP", "flipped_support_conflicts_with_signal", sr_state)
        if side == "SELL" and allow_inverse:
            return RouterDecision(True, "BUY", "INVERSE_LOGIC", "sell_into_support", sr_state)
        if side == "BUY" and allow_regular:
            return RouterDecision(True, "BUY", "REGULAR_CONTINUATION", "buy_from_support", sr_state)
        return RouterDecision(False, side, "SKIP", "support_state_disallows_signal", sr_state)

    if in_resistance or leaving_resistance:
        if resistance_is_flipped:
            if side == "SELL" and allow_break:
                return RouterDecision(True, "SELL", "BREAK_RETEST_CONTINUATION", "broken_support_retest_hold", sr_state)
            return RouterDecision(False, side, "SKIP", "flipped_resistance_conflicts_with_signal", sr_state)
        if side == "BUY" and allow_inverse:
            return RouterDecision(True, "SELL", "INVERSE_LOGIC", "buy_into_resistance", sr_state)
        if side == "SELL" and allow_regular:
            return RouterDecision(True, "SELL", "REGULAR_CONTINUATION", "sell_from_resistance", sr_state)
        return RouterDecision(False, side, "SKIP", "resistance_state_disallows_signal", sr_state)

    if skip_middle:
        return RouterDecision(False, side, "SKIP", "middle_state_blocked", sr_state)

    if allow_regular:
        return RouterDecision(True, side, "REGULAR_CONTINUATION", "middle_state_allowed", sr_state)

    final_side = invert_side(side) if legacy_reverse_trade_side else side
    route_mode = "LEGACY_INVERSE" if legacy_reverse_trade_side else "LEGACY_CONTINUATION"
    return RouterDecision(True, final_side, route_mode, "router_fallback", sr_state)
