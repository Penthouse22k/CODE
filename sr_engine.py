from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol, Sequence

from param_manager import PARAM_MANAGER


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


def get_sr_param(name: str, default: Any) -> Any:
    params = PARAM_MANAGER.get()
    return getattr(params, name, default)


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
        self.last_support_touch_ts: Optional[float] = None
        self.last_resistance_touch_ts: Optional[float] = None
        self.last_support_zone: Optional[SRZone] = None
        self.last_resistance_zone: Optional[SRZone] = None
        self.pending_break_support: Optional[SRZone] = None
        self.pending_break_resistance: Optional[SRZone] = None
        self.pending_break_support_ts: Optional[float] = None
        self.pending_break_resistance_ts: Optional[float] = None
        self.active_flipped_support: Optional[SRZone] = None
        self.active_flipped_resistance: Optional[SRZone] = None

    def _lookback_candles(self) -> int:
        return max(30, int(get_sr_param("sr_zone_lookback_candles", 180)))

    def _swing_left_bars(self) -> int:
        return max(1, int(get_sr_param("sr_swing_left_bars", 2)))

    def _swing_right_bars(self) -> int:
        return max(1, int(get_sr_param("sr_swing_right_bars", 2)))

    def _zone_half_width_points(self) -> int:
        return max(1, int(get_sr_param("sr_zone_half_width_points", 5)))

    def _merge_distance_points(self) -> int:
        return max(1, int(get_sr_param("sr_zone_merge_distance_points", 8)))

    def _reaction_confirm_points(self) -> int:
        return max(1, int(get_sr_param("sr_level_reaction_confirm_points", 4)))

    def _break_confirm_points(self) -> int:
        return max(1, int(get_sr_param("sr_level_break_confirm_points", 4)))

    def _zone_min_touches(self) -> int:
        return max(1, int(get_sr_param("sr_zone_min_touches", 1)))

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

    def _merge_levels(
        self,
        levels: list[_SwingLevel],
        side: str,
        point_size: float,
    ) -> list[SRZone]:
        if not levels:
            return []

        half_width = point_size * self._zone_half_width_points()
        merge_distance = point_size * self._merge_distance_points()

        ordered = sorted(levels, key=lambda level: level.price)
        clusters: list[list[_SwingLevel]] = []

        for level in ordered:
            if not clusters:
                clusters.append([level])
                continue

            cluster = clusters[-1]
            cluster_mid = sum(item.price for item in cluster) / len(cluster)
            if abs(level.price - cluster_mid) <= merge_distance:
                cluster.append(level)
            else:
                clusters.append([level])

        zones: list[SRZone] = []
        for cluster in clusters:
            if len(cluster) < self._zone_min_touches():
                continue
            mid_price = sum(item.price for item in cluster) / len(cluster)
            last_touch_ts = max(item.candle_start_ts for item in cluster)
            touch_count = len(cluster)
            zones.append(
                SRZone(
                    side=side,
                    low_price=mid_price - half_width,
                    high_price=mid_price + half_width,
                    mid_price=mid_price,
                    trigger_price=min(item.price for item in cluster) if side == "SUPPORT" else max(item.price for item in cluster),
                    touch_count=touch_count,
                    strength_score=float(touch_count),
                    last_touch_ts=last_touch_ts,
                )
            )

        return zones

    def _build_zones(self, candles: Sequence[CandleLike]) -> tuple[list[SRZone], list[SRZone]]:
        if not candles:
            return [], []

        recent = candles[-self._lookback_candles():]
        anchor_price = recent[-1].close
        point_size = infer_price_step(anchor_price)

        highs, lows = self._detect_levels(recent)
        support_zones = self._merge_levels(lows, "SUPPORT", point_size)
        resistance_zones = self._merge_levels(highs, "RESISTANCE", point_size)
        support_zones, resistance_zones = self._apply_role_flips(
            support_zones,
            resistance_zones,
            point_size,
        )
        return support_zones, resistance_zones

    def _nearest_support(self, zones: list[SRZone], close_price: float) -> Optional[SRZone]:
        inside = [
            zone for zone in zones
            if zone.low_price <= close_price <= zone.high_price
        ]
        if inside:
            return max(inside, key=lambda zone: zone.mid_price)

        below = [
            zone for zone in zones
            if zone.mid_price <= close_price
        ]
        if below:
            return max(below, key=lambda zone: zone.mid_price)

        return None

    def _nearest_resistance(self, zones: list[SRZone], close_price: float) -> Optional[SRZone]:
        inside = [
            zone for zone in zones
            if zone.low_price <= close_price <= zone.high_price
        ]
        if inside:
            return min(inside, key=lambda zone: zone.mid_price)

        above = [
            zone for zone in zones
            if zone.mid_price >= close_price
        ]
        if above:
            return min(above, key=lambda zone: zone.mid_price)

        return None

    def _same_zone(self, left: Optional[SRZone], right: Optional[SRZone], point_size: float) -> bool:
        if left is None or right is None:
            return False

        tolerance = max(point_size * self._merge_distance_points(), point_size)
        return (
            abs(left.mid_price - right.mid_price) <= tolerance
            and abs(left.low_price - right.low_price) <= tolerance
            and abs(left.high_price - right.high_price) <= tolerance
        )

    def _zones_overlap(self, left: SRZone, right: SRZone, point_size: float) -> bool:
        if max(left.low_price, right.low_price) <= min(left.high_price, right.high_price):
            return True

        tolerance = max(point_size * self._merge_distance_points(), point_size)
        return abs(left.mid_price - right.mid_price) <= tolerance

    def _clone_zone_with_side(self, zone: SRZone, side: str, source: str, last_touch_ts: float) -> SRZone:
        return SRZone(
            side=side,
            low_price=zone.low_price,
            high_price=zone.high_price,
            mid_price=zone.mid_price,
            trigger_price=zone.trigger_price,
            touch_count=zone.touch_count,
            strength_score=zone.strength_score,
            last_touch_ts=last_touch_ts,
            source=source,
        )

    def _clear_support_touch(self) -> None:
        self.last_support_touch_ts = None
        self.last_support_zone = None

    def _clear_resistance_touch(self) -> None:
        self.last_resistance_touch_ts = None
        self.last_resistance_zone = None

    def _invalidate_role_flips(self, candle: CandleLike, break_confirm: float, point_size: float) -> None:
        if (
            self.active_flipped_support is not None
            and candle.close <= (self.active_flipped_support.low_price - break_confirm)
        ):
            self.active_flipped_support = None
            if self.last_support_zone is not None and self.last_support_zone.source == "BROKEN_RESISTANCE_FLIP":
                self._clear_support_touch()

        if (
            self.active_flipped_resistance is not None
            and candle.close >= (self.active_flipped_resistance.high_price + break_confirm)
        ):
            self.active_flipped_resistance = None
            if self.last_resistance_zone is not None and self.last_resistance_zone.source == "BROKEN_SUPPORT_FLIP":
                self._clear_resistance_touch()

    def _apply_role_flips(
        self,
        support_zones: list[SRZone],
        resistance_zones: list[SRZone],
        point_size: float,
    ) -> tuple[list[SRZone], list[SRZone]]:
        filtered_support = list(support_zones)
        filtered_resistance = list(resistance_zones)

        if self.active_flipped_support is not None:
            filtered_support = [
                zone for zone in filtered_support
                if not self._zones_overlap(zone, self.active_flipped_support, point_size)
            ]
            filtered_resistance = [
                zone for zone in filtered_resistance
                if not self._zones_overlap(zone, self.active_flipped_support, point_size)
            ]
            filtered_support.append(self.active_flipped_support)

        if self.active_flipped_resistance is not None:
            filtered_support = [
                zone for zone in filtered_support
                if not self._zones_overlap(zone, self.active_flipped_resistance, point_size)
            ]
            filtered_resistance = [
                zone for zone in filtered_resistance
                if not self._zones_overlap(zone, self.active_flipped_resistance, point_size)
            ]
            filtered_resistance.append(self.active_flipped_resistance)

        filtered_support.sort(key=lambda zone: zone.mid_price)
        filtered_resistance.sort(key=lambda zone: zone.mid_price)
        return filtered_support, filtered_resistance

    def _distance_from_zone(self, close_price: float, zone: Optional[SRZone], point_size: float) -> Optional[float]:
        if zone is None or point_size <= 0.0:
            return None
        if zone.low_price <= close_price <= zone.high_price:
            return 0.0
        if close_price < zone.low_price:
            return max(0.0, (zone.low_price - close_price) / point_size)
        return max(0.0, (close_price - zone.high_price) / point_size)

    def _evaluate_snapshot(self, candles: Sequence[CandleLike]) -> Optional[SRSnapshot]:
        if not candles:
            return None

        last_candle = candles[-1]
        prev_candle = candles[-2] if len(candles) >= 2 else None

        point_size = infer_price_step(last_candle.close)
        reaction_confirm = point_size * self._reaction_confirm_points()
        break_confirm = point_size * self._break_confirm_points()
        self._invalidate_role_flips(last_candle, break_confirm, point_size)
        support_zones, resistance_zones = self._build_zones(candles)

        nearest_support = self._nearest_support(support_zones, last_candle.close)
        nearest_resistance = self._nearest_resistance(resistance_zones, last_candle.close)

        in_support_zone = bool(
            nearest_support
            and last_candle.low <= nearest_support.high_price
            and last_candle.high >= nearest_support.low_price
        )
        in_resistance_zone = bool(
            nearest_resistance
            and last_candle.high >= nearest_resistance.low_price
            and last_candle.low <= nearest_resistance.high_price
        )

        if in_support_zone and nearest_support is not None:
            self.last_support_touch_ts = last_candle.start_ts
            self.last_support_zone = nearest_support

        if in_resistance_zone and nearest_resistance is not None:
            self.last_resistance_touch_ts = last_candle.start_ts
            self.last_resistance_zone = nearest_resistance

        leaving_support = bool(
            prev_candle is not None
            and
            self.last_support_touch_ts is not None
            and self.last_support_zone is not None
            and prev_candle.start_ts == self.last_support_touch_ts
            and last_candle.start_ts > self.last_support_touch_ts
            and last_candle.close >= (self.last_support_zone.high_price + reaction_confirm)
        )
        leaving_resistance = bool(
            prev_candle is not None
            and
            self.last_resistance_touch_ts is not None
            and self.last_resistance_zone is not None
            and prev_candle.start_ts == self.last_resistance_touch_ts
            and last_candle.start_ts > self.last_resistance_touch_ts
            and last_candle.close <= (self.last_resistance_zone.low_price - reaction_confirm)
        )

        breaking_resistance = False
        if prev_candle is not None and nearest_resistance is not None:
            breaking_resistance = (
                prev_candle.close <= nearest_resistance.high_price
                and last_candle.close >= (nearest_resistance.high_price + break_confirm)
            )

        breaking_support = False
        if prev_candle is not None and nearest_support is not None:
            breaking_support = (
                prev_candle.close >= nearest_support.low_price
                and last_candle.close <= (nearest_support.low_price - break_confirm)
            )

        held_above_broken_resistance = False
        held_above_broken_resistance_zone: Optional[SRZone] = None
        if breaking_resistance and nearest_resistance is not None:
            self.pending_break_resistance = nearest_resistance
            self.pending_break_resistance_ts = last_candle.start_ts

        if (
            self.pending_break_resistance is not None
            and self.pending_break_resistance_ts is not None
            and last_candle.start_ts > self.pending_break_resistance_ts
        ):
            zone = self.pending_break_resistance
            held_above_broken_resistance = last_candle.close >= (zone.high_price + break_confirm)
            if held_above_broken_resistance:
                held_above_broken_resistance_zone = zone
            failed_break = last_candle.close <= zone.low_price
            if held_above_broken_resistance or failed_break:
                self.pending_break_resistance = None
                self.pending_break_resistance_ts = None

        held_below_broken_support = False
        held_below_broken_support_zone: Optional[SRZone] = None
        if breaking_support and nearest_support is not None:
            self.pending_break_support = nearest_support
            self.pending_break_support_ts = last_candle.start_ts

        if (
            self.pending_break_support is not None
            and self.pending_break_support_ts is not None
            and last_candle.start_ts > self.pending_break_support_ts
        ):
            zone = self.pending_break_support
            held_below_broken_support = last_candle.close <= (zone.low_price - break_confirm)
            if held_below_broken_support:
                held_below_broken_support_zone = zone
            failed_break = last_candle.close >= zone.high_price
            if held_below_broken_support or failed_break:
                self.pending_break_support = None
                self.pending_break_support_ts = None

        if held_above_broken_resistance and held_above_broken_resistance_zone is not None:
            self.active_flipped_support = self._clone_zone_with_side(
                held_above_broken_resistance_zone,
                side="SUPPORT",
                source="BROKEN_RESISTANCE_FLIP",
                last_touch_ts=last_candle.start_ts,
            )
            if self.active_flipped_resistance is not None and self._zones_overlap(
                self.active_flipped_resistance,
                self.active_flipped_support,
                point_size,
            ):
                self.active_flipped_resistance = None

        if held_below_broken_support and held_below_broken_support_zone is not None:
            self.active_flipped_resistance = self._clone_zone_with_side(
                held_below_broken_support_zone,
                side="RESISTANCE",
                source="BROKEN_SUPPORT_FLIP",
                last_touch_ts=last_candle.start_ts,
            )
            if self.active_flipped_support is not None and self._zones_overlap(
                self.active_flipped_support,
                self.active_flipped_resistance,
                point_size,
            ):
                self.active_flipped_support = None

        support_reference = (
            self.last_support_zone
            if (in_support_zone or leaving_support) and self.last_support_zone is not None
            else nearest_support
        )
        resistance_reference = (
            self.last_resistance_zone
            if (in_resistance_zone or leaving_resistance) and self.last_resistance_zone is not None
            else nearest_resistance
        )
        support_trigger_price = support_reference.trigger_price if support_reference is not None else None
        resistance_trigger_price = resistance_reference.trigger_price if resistance_reference is not None else None

        state = "MIDDLE"
        if held_above_broken_resistance:
            state = "ABOVE_BROKEN_RESISTANCE"
        elif held_below_broken_support:
            state = "BELOW_BROKEN_SUPPORT"
        elif breaking_resistance:
            state = "BREAKING_RESISTANCE"
        elif breaking_support:
            state = "BREAKING_SUPPORT"
        elif leaving_support:
            state = "LEAVING_FLIPPED_SUPPORT" if support_reference and support_reference.source == "BROKEN_RESISTANCE_FLIP" else "LEAVING_SUPPORT"
        elif leaving_resistance:
            state = "LEAVING_FLIPPED_RESISTANCE" if resistance_reference and resistance_reference.source == "BROKEN_SUPPORT_FLIP" else "LEAVING_RESISTANCE"
        elif in_support_zone:
            state = "AT_FLIPPED_SUPPORT" if support_reference and support_reference.source == "BROKEN_RESISTANCE_FLIP" else "AT_SUPPORT"
        elif in_resistance_zone:
            state = "AT_FLIPPED_RESISTANCE" if resistance_reference and resistance_reference.source == "BROKEN_SUPPORT_FLIP" else "AT_RESISTANCE"

        return SRSnapshot(
            last_closed_candle_start_ts=last_candle.start_ts,
            nearest_support=nearest_support,
            nearest_resistance=nearest_resistance,
            support_distance_points=self._distance_from_zone(last_candle.close, nearest_support, point_size),
            resistance_distance_points=self._distance_from_zone(last_candle.close, nearest_resistance, point_size),
            support_trigger_price=support_trigger_price,
            resistance_trigger_price=resistance_trigger_price,
            in_support_zone=in_support_zone,
            in_resistance_zone=in_resistance_zone,
            leaving_support=leaving_support,
            leaving_resistance=leaving_resistance,
            breaking_support=breaking_support,
            breaking_resistance=breaking_resistance,
            held_below_broken_support=held_below_broken_support,
            held_above_broken_resistance=held_above_broken_resistance,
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
            "in_support_zone": snapshot.in_support_zone if snapshot else False,
            "in_resistance_zone": snapshot.in_resistance_zone if snapshot else False,
            "leaving_support": snapshot.leaving_support if snapshot else False,
            "leaving_resistance": snapshot.leaving_resistance if snapshot else False,
            "breaking_support": snapshot.breaking_support if snapshot else False,
            "breaking_resistance": snapshot.breaking_resistance if snapshot else False,
            "held_below_broken_support": snapshot.held_below_broken_support if snapshot else False,
            "held_above_broken_resistance": snapshot.held_above_broken_resistance if snapshot else False,
            "support_distance_points": snapshot.support_distance_points if snapshot else None,
            "resistance_distance_points": snapshot.resistance_distance_points if snapshot else None,
            "support_trigger_price": snapshot.support_trigger_price if snapshot else None,
            "resistance_trigger_price": snapshot.resistance_trigger_price if snapshot else None,
            "nearest_support_price": snapshot.nearest_support.mid_price if snapshot and snapshot.nearest_support else None,
            "nearest_resistance_price": snapshot.nearest_resistance.mid_price if snapshot and snapshot.nearest_resistance else None,
            "support_reference_source": snapshot.support_reference_source if snapshot else "NONE",
            "resistance_reference_source": snapshot.resistance_reference_source if snapshot else "NONE",
        }
