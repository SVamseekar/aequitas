"""A7 trip geometry from NAP shapes and stops (gotchas.md, GTFS route length)."""

from __future__ import annotations

import numpy as np
import shapely
from pyproj import Transformer

PROJECT = Transformer.from_crs(4326, 2154, always_xy=True)
OFFSET_M = 100.0
OFFSET_GRID_M2 = 2.0**-20
EQUAL_M = 1.11
OVERRUN_KM = 0.0111
FAR_KM = 10.0
SPEED_KPH = {0: 100, 1: 150, 2: 500, 3: 150, 4: 80, 5: 30, 6: 50, 7: 50, 11: 150, 12: 150}


def _legs(latlon: np.ndarray) -> np.ndarray:
    lat, lon = np.radians(latlon).T
    angle = np.sin(np.diff(lat) / 2) ** 2
    angle += np.cos(lat[:-1]) * np.cos(lat[1:]) * np.sin(np.diff(lon) / 2) ** 2
    return 12742.0 * np.arcsin(np.sqrt(np.clip(angle, 0, 1)))


def _grid_offsets(offsets: np.ndarray) -> np.ndarray:
    """Round squared offsets to the binary grid used for cross-CPU ties."""
    return np.round(offsets / OFFSET_GRID_M2) * OFFSET_GRID_M2


def _ordered(
    visits: list[tuple[np.ndarray, np.ndarray]], reverse: bool = False
) -> tuple[float, np.ndarray] | None:
    """Find the least squared offset with strictly increasing path positions."""
    visits = [(positions, _grid_offsets(offsets)) for positions, offsets in visits]
    if reverse:
        visits = [(-positions[::-1], offsets[::-1]) for positions, offsets in visits]
    previous, cost = visits[0]
    links = []
    for positions, offsets in visits[1:]:
        best = np.minimum.accumulate(cost)
        prefix = np.maximum.accumulate(np.where(cost == best, np.arange(len(cost)), 0))
        upper = previous.searchsorted(positions) - 1
        links.append(prefix[np.maximum(upper, 0)])
        cost = offsets + np.where(upper >= 0, best[np.maximum(upper, 0)], np.inf)
        previous = positions
    index = int(np.argmin(cost))
    if not np.isfinite(cost[index]):
        return None
    total = float(cost[index])
    path = [previous[index]]
    for (positions, _), parents in zip(visits[-2::-1], links[::-1], strict=True):
        index = parents[index]
        path.append(positions[index])
    return total, np.array(path[::-1])


