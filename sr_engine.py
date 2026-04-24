from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol, Sequence

from config import get_config_value


class CandleLike(Protocol):
    start_ts: float
    open: float
    high: float
    low: float
    close: float


@dataclass
class SRZone:
    side: str
    low_price: float
    high_price: float
    mid_price: float
    trigger_price: float
    touch_count: int
    strength_score: float
    last_touch_ts: float
    source: str = "SWING"


@dataclass
class SRSnapshot:
    last_closed_candle_start_ts: float
    nearest_support: Optional[SRZone]
    nearest_resistance: Optional[SRZone]
    support_distance_points: Optional[float]
    resistance_distance_points: Optional[float]
    support_trigger_price: Optional[float]
    resistance_trigger_price: Optional[float]
    in_support_zone: bool
    in_resistance_zone: bool
    leaving_support: bool
    leaving_resistance: bool
    breaking_support: bool
    breaking_resistance: bool
    held_below_broken_support: bool
    held_above_broken_resistance: bool
    support_reference_source: str
    resistance_reference_source: str
    state: str


@dataclass
class _SwingLevel:
    side: str
    price: float
    candle_start_ts: float


def get_sr_param(name: str) -> Any:
    return get_config_value(name)


def infer_price_step(price: Optional[float]) -> float:
    if price is None:
        return 0.00001
    rendered = f"{float(price):.10f}".rstrip("0")
    if "." not in rendered:
        return 0.01
    decimals = len(rendered.split(".")[1])
    decimals = max(2, min(decimals, 6))
    return 10 ** (-decimals)


