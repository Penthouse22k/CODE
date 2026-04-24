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


@dataclass
class TrendSnapshot:
    last_closed_candle_start_ts: float
    mode: str
    phase: str
    trend_side: str
    last_break_direction: str
    break_event: Optional[BreakEvent]
    high_trend: str = "NONE"
    low_trend: str = "NONE"
    last_swing_high: Optional[float] = None
    last_swing_low: Optional[float] = None
    active_shelf_price: Optional[float] = None
    active_shelf_side: str = "NONE"
    active_shelf_source: str = "NONE"
    leg_start_ts: Optional[float] = None
    leg_direction: str = "NONE"
    leg_break_price: Optional[float] = None
    leg_extreme_price: Optional[float] = None
    pullback_ratio: float = 0.0


def get_trend_param(name: str) -> Any:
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


def _format_price(value: float, step: float) -> str:
    rendered_step = f"{step:.10f}".rstrip("0")
    decimals = 0 if "." not in rendered_step else len(rendered_step.split(".")[1])
    decimals = max(2, min(decimals, 6))
    return f"{float(value):.{decimals}f}"


class TrendEngine:
    def __init__(self, asset: str) -> None:
        self.asset = asset
        self.reset_state()

    def reset_state(self) -> None:
        self.current_snapshot: Optional[TrendSnapshot] = None
        self.last_processed_candle_start_ts: Optional[float] = None
        self.last_break_direction: str = "NONE"
        self.current_leg_direction: str = "NONE"
        self.current_leg_start_ts: Optional[float] = None
        self.current_leg_break_price: Optional[float] = None
        self.current_leg_extreme_price: Optional[float] = None
        self.current_pullback_ratio: float = 0.0
        self.last_entry_flags: dict[str, bool] = {
            "buy_continuation_ready": False,
            "sell_continuation_ready": False,
            "buy_reversal_ready": False,
            "sell_reversal_ready": False,
            "buy_breakout_watch": False,
            "sell_breakout_watch": False,
        }

    def _swing_left_bars(self) -> int:
        return max(1, int(get_trend_param("trend_swing_left_bars")))

    def _swing_right_bars(self) -> int:
        return max(0, int(get_trend_param("trend_swing_right_bars")))

    def _mode_for_direction(self, direction: str) -> str:
        return "UPTREND" if direction == "UP" else "DOWNTREND"

    def _trend_side_for_mode(self, mode: str) -> str:
        if mode == "UPTREND":
            return "BUY"
        if mode == "DOWNTREND":
            return "SELL"
        return "NONE"

    def _detect_swings(
        self,
        candles: Sequence[CandleLike],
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
            around = [*left_side, *right_side]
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
        swings: Sequence[SwingPoint],
        candle_index: int,
    ) -> Optional[SwingPoint]:
        for swing in reversed(swings):
            if swing.index < candle_index:
                return swing
        return None

    def _classify_swing_trend(
        self,
        swings: Sequence[SwingPoint],
        higher_label: str,
        lower_label: str,
    ) -> str:
        if len(swings) < 2:
            return "NONE"

        previous = swings[-2]
        current = swings[-1]
        if current.price > previous.price:
            return higher_label
        if current.price < previous.price:
            return lower_label
        return "NONE"

    def _detect_break_event(
        self,
        candles: Sequence[CandleLike],
        swing_highs: Sequence[SwingPoint],
        swing_lows: Sequence[SwingPoint],
    ) -> Optional[BreakEvent]:
        if len(candles) < 2:
            return None

        last_index = len(candles) - 1
        last_candle = candles[last_index]
        prev_candle = candles[last_index - 1]

        prior_high = self._latest_swing_before_index(swing_highs, last_index)
        if (
            prior_high is not None
            and prev_candle.close <= prior_high.price
            and last_candle.close > prior_high.price
        ):
            return BreakEvent(
                direction="UP",
                broken_swing_kind="HIGH",
                broken_price=prior_high.price,
                close_price=last_candle.close,
                candle_start_ts=last_candle.start_ts,
            )

        prior_low = self._latest_swing_before_index(swing_lows, last_index)
        if (
            prior_low is not None
            and prev_candle.close >= prior_low.price
            and last_candle.close < prior_low.price
        ):
            return BreakEvent(
                direction="DOWN",
                broken_swing_kind="LOW",
                broken_price=prior_low.price,
                close_price=last_candle.close,
                candle_start_ts=last_candle.start_ts,
            )

        return None

    def _leg_pullback_ratio(
        self,
        candle: CandleLike,
        leg_direction: str,
        leg_break_price: Optional[float],
        leg_extreme_price: Optional[float],
    ) -> float:
        if leg_break_price is None or leg_extreme_price is None:
            return 0.0

        leg_size = abs(leg_extreme_price - leg_break_price)
        if leg_size <= 0.0:
            return 0.0

        if leg_direction == "UP":
            pullback = max(0.0, leg_extreme_price - candle.close)
        elif leg_direction == "DOWN":
            pullback = max(0.0, candle.close - leg_extreme_price)
        else:
            return 0.0

        return min(1.0, max(0.0, pullback / leg_size))

    def _structure_mode(
        self,
        high_trend: str,
        low_trend: str,
    ) -> tuple[str, str]:
        if high_trend == "HH" and low_trend == "HL":
            return "UPTREND", "TREND"
        if high_trend == "LH" and low_trend == "LL":
            return "DOWNTREND", "TREND"
        return "RANGE", "RANGE"

    def _active_level(
        self,
        mode: str,
        break_event: Optional[BreakEvent],
        last_swing_high: Optional[SwingPoint],
        last_swing_low: Optional[SwingPoint],
    ) -> tuple[Optional[float], str]:
        if mode == "UPTREND":
            if last_swing_low is not None:
                return last_swing_low.price, "SUPPORT"
            if break_event is not None and break_event.direction == "UP":
                return break_event.broken_price, "SUPPORT"
        elif mode == "DOWNTREND":
            if last_swing_high is not None:
                return last_swing_high.price, "RESISTANCE"
            if break_event is not None and break_event.direction == "DOWN":
                return break_event.broken_price, "RESISTANCE"
        return None, "NONE"

    def _evaluate_snapshot(self, candles: Sequence[CandleLike]) -> Optional[TrendSnapshot]:
        if not candles:
            return None

        last_candle = candles[-1]
        swing_highs, swing_lows = self._detect_swings(candles)
        last_swing_high = swing_highs[-1] if swing_highs else None
        last_swing_low = swing_lows[-1] if swing_lows else None

        high_trend = self._classify_swing_trend(swing_highs, "HH", "LH")
        low_trend = self._classify_swing_trend(swing_lows, "HL", "LL")
        break_event = self._detect_break_event(candles, swing_highs, swing_lows)

        if break_event is not None:
            mode = self._mode_for_direction(break_event.direction)
            phase = "BREAKOUT"
            self.last_break_direction = break_event.direction
            self.current_leg_direction = break_event.direction
            self.current_leg_start_ts = break_event.candle_start_ts
            self.current_leg_break_price = break_event.broken_price
            self.current_leg_extreme_price = (
                last_candle.high if break_event.direction == "UP" else last_candle.low
            )
        else:
            mode, phase = self._structure_mode(high_trend, low_trend)
            if mode == "RANGE":
                self.current_leg_direction = "NONE"
                self.current_leg_start_ts = None
                self.current_leg_break_price = None
                self.current_leg_extreme_price = None
            else:
                trend_direction = "UP" if mode == "UPTREND" else "DOWN"
                if self.current_leg_direction != trend_direction:
                    self.current_leg_direction = trend_direction
                    self.current_leg_start_ts = last_candle.start_ts
                    self.current_leg_break_price = (
                        last_swing_low.price if trend_direction == "UP" and last_swing_low is not None
                        else last_swing_high.price if trend_direction == "DOWN" and last_swing_high is not None
                        else self.current_leg_break_price
                    )
                    self.current_leg_extreme_price = (
                        last_candle.high if trend_direction == "UP" else last_candle.low
                    )
                elif trend_direction == "UP":
                    if self.current_leg_extreme_price is None:
                        self.current_leg_extreme_price = last_candle.high
                    else:
                        self.current_leg_extreme_price = max(self.current_leg_extreme_price, last_candle.high)
                else:
                    if self.current_leg_extreme_price is None:
                        self.current_leg_extreme_price = last_candle.low
                    else:
                        self.current_leg_extreme_price = min(self.current_leg_extreme_price, last_candle.low)

        self.current_pullback_ratio = self._leg_pullback_ratio(
            candle=last_candle,
            leg_direction=self.current_leg_direction,
            leg_break_price=self.current_leg_break_price,
            leg_extreme_price=self.current_leg_extreme_price,
        )

        active_level, active_side = self._active_level(
            mode=mode,
            break_event=break_event,
            last_swing_high=last_swing_high,
            last_swing_low=last_swing_low,
        )
        trend_side = self._trend_side_for_mode(mode)

        self.last_entry_flags = {
            "buy_continuation_ready": break_event is not None and break_event.direction == "UP",
            "sell_continuation_ready": break_event is not None and break_event.direction == "DOWN",
            "buy_reversal_ready": False,
            "sell_reversal_ready": False,
            "buy_breakout_watch": False,
            "sell_breakout_watch": False,
        }

        snapshot = TrendSnapshot(
            last_closed_candle_start_ts=last_candle.start_ts,
            mode=mode,
            phase=phase,
            trend_side=trend_side,
            last_break_direction=self.last_break_direction,
            break_event=break_event,
            high_trend=high_trend,
            low_trend=low_trend,
            last_swing_high=last_swing_high.price if last_swing_high is not None else None,
            last_swing_low=last_swing_low.price if last_swing_low is not None else None,
            active_shelf_price=active_level,
            active_shelf_side=active_side,
            active_shelf_source="SWING_STRUCTURE" if active_level is not None else "NONE",
            leg_start_ts=self.current_leg_start_ts,
            leg_direction=self.current_leg_direction,
            leg_break_price=self.current_leg_break_price,
            leg_extreme_price=self.current_leg_extreme_price,
            pullback_ratio=self.current_pullback_ratio,
        )
        self.current_snapshot = snapshot
        if break_event is None and mode == "RANGE":
            self.last_break_direction = "NONE"
        return snapshot

    def rebuild_from_history(self, candles: Sequence[CandleLike]) -> Optional[TrendSnapshot]:
        self.reset_state()
        if not candles:
            return None

        progressive: list[CandleLike] = []
        latest: Optional[TrendSnapshot] = None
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
    ) -> Optional[TrendSnapshot]:
        if self.last_processed_candle_start_ts == candle.start_ts:
            return self.current_snapshot
        snapshot = self._evaluate_snapshot(candles)
        self.current_snapshot = snapshot
        if snapshot is not None:
            self.last_processed_candle_start_ts = snapshot.last_closed_candle_start_ts
        return snapshot

    def execution_context(self) -> dict[str, Any]:
        snapshot = self.current_snapshot
        break_event = snapshot.break_event if snapshot is not None else None
        return {
            "raw_mode": snapshot.mode if snapshot else "RANGE",
            "mode": "TREND" if snapshot and snapshot.mode in {"UPTREND", "DOWNTREND"} else "RANGE",
            "phase": snapshot.phase if snapshot else "RANGE",
            "trend_side": snapshot.trend_side if snapshot else "NONE",
            "last_break_direction": snapshot.last_break_direction if snapshot else "NONE",
            "break_event_direction": break_event.direction if break_event else "NONE",
            "break_event_price": break_event.broken_price if break_event else None,
            "break_event_close_price": break_event.close_price if break_event else None,
            "break_event_swing_kind": break_event.broken_swing_kind if break_event else "NONE",
            "active_shelf_side": snapshot.active_shelf_side if snapshot else "NONE",
            "active_shelf_price": snapshot.active_shelf_price if snapshot else None,
            "active_shelf_source": snapshot.active_shelf_source if snapshot else "NONE",
            "shelf_retest_active": False,
            "extension_active": False,
            "reaction_active": False,
            "leg_direction": snapshot.leg_direction if snapshot else "NONE",
            "leg_start_ts": snapshot.leg_start_ts if snapshot else None,
            "leg_break_price": snapshot.leg_break_price if snapshot else None,
            "leg_extreme_price": snapshot.leg_extreme_price if snapshot else None,
            "pullback_ratio": snapshot.pullback_ratio if snapshot else 0.0,
            "high_trend": snapshot.high_trend if snapshot else "NONE",
            "low_trend": snapshot.low_trend if snapshot else "NONE",
            "last_swing_high": snapshot.last_swing_high if snapshot else None,
            "last_swing_low": snapshot.last_swing_low if snapshot else None,
        }

    def entry_flags(self) -> dict[str, bool]:
        return dict(self.last_entry_flags)

    def status_line(self, price: Optional[float]) -> str:
        snapshot = self.current_snapshot
        if snapshot is None:
            return "trend=RANGE | bias=NONE | level=-"

        anchor_price = price
        if anchor_price is None:
            anchor_price = (
                snapshot.active_shelf_price
                if snapshot.active_shelf_price is not None
                else snapshot.last_swing_high
                if snapshot.last_swing_high is not None
                else snapshot.last_swing_low
            )

        if anchor_price is None:
            return (
                f"trend={snapshot.phase} | bias={snapshot.trend_side} | "
                f"level=-"
            )

        point_size = infer_price_step(anchor_price)
        level_text = (
            _format_price(snapshot.active_shelf_price, point_size)
            if snapshot.active_shelf_price is not None
            else "-"
        )
        return (
            f"trend={snapshot.phase} | bias={snapshot.trend_side} | "
            f"break={snapshot.last_break_direction} | level={level_text}"
        )