class Shape:
    """Spatial index over distinct consecutive shape points in Lambert-93."""

    def __init__(
        self, xy: np.ndarray, km: np.ndarray, published: np.ndarray, anchor_km: np.ndarray
    ) -> None:
        self.km = km
        self.xy = xy
        self.segments = np.diff(self.xy, axis=0)
        self.squared_lengths = np.einsum("ij,ij->i", self.segments, self.segments)
        self.index = shapely.STRtree(
            shapely.linestrings(np.stack((self.xy[:-1], self.xy[1:]), axis=1))
        )
        known = np.isfinite(published)
        self.anchor_units = published[known] if known[0] and known[-1] else np.empty(0)
        self.anchor_km = anchor_km[known]
        if len(self.anchor_units) and self.anchor_units[0] == self.anchor_units[-1]:
            self.anchor_units = np.empty(0)

    @classmethod
    def from_rows(cls, lat: list, lon: list, sequence: list, distances: list) -> Shape | None:
        coords = np.column_stack((lat, lon)).astype(float)
        order = np.array(sequence, dtype=float)
        units = np.array(distances, dtype=float)
        if (
            len(coords) < 2
            or not np.isfinite(coords).all()
            or not np.isfinite(order).all()
            or not np.all((order >= 0) & (order == np.floor(order)))
            or np.any(np.diff(order) <= 0)
            or not np.all(
                (coords[:, 0] >= 35)
                & (coords[:, 0] <= 72)
                & (coords[:, 1] >= -25)
                & (coords[:, 1] <= 45)
            )
        ):
            return None
        km = np.r_[0.0, np.cumsum(_legs(coords))]
        known = np.isfinite(units)
        change = np.diff(units[known])
        if (
            km[-1] <= 0
            or np.isinf(units).any()
            or (units[known] < 0).any()
            or (change < 0).any()
            or ((change == 0) & (np.diff(km[known]) * 1000 > EQUAL_M)).any()
        ):
            return None
        distinct_km = np.r_[True, np.diff(km) > 0]
        coords = coords[distinct_km]
        xy = np.column_stack(PROJECT.transform(coords[:, 1], coords[:, 0]))
        # Nearly identical coordinates can round to one projected point.
        distinct_xy = np.r_[True, np.any(np.diff(xy, axis=0) != 0, axis=1)]
        if distinct_xy.sum() < 2:
            return None
        return cls(xy[distinct_xy], km[distinct_km][distinct_xy], units, km)

    def _fraction(self, xy: np.ndarray, segments: np.ndarray) -> np.ndarray:
        return (
            np.einsum("ij,ij->i", xy - self.xy[segments], self.segments[segments])
            / self.squared_lengths[segments]
        )

    def _projections(self, xy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        # The index returns every segment in the window, so no shortlist bound is needed.
        nearby = np.sort(self.index.query(shapely.box(*(xy - OFFSET_M), *(xy + OFFSET_M))))
        if not len(nearby):
            return np.empty(0), np.empty(0)
        fractions = self._fraction(xy, nearby)
        interior = (fractions > 0) & (fractions < 1)
        segments = nearby[interior]
        ratios = fractions[interior]
        vertices = nearby[
            (fractions <= 0)
            & ((nearby == 0) | np.r_[False, (np.diff(nearby) == 1) & (fractions[:-1] >= 1)])
        ]
        if nearby[-1] == len(self.segments) - 1 and fractions[-1] >= 1:
            vertices = np.r_[vertices, len(self.segments)]
        segment_km = self.km[segments + 1] - self.km[segments]
        positions = np.r_[self.km[vertices], self.km[segments] + ratios * segment_km]
        # Compute interior residuals relative to the segment to avoid rounding at
        # the Lambert-93 origin before comparing the squared offsets.
        residuals = np.vstack((
            self.xy[vertices] - xy,
            (xy - self.xy[segments]) - ratios[:, None] * self.segments[segments],
        ))
        offsets = np.sum(residuals**2, axis=1)
        accepted = np.flatnonzero(offsets <= OFFSET_M**2)
        by_distance = accepted[np.argsort(positions[accepted])]
        return positions[by_distance], _grid_offsets(offsets[by_distance])

    def _anchor(
        self, stop: np.ndarray, distance: float, final: bool
    ) -> tuple[np.ndarray, np.ndarray] | None:
        if distance < self.anchor_units[0]:
            return None
        if distance > self.anchor_units[-1] and (
            not final or np.linalg.norm(stop - self.xy[-1]) >= OVERRUN_KM * 1000
        ):
            return None
        km = float(np.interp(distance, self.anchor_units, self.anchor_km))
        xy = np.array([np.interp(km, self.km, axis) for axis in self.xy.T])
        offset = float(np.sum((xy - stop) ** 2))
        if offset <= OFFSET_M**2:
            return np.array([km]), _grid_offsets(np.array([offset]))
        return None

    def _confirmed(self, index: int, stop: np.ndarray, path: np.ndarray) -> bool:
        position = path[index]
        candidates, _ = self._projections(stop)
        if index == 0 and np.any(candidates == self.km[0]):
            overrun = -self._fraction(stop, np.array([0]))[0] * (self.km[1] - self.km[0])
            if overrun > OVERRUN_KM:
                candidates = candidates[candidates != self.km[0]]
        if index == len(path) - 1 and np.any(candidates == self.km[-1]):
            final = len(self.segments) - 1
            overrun = (self._fraction(stop, np.array([final]))[0] - 1) * (self.km[-1] - self.km[-2])
            if overrun > OVERRUN_KM:
                candidates = candidates[candidates != self.km[-1]]
        previous = path[index - 1] if index > 0 else -np.inf
        following = path[index + 1] if index + 1 < len(path) else np.inf
        if np.any(
            (candidates > previous)
            & (candidates < following)
            & (np.abs(candidates - position) <= OVERRUN_KM)
        ):
            return True
        if index not in (0, len(path) - 1):
            return False
        start = index == 0
        segment = np.clip(
            self.km.searchsorted(position, side="right" if start else "left") - 1,
            0,
            len(self.segments) - 1,
        )
        fraction = self._fraction(stop, np.array([segment]))[0]
        projected = self.km[segment] + fraction * (self.km[segment + 1] - self.km[segment])
        return 0 <= (position - projected if start else projected - position) <= OVERRUN_KM

    def _retraces(self, start: float, end: float) -> bool:
        first, last = sorted((abs(start), abs(end)))
        for before in range(len(self.segments) - 1):
            if not first < self.km[before + 1] < last:
                continue
            for after in (before + 1, before + 2):
                if after >= len(self.segments):
                    continue
                if after == before + 2 and self.squared_lengths[before + 1] > EQUAL_M**2:
                    continue
                if self.segments[before] @ self.segments[after] >= 0:
                    continue
                short, long = sorted((before, after), key=self.squared_lengths.__getitem__)
                edge = self.xy[short : short + 2] - self.xy[long]
                direction = self.segments[long]
                fractions = np.clip(edge @ direction / self.squared_lengths[long], 0, 1)
                if np.all(np.linalg.norm(edge - fractions[:, None] * direction, axis=1) <= EQUAL_M):
                    return True
        return False

    def trace(
        self, latlon: np.ndarray, distances: np.ndarray, direct: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, bool, bool] | None:
        """Locate calls in order and identify permitted exceptions to the leg ratio."""
        known = np.isfinite(distances)
        if (
            np.isinf(distances).any()
            or (distances[known] < 0).any()
            or (np.diff(distances[known]) <= 0).any()
        ):
            return None
        xy = np.column_stack(PROJECT.transform(latlon[:, 1], latlon[:, 0]))
        anchored = known & bool(len(self.anchor_units))
        visits = []
        for i, (point, use_distance) in enumerate(zip(xy, anchored, strict=True)):
            match = (
                self._anchor(point, distances[i], i == len(xy) - 1)
                if use_distance
                else self._projections(point)
            )
            if match is None or not len(match[0]):
                return None
            visits.append(match)
        candidates = [_ordered(visits)]
        if not anchored.any():
            candidates.append(_ordered(visits, reverse=True))
        best = min(
            (match for match in candidates if match is not None),
            key=lambda match: match[0],
            default=None,
        )
        if best is None:
            return None
        positions = best[1]
        legs = np.diff(positions)
        if legs.sum() < 0.5 * direct.sum():
            return None
        detours = legs > 3 * direct
        confirmed = np.zeros(len(xy), dtype=bool)
        for i in np.flatnonzero(anchored & (np.r_[detours, False] | np.r_[False, detours])):
            confirmed[i] = self._confirmed(i, xy[i], positions)
        loop = bool(
            len(legs) == 1
            and detours[0]
            and direct[0] <= OFFSET_M / 1000
            and not self._retraces(positions[0], positions[-1])
        )
        return legs, detours & ~(confirmed[:-1] & confirmed[1:]), loop, bool(confirmed.all())


def _speed_elapsed(arrival: np.ndarray, departure: np.ndarray | np.float64) -> np.ndarray:
    delta = arrival - departure
    minute_aligned = (arrival % 60 == 0) & (departure % 60 == 0)
    return np.where(delta <= 0, 60, delta + 60 * minute_aligned)


def _far_span_too_fast(
    legs: np.ndarray, arrivals: np.ndarray, departures: np.ndarray, speed: int
) -> bool:
    positions = np.r_[0.0, np.cumsum(legs)]
    can_span_far = positions[-1] - positions[:-2] > FAR_KM
    for start in np.flatnonzero(can_span_far & np.isfinite(departures[:-2])):
        # Use the span's own endpoint clocks, including any intermediate dwell.
        end_positions = positions[start + 2 :]
        distances = end_positions - positions[start]
        far = distances > FAR_KM
        elapsed = _speed_elapsed(arrivals[start + 2 :][far], departures[start])
        if np.any(distances[far] * 3600 > speed * elapsed):
            return True
    return False


def trace_km(
    trace: tuple[np.ndarray, np.ndarray, bool, bool],
    arrivals: np.ndarray,
    departures: np.ndarray,
    direct: np.ndarray,
    route_type: int,
) -> float | None:
    legs, unconfirmed_detours, loop, confirmed = trace
    default_speed = 150 if 700 <= route_type <= 799 else 200
    speed = SPEED_KPH.get(route_type, default_speed)
    elapsed = _speed_elapsed(arrivals[1:], departures[:-1])
    if np.any(legs * 3600 > speed * elapsed):
        return None
    detours = legs > 3 * direct
    # For a two-call loop trace() has checked the absence of an immediate retrace.
    unsupported = np.any(unconfirmed_detours) or np.any(detours & ~np.isfinite(elapsed))
    if unsupported and not (loop and (np.isfinite(elapsed[0]) or confirmed)):
        return None
    km = float(legs.sum())
    if km > FAR_KM and _far_span_too_fast(legs, arrivals, departures, speed):
        return None
    return km