class SREngine:
    def __init__(self, asset: str) -> None:
        self.asset = asset
        self.reset_state()

    def reset_state(self) -> None:
        self.current_snapshot: Optional[SRSnapshot] = None
        self.last_processed_candle_start_ts: Optional[float] = None

    def _swing_left_bars(self) -> int:
        return max(1, int(get_sr_param("sr_swing_left_bars")))

    def _swing_right_bars(self) -> int:
        return max(0, int(get_sr_param("sr_swing_right_bars")))

    def _detect_levels(self, candles: Sequence[CandleLike]) -> tuple[list[_SwingLevel], list[_SwingLevel]]:
        left_bars = self._swing_left_bars()
        right_bars = self._swing_right_bars()

        if len(candles) < (left_bars + right_bars + 1):
            return [], []

        highs: list[_SwingLevel] = []
        lows: list[_SwingLevel] = []

        for index in range(left_bars, len(candles) - right_bars):
            current = candles[index]
            left_side = candles[index - left_bars:index]
            right_side = candles[index + 1:index + 1 + right_bars]
            around = [*left_side, *right_side]
            if not around:
                continue

            if all(current.high > other.high for other in around):
                highs.append(_SwingLevel("RESISTANCE", current.high, current.start_ts))

            if all(current.low < other.low for other in around):
                lows.append(_SwingLevel("SUPPORT", current.low, current.start_ts))

        return highs, lows

    def _zone_from_level(self, side: str, level: _SwingLevel) -> SRZone:
        return SRZone(
            side=side,
            low_price=level.price,
            high_price=level.price,
            mid_price=level.price,
            trigger_price=level.price,
            touch_count=1,
            strength_score=1.0,
            last_touch_ts=level.candle_start_ts,
            source="SWING",
        )

    def _nearest_support(self, levels: list[_SwingLevel], close_price: float) -> Optional[SRZone]:
        below = [level for level in levels if level.price <= close_price]
        if below:
            return self._zone_from_level("SUPPORT", max(below, key=lambda level: level.price))
        return None

    def _nearest_resistance(self, levels: list[_SwingLevel], close_price: float) -> Optional[SRZone]:
        above = [level for level in levels if level.price >= close_price]
        if above:
            return self._zone_from_level("RESISTANCE", min(above, key=lambda level: level.price))
        return None

    def _touched_support(self, levels: list[_SwingLevel], candle: CandleLike) -> Optional[SRZone]:
        touched = [
            level for level in levels
            if candle.low <= level.price <= candle.high
            and level.price <= candle.close
        ]
        if touched:
            return self._zone_from_level("SUPPORT", max(touched, key=lambda level: level.price))
        return None

    def _touched_resistance(self, levels: list[_SwingLevel], candle: CandleLike) -> Optional[SRZone]:
        touched = [
            level for level in levels
            if candle.low <= level.price <= candle.high
            and level.price >= candle.close
        ]
        if touched:
            return self._zone_from_level("RESISTANCE", min(touched, key=lambda level: level.price))
        return None

    def _distance_from_level(
        self,
        close_price: float,
        zone: Optional[SRZone],
        point_size: float,
    ) -> Optional[float]:
        if zone is None or point_size <= 0.0:
            return None
        return abs(close_price - zone.trigger_price) / point_size

    def _evaluate_snapshot(self, candles: Sequence[CandleLike]) -> Optional[SRSnapshot]:
        if not candles:
            return None

        last_candle = candles[-1]
        point_size = infer_price_step(last_candle.close)

        highs, lows = self._detect_levels(candles)

        nearest_support = self._nearest_support(lows, last_candle.close)
        nearest_resistance = self._nearest_resistance(highs, last_candle.close)
        touched_support = self._touched_support(lows, last_candle)
        touched_resistance = self._touched_resistance(highs, last_candle)

        support_reference = touched_support or nearest_support
        resistance_reference = touched_resistance or nearest_resistance

        if (
            support_reference is not None
            and resistance_reference is not None
            and support_reference.trigger_price >= resistance_reference.trigger_price
        ):
            # A crossed S/R book is ambiguous, not actionable. Fall back to
            # nearest non-touched structure first; if it is still crossed,
            # suppress the S/R state instead of emitting an inverted signal.
            touched_support = None
            touched_resistance = None
            support_reference = nearest_support
            resistance_reference = nearest_resistance
            if (
                support_reference is not None
                and resistance_reference is not None
                and support_reference.trigger_price >= resistance_reference.trigger_price
            ):
                support_reference = None
                resistance_reference = None

        state = "MIDDLE"
        if touched_support is not None and touched_resistance is not None:
            support_distance = abs(last_candle.close - touched_support.trigger_price)
            resistance_distance = abs(last_candle.close - touched_resistance.trigger_price)
            state = "AT_SUPPORT" if support_distance <= resistance_distance else "AT_RESISTANCE"
        elif touched_support is not None:
            state = "AT_SUPPORT"
        elif touched_resistance is not None:
            state = "AT_RESISTANCE"

        breaking_support = bool(
            touched_support is not None
            and last_candle.close < touched_support.trigger_price
        )
        breaking_resistance = bool(
            touched_resistance is not None
            and last_candle.close > touched_resistance.trigger_price
        )

        return SRSnapshot(
            last_closed_candle_start_ts=last_candle.start_ts,
            nearest_support=nearest_support,
            nearest_resistance=nearest_resistance,
            support_distance_points=self._distance_from_level(last_candle.close, support_reference, point_size),
            resistance_distance_points=self._distance_from_level(last_candle.close, resistance_reference, point_size),
            support_trigger_price=support_reference.trigger_price if support_reference is not None else None,
            resistance_trigger_price=resistance_reference.trigger_price if resistance_reference is not None else None,
            in_support_zone=touched_support is not None,
            in_resistance_zone=touched_resistance is not None,
            leaving_support=False,
            leaving_resistance=False,
            breaking_support=breaking_support,
            breaking_resistance=breaking_resistance,
            held_below_broken_support=False,
            held_above_broken_resistance=False,
            support_reference_source=support_reference.source if support_reference is not None else "NONE",
            resistance_reference_source=resistance_reference.source if resistance_reference is not None else "NONE",
            state=state,
        )

    def rebuild_from_history(self, candles: Sequence[CandleLike]) -> Optional[SRSnapshot]:
        self.reset_state()
        if not candles:
            return None

        progressive: list[CandleLike] = []
        latest: Optional[SRSnapshot] = None
        for candle in candles:
            progressive.append(candle)
            latest = self._evaluate_snapshot(progressive)
        self.current_snapshot = latest
        if latest is not None:
            self.last_processed_candle_start_ts = latest.last_closed_candle_start_ts
        return latest

    def process_closed_candle(
        self,
        candles: Sequence[CandleLike],
        candle: CandleLike,
    ) -> Optional[SRSnapshot]:
        if self.last_processed_candle_start_ts == candle.start_ts:
            return self.current_snapshot
        snapshot = self._evaluate_snapshot(candles)
        self.current_snapshot = snapshot
        if snapshot is not None:
            self.last_processed_candle_start_ts = snapshot.last_closed_candle_start_ts
        return snapshot

    def execution_context(self) -> dict[str, Any]:
        snapshot = self.current_snapshot
        return {
            "state": snapshot.state if snapshot else "UNKNOWN",
            "support_distance_points": snapshot.support_distance_points if snapshot else None,
            "resistance_distance_points": snapshot.resistance_distance_points if snapshot else None,
            "support_trigger_price": snapshot.support_trigger_price if snapshot else None,
            "resistance_trigger_price": snapshot.resistance_trigger_price if snapshot else None,
            "nearest_support_price": snapshot.nearest_support.mid_price if snapshot and snapshot.nearest_support else None,
            "nearest_resistance_price": snapshot.nearest_resistance.mid_price if snapshot and snapshot.nearest_resistance else None,
            "support_reference_source": snapshot.support_reference_source if snapshot else "NONE",
            "resistance_reference_source": snapshot.resistance_reference_source if snapshot else "NONE",
            "in_support_zone": snapshot.in_support_zone if snapshot else False,
            "in_resistance_zone": snapshot.in_resistance_zone if snapshot else False,
            "leaving_support": snapshot.leaving_support if snapshot else False,
            "leaving_resistance": snapshot.leaving_resistance if snapshot else False,
            "breaking_support": snapshot.breaking_support if snapshot else False,
            "breaking_resistance": snapshot.breaking_resistance if snapshot else False,
        }

    def status_line(self, price: Optional[float]) -> str:
        snapshot = self.current_snapshot
        if snapshot is None:
            return "sr=MIDDLE | support=- | resistance=-"

        anchor_price = price
        if anchor_price is None:
            anchor_price = (
                snapshot.nearest_support.mid_price if snapshot.nearest_support is not None
                else snapshot.nearest_resistance.mid_price if snapshot.nearest_resistance is not None
                else None
            )

        if anchor_price is None:
            return f"sr={snapshot.state} | support=- | resistance=-"

        point_size = infer_price_step(anchor_price)
        rendered_step = f"{point_size:.10f}".rstrip("0")
        decimals = 0 if "." not in rendered_step else len(rendered_step.split(".")[1])
        decimals = max(2, min(decimals, 6))
        support_text = (
            f"{snapshot.nearest_support.mid_price:.{decimals}f}"
            if snapshot.nearest_support is not None
            else "-"
        )
        resistance_text = (
            f"{snapshot.nearest_resistance.mid_price:.{decimals}f}"
            if snapshot.nearest_resistance is not None
            else "-"
        )
        return f"sr={snapshot.state} | support={support_text} | resistance={resistance_text}"
