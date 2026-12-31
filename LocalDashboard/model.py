"""Offline Apple Health export reader and experimental dashboard metrics."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from math import expm1, isfinite, pi, sin, cos, atan2, sqrt
from pathlib import PurePosixPath
from statistics import mean, median
from xml.etree.ElementTree import iterparse
from zipfile import ZipFile
from contextlib import ExitStack
from bisect import bisect_right
import re

TYPES = {
    "HKQuantityTypeIdentifierHeartRate": ("hr", "count/min"),
    "HKQuantityTypeIdentifierRestingHeartRate": ("rhr", "count/min"),
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": ("sdnn", "ms"),
    "HKQuantityTypeIdentifierVO2Max": ("vo2", "mL/min·kg"),
    "HKCategoryTypeIdentifierSleepAnalysis": ("sleep", None),
}
ASLEEP = {"Asleep", "AsleepUnspecified", "AsleepCore", "AsleepDeep", "AsleepREM"}
BOUNDS = (.50, .60, .70, .80, .90)
WEIGHTS = (1, 2, 4, 8, 15)
APPLE_OFFSET = re.compile(r" ([+-]\d{2})(\d{2})$")


@dataclass(frozen=True)
class Sample:
    kind: str
    start: float
    end: float
    value: float | str
    source: str


def read_export(path, earliest, latest):
    records = set()
    with ExitStack() as stack:
        if path.suffix.lower() == ".zip":
            archive = stack.enter_context(ZipFile(path))
            names = [x for x in archive.namelist() if PurePosixPath(x).name == "export.xml"]
            if len(names) != 1:
                raise ValueError("ZIP 应包含一份 export.xml")
            stream = stack.enter_context(archive.open(names[0]))
        else:
            stream = stack.enter_context(path.open("rb"))
        elements = iterparse(stream, events=("start", "end"))
        _, root = next(elements)
        if root.tag != "HealthData":
            raise ValueError("文件不是 Apple 健康 XML 导出")
        depth = 0
        for event, element in elements:
            if event == "start":
                depth += 1
                continue
            if depth == 1 and element.tag == "Record":
                record = parse_record(element.attrib, earliest, latest)
                if record is not None:
                    records.add(record)
            if depth == 1:
                root.remove(element)
            depth -= 1
    return records


def parse_record(row, earliest, latest):
    definition = TYPES.get(row.get("type"))
    if definition is None:
        return None
    kind, unit = definition
    try:
        start, end = (datetime.fromisoformat(APPLE_OFFSET.sub(r"\1:\2", row[name]))
                      for name in ("startDate", "endDate"))
        if start.utcoffset() is None or end.utcoffset() is None:
            return None
        start, end = start.timestamp(), end.timestamp()
        if end < earliest or end >= latest or start > end:
            return None
        if unit is None:
            value = row["value"].removeprefix("HKCategoryValueSleepAnalysis")
            if value not in ASLEEP | {"InBed", "Awake"} or not 0 < end - start <= 16 * 3600:
                return None
        else:
            if row.get("unit") != unit and not (kind == "vo2" and row.get("unit") == "ml/kg/min"):
                return None
            value = float(row["value"])
            if not isfinite(value) or value <= 0:
                return None
        return Sample(kind, start, end, value, row.get("sourceName", "未知来源"))
    except (KeyError, ValueError, OverflowError):
        return None


def day_at(timestamp, zone):
    return datetime.fromtimestamp(timestamp, zone).date()


def midnight(day, zone):
    return datetime.combine(day, time.min, zone).timestamp()


def selected_sources(records, source):
    grouped = defaultdict(list)
    for item in records:
        grouped[item.kind].append(item)
    chosen = {}
    for kind, rows in grouped.items():
        counts = Counter(row.source for row in rows if source is None or source == row.source or kind == "vo2")
        if counts:
            name = min(counts, key=lambda key: (-counts[key], key))
            chosen[kind] = sorted((row for row in rows if row.source == name),
                                  key=lambda row: (row.start, row.end, row.value))
    return chosen


def merge(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def sleep_nights(rows, zone):
    asleep = merge((row.start, row.end) for row in rows if row.value in ASLEEP)
    in_bed = merge((row.start, row.end) for row in rows if row.value == "InBed")
    episodes = []
    for start, end in asleep:
        if not episodes or start - episodes[-1][-1][1] > 90 * 60 or end - episodes[-1][0][0] > 16 * 3600:
            episodes.append([])
        episodes[-1].append((start, end))
    nights = {}
    for episode in episodes:
        start, end = episode[0][0], episode[-1][1]
        day = day_at(end, zone)
        seconds = sum(b - a for a, b in episode)
        if seconds < 2 * 3600 or (day in nights and nights[day]["seconds"] >= seconds):
            continue
        full_bed = next((b - a for a, b in in_bed if a <= start and b >= end), None)
        nights[day] = {"start": start, "end": end, "seconds": seconds, "intervals": episode,
                       "efficiency": 100 * seconds / full_bed if full_bed else None}
    return nights


def daily_medians(samples, zone, nights=None):
    groups = defaultdict(list)
    runs = sorted((a, b, day) for day, night in (nights or {}).items() for a, b in night["intervals"])
    starts = [a for a, _, _ in runs]
    for row in samples:
        if nights is not None:
            index = bisect_right(starts, row.start) - 1
            if index >= 0 and row.end <= runs[index][1] and row.start < runs[index][1]:
                groups[runs[index][2]].append(row.value)
        else:
            groups[day_at(row.end, zone)].append(row.value)
    return {day: median(values) for day, values in groups.items()}


def strain_days(samples, resting, maximum, zone, max_gap):
    by_time = defaultdict(list)
    for row in samples:
        by_time[row.start].append(row.value)
    points = [(stamp, median(values)) for stamp, values in sorted(by_time.items())]
    minutes = defaultdict(lambda: [0.0] * 6)
    for (start, first), (end, last) in zip(points, points[1:]):
        span = end - start
        if span <= 0 or span > max_gap:
            continue
        left = start
        while left < end:
            day = day_at(left, zone)
            right = min(end, midnight(day + timedelta(days=1), zone))
            rest = resting.get(day)
            if rest is not None and maximum is not None and maximum > rest:
                # Interpolate only across short gaps; split wherever a zone boundary is crossed.
                thresholds = [rest + q * (maximum - rest) for q in BOUNDS]
                a = first + (last - first) * (left - start) / span
                b = first + (last - first) * (right - start) / span
                cuts = [0.0, 1.0]
                if a != b:
                    cuts += [(threshold - a) / (b - a) for threshold in thresholds
                             if min(a, b) < threshold < max(a, b)]
                cuts.sort()
                for lo, hi in zip(cuts, cuts[1:]):
                    band = bisect_right(thresholds, a + (b - a) * (lo + hi) / 2)
                    minutes[day][band] += (right - left) * (hi - lo) / 60
            left = right
    return minutes


def weighted_baseline(series, day, floor):
    values = [(series[day - timedelta(days=age)], 31 - age) for age in range(1, 31)
              if day - timedelta(days=age) in series]
    if len(values) < 7:
        return None, len(values)
    weights = sum(weight for _, weight in values)
    center = sum(value * weight for value, weight in values) / weights
    spread = sqrt(sum(weight * (value - center) ** 2 for value, weight in values) / weights)
    return (center, max(spread, floor)), len(values)


def sleep_consistency(nights, zone):
    if len(nights) < 7:
        return None
    def neighborhood(field):
        dates = [datetime.fromtimestamp(night[field], zone) for night in nights]
        angles = [(d.hour * 60 + d.minute) * 2 * pi / 1440 for d in dates]
        x, y = mean(map(cos, angles)), mean(map(sin, angles))
        if abs(x) + abs(y) < 1e-9:
            return 0
        center = atan2(y, x)
        return mean(abs(atan2(sin(a - center), cos(a - center))) <= pi / 12 for a in angles)
    return 50 * (neighborhood("start") + neighborhood("end"))


def summarize(records, day, zone, *, age=None, maximum=None, resting=None, sleep_goal=8,
              max_gap=120, source=None):
    data = selected_sources(records, source)
    nights = sleep_nights(data.get("sleep", []), zone)
    sdnn = daily_medians(data.get("sdnn", []), zone, nights)
    rhr = daily_medians(data.get("rhr", []), zone)
    vo2 = daily_medians(data.get("vo2", []), zone)
    days = [day - timedelta(days=i) for i in range(30, -1, -1)]
    maximum_estimated = maximum is None and age is not None
    if maximum_estimated:
        maximum = 208 - .7 * age
    resting_by_day = {}
    for date in days:
        baseline, _ = weighted_baseline(rhr, date, 2)
        resting_by_day[date] = resting if resting is not None else baseline[0] if baseline else rhr.get(date)
    strain = strain_days(data.get("hr", []), resting_by_day, maximum, zone, max_gap)
    zones = strain.get(day)
    raw = sum(duration * weight for duration, weight in zip(zones[1:], WEIGHTS)) if zones else None
    score = -21 * expm1(-.012 * raw) if raw is not None else None
    hrv_base, hrv_count = weighted_baseline(sdnn, day, 3)
    rhr_base, rhr_count = weighted_baseline(rhr, day, 2)
    night = nights.get(day)
    history = [nights[d] for d in days[:-1] if d in nights]
    consistency = sleep_consistency(history, zone)
    duration = night["seconds"] / 3600 if night else None
    recovery = None
    if day in sdnn and day in rhr and hrv_base and rhr_base:
        hrv_z = (sdnn[day] - hrv_base[0]) / hrv_base[1]
        rhr_z = (rhr_base[0] - rhr[day]) / rhr_base[1]
        factors = [(max(-3, min(3, hrv_z)), .55), (max(-3, min(3, rhr_z)), .30)]
        if duration is not None:
            factors.append((max(-3, min(0, 3 * (duration / sleep_goal - 1))), .15))
        recovery = round(50 + 50 / 3 * sum(value * weight for value, weight in factors)
                         / sum(weight for _, weight in factors))
    color = "green" if recovery is not None and recovery > 66 else (
        "yellow" if recovery is not None and recovery >= 34 else "red" if recovery is not None else "none")
    dates = days[1:]
    intense = [sum(strain[d][4:]) for d in dates if d in strain]
    def average(values):
        recorded = [values[d] for d in dates if d in values]
        return {"value": mean(recorded) if recorded else None, "days": len(recorded)}
    return {
        "date": day.isoformat(), "recovery": recovery, "color": color,
        "strain": score, "zones": zones, "resting": resting_by_day[day], "maximum": maximum,
        "maximum_estimated": maximum_estimated,
        "max_gap": max_gap, "sleep_goal": sleep_goal,
        "baseline": {"sdnn": hrv_count, "rhr": rhr_count, "sdnn_value": hrv_base[0] if hrv_base else None,
                     "rhr_value": rhr_base[0] if rhr_base else None},
        "trend": {"dates": [d.isoformat() for d in days[-7:]],
                  "sdnn": [sdnn.get(d) for d in days[-7:]], "rhr": [rhr.get(d) for d in days[-7:]],
                  "sleep": [nights[d]["seconds"] / 3600 if d in nights else None for d in days[-7:]]},
        "sleep_efficiency": night["efficiency"] if night else None,
        "healthspan": {"vo2": average(vo2), "rhr": average(rhr), "sdnn": average(sdnn),
                       "sleep_consistency": consistency, "sleep_nights": len(history),
                       "intense_week": sum(intense) * 7 / 30 if intense else None,
                       "strain_days": len(intense)},
    }
