#!/usr/bin/env python3
"""
Concept2 ergometer workout analyzer (CSV-based, standard library only).

Reads a Concept2 stroke-detail CSV export from the same directory and produces:
  - Workout content summary (segments + totals)
  - Inferred training goal
  - Performance evaluation
  - ASCII visualizations in the terminal
  - A standalone HTML report with SVG charts (workout_report.html)

All output is in English. Single file. No third-party dependencies.
"""

import argparse
import csv
import glob
import json
import os
import re
import sys
from statistics import mean, pstdev
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(HERE, ".env")


# ---------- .env loading (python-dotenv if installed, stdlib fallback) ----------

def load_env():
    """Populate os.environ from .env. Uses python-dotenv when available."""
    try:
        from dotenv import load_dotenv  # type: ignore
        load_dotenv(ENV_FILE, override=False)
        return
    except ImportError:
        pass
    if not os.path.exists(ENV_FILE):
        return
    with open(ENV_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


load_env()


# ---------- IO ----------

def find_csv():
    matches = sorted(glob.glob(os.path.join(HERE, "concept2-result-*.csv")))
    if not matches:
        matches = sorted(glob.glob(os.path.join(HERE, "*.csv")))
    if not matches:
        sys.exit(f"No CSV file found in {HERE}")
    return matches[-1]


def parse_float(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def read_csv(path):
    samples = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            samples.append({
                "n": int(parse_float(row.get("Number")) or 0),
                "t": parse_float(row.get("Time (seconds)")) or 0.0,
                "d": parse_float(row.get("Distance (meters)")) or 0.0,
                "pace": parse_float(row.get("Pace (seconds)")) or 0.0,
                "watts": parse_float(row.get("Watts")),
                "cal_hr": parse_float(row.get("Cal/Hr")),
                "sr": parse_float(row.get("Stroke Rate")),
                "hr": parse_float(row.get("Heart Rate")),
            })
    if not samples:
        sys.exit(f"CSV {path} contained no data rows")
    return samples


# ---------- interval detection ----------

def detect_intervals(samples):
    """A new interval starts when the segment-local Time decreases sharply."""
    intervals = []
    cur = []
    last_t = None
    for s in samples:
        if last_t is not None and s["t"] < last_t - 5:
            if cur:
                intervals.append(cur)
            cur = []
        cur.append(s)
        last_t = s["t"]
    if cur:
        intervals.append(cur)
    return intervals


def split_continuous(intervals):
    """If we have ONE long continuous segment, slice it into ~8 distance-equal
    virtual splits so downstream analysis still has something to compare.
    Returns (intervals, is_continuous, split_meters)."""
    if len(intervals) != 1:
        return intervals, False, 0
    seg = intervals[0]
    if not seg:
        return intervals, False, 0
    dur = max(s["t"] for s in seg)
    dist = max(s["d"] for s in seg)
    if dur < 300 or dist < 1500:  # < 5 min or < 1.5 km: leave alone
        return intervals, False, 0

    # Pick a split distance close to dist/8, snapped to a nice number.
    raw = dist / 8
    for nice in (250, 500, 1000, 2000):
        if raw <= nice * 1.5:
            split_m = nice
            break
    else:
        split_m = 2000

    chunks = []
    cur = []
    boundary = split_m
    for s in seg:
        if s["d"] > boundary and cur:
            chunks.append(cur)
            cur = []
            boundary += split_m
        cur.append(s)
    if cur:
        chunks.append(cur)

    # Normalise each chunk so t and d are chunk-local (so interval_stats works).
    norm_chunks = []
    for chunk in chunks:
        if not chunk:
            continue
        t0 = chunk[0]["t"]
        d0 = chunk[0]["d"]
        norm = [dict(s, t=s["t"] - t0, d=s["d"] - d0) for s in chunk]
        norm_chunks.append(norm)
    return norm_chunks, True, split_m


# ---------- stats ----------

def valid(samples, key):
    return [s[key] for s in samples if s.get(key) is not None]


def interval_stats(seg):
    duration = max(s["t"] for s in seg)
    distance = max(s["d"] for s in seg)
    # "Core" rowing samples: drop coast/cool-down where pace balloons relative
    # to the segment's own pace. Adaptive cutoff handles both fast intervals
    # (~100 s/500m) and slower steady-state pieces (~130 s/500m).
    seg_paces = [s["pace"] for s in seg if s["pace"] and 0 < s["pace"] < 250]
    if seg_paces:
        cutoff = sorted(seg_paces)[len(seg_paces) // 2] * 1.4
    else:
        cutoff = 250
    core = [s for s in seg if 0 < (s["pace"] or 0) < cutoff]
    avg_pace = (duration / distance * 500) if distance > 0 else 0
    ws = valid(core, "watts")
    hrs = valid(seg, "hr")
    srs = valid(core, "sr")
    return {
        "duration": duration,
        "distance": distance,
        "avg_pace": avg_pace,
        "avg_watts": mean(ws) if ws else 0,
        "max_watts": max(ws) if ws else 0,
        "avg_hr": mean(hrs) if hrs else 0,
        "max_hr": max(hrs) if hrs else 0,
        "min_hr": min(hrs) if hrs else 0,
        "avg_sr": mean(srs) if srs else 0,
        "samples": seg,
        "core": core,
    }


def overall_stats(intervals_stats):
    total_dur = sum(i["duration"] for i in intervals_stats)
    total_dist = sum(i["distance"] for i in intervals_stats)
    avg_pace = (total_dur / total_dist * 500) if total_dist > 0 else 0
    all_w, all_hr, all_sr = [], [], []
    for it in intervals_stats:
        all_w += valid(it["core"], "watts")
        all_hr += valid(it["samples"], "hr")
        all_sr += valid(it["core"], "sr")
    pace_cv = (pstdev([i["avg_pace"] for i in intervals_stats]) / avg_pace * 100) if avg_pace > 0 and len(intervals_stats) > 1 else 0
    watts_cv = (pstdev([i["avg_watts"] for i in intervals_stats]) / (mean(all_w) if all_w else 1) * 100) if all_w and len(intervals_stats) > 1 else 0
    return {
        "n_intervals": len(intervals_stats),
        "total_time": total_dur,
        "total_distance": total_dist,
        "avg_pace": avg_pace,
        "avg_watts": mean(all_w) if all_w else 0,
        "max_watts": max(all_w) if all_w else 0,
        "avg_hr": mean(all_hr) if all_hr else 0,
        "max_hr": max(all_hr) if all_hr else 0,
        "min_hr": min(all_hr) if all_hr else 0,
        "avg_sr": mean(all_sr) if all_sr else 0,
        "pace_cv": pace_cv,
        "watts_cv": watts_cv,
    }


# ---------- formatters ----------

def fmt_time(seconds):
    h, rem = divmod(int(round(seconds)), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_pace(sec):
    if sec <= 0:
        return "--:--"
    m, s = divmod(int(round(sec)), 60)
    return f"{m}:{s:02d}"


# ---------- planned-vs-actual inference ----------

DIST_CANDIDATES = sorted({100, 200, 250, 300, 400, 500, 600, 750, 1000, 1250, 1500,
                          2000, 2500, 3000, 4000, 5000, 6000, 8000, 10000, 15000,
                          21097, 42195} | {50 * i for i in range(1, 21)})

TIME_CANDIDATES = sorted({20, 30, 45, 60, 90, 120, 180, 240, 300, 360, 420, 480,
                          600, 900, 1200, 1500, 1800, 2400, 3000, 3600, 4200, 5400})


def _snap(value, candidates, tol=0.05):
    if value <= 0:
        return None
    best = min(candidates, key=lambda c: abs(c - value))
    return best if abs(best - value) / value <= tol else None


def detect_main_set(stats):
    """Split stats into (main_indices, extra_indices). Extras are outlier
    segments whose distance OR duration is far from the median (likely warmup
    or coast/cooldown rows). Always treats <3-segment workouts as all-main."""
    n = len(stats)
    if n < 3:
        return list(range(n)), []
    distances = sorted(s["distance"] for s in stats)
    durations = sorted(s["duration"] for s in stats)
    med_d = distances[n // 2]
    med_t = durations[n // 2]
    main, extras = [], []
    for i, s in enumerate(stats):
        d_off = abs(s["distance"] - med_d) / med_d if med_d else 0
        t_off = abs(s["duration"] - med_t) / med_t if med_t else 0
        if d_off > 0.35 or t_off > 0.35:
            extras.append(i)
        else:
            main.append(i)
    return main, extras


def infer_planned(stats, is_continuous):
    """Return dict {mode: 'distance'|'time', n, per_segment, total} or None.

    For continuous mode we snap the TOTAL (across virtual splits). For
    intervals we snap the segment mean and require a tight 5% fit. When both
    dimensions snap, we pick the one whose actual mean lies closer to its
    snapped target -- that's the dimension the user set on the PM5."""
    if not stats:
        return None

    if is_continuous:
        d = sum(s["distance"] for s in stats)
        t = sum(s["duration"] for s in stats)
        sd = _snap(d, DIST_CANDIDATES, tol=0.05)
        st = _snap(t, TIME_CANDIDATES, tol=0.05)
        if sd and st:
            err_d = abs(sd - d) / d
            err_t = abs(st - t) / t
            chosen = ("time", st) if err_t < err_d else ("distance", sd)
        elif sd:
            chosen = ("distance", sd)
        elif st:
            chosen = ("time", st)
        else:
            return None
        mode, val = chosen
        return {"mode": mode, "n": 1, "per_segment": val, "total": val}

    n = len(stats)
    dist_mean = mean(s["distance"] for s in stats)
    time_mean = mean(s["duration"] for s in stats)
    sd = _snap(dist_mean, DIST_CANDIDATES, tol=0.05)
    st = _snap(time_mean, TIME_CANDIDATES, tol=0.05)
    if sd and st:
        err_d = abs(sd - dist_mean) / dist_mean
        err_t = abs(st - time_mean) / time_mean
        chosen = ("time", st) if err_t <= err_d else ("distance", sd)
    elif sd:
        chosen = ("distance", sd)
    elif st:
        chosen = ("time", st)
    else:
        return None
    mode, val = chosen
    return {"mode": mode, "n": n, "per_segment": val, "total": n * val}


def fmt_planned(planned):
    """Render a planned dict as a one-line human string."""
    if not planned:
        return None
    m = planned["mode"]; n = planned["n"]; per = planned["per_segment"]; tot = planned["total"]
    if m == "distance":
        if n == 1:
            return f"{per:,} m"
        return f"{n} x {per:,} m  =  {tot:,} m"
    if n == 1:
        return f"{fmt_time(per)} ({per:.0f} s)"
    return f"{n} x {fmt_time(per)}  =  {fmt_time(tot)} total work"


# ---------- content / goal / evaluation ----------

def describe_content(overall, stats, is_continuous=False, split_m=0, planned=None, extras_stats=None):
    avg_dur = mean(i["duration"] for i in stats) if stats else 0
    avg_dist = mean(i["distance"] for i in stats) if stats else 0
    if is_continuous:
        structure = (f"Continuous piece, sliced into {overall['n_intervals']} virtual {split_m}m splits "
                     f"(~{avg_dur:.0f}s each)")
    else:
        structure = f"{overall['n_intervals']} main segments x ~{avg_dur:.0f}s (~{avg_dist:.0f} m each)"

    lines = [f"Structure        : {structure}"]
    planned_str = fmt_planned(planned) if planned else None
    if planned_str:
        lines.append(f"Planned (set)    : {planned_str}")
        if planned["mode"] == "distance":
            delta = overall["total_distance"] - planned["total"]
            sign = "+" if delta >= 0 else ""
            lines.append(f"Actual main set  : {overall['total_distance']:.0f} m   ({sign}{delta:.0f} m vs planned)")
            lines.append(f"Total work time  : {fmt_time(overall['total_time'])}")
        else:
            delta_t = overall["total_time"] - planned["total"]
            sign = "+" if delta_t >= 0 else ""
            lines.append(f"Actual work time : {fmt_time(overall['total_time'])}   ({sign}{delta_t:.0f}s vs planned)")
            lines.append(f"Main-set distance: {overall['total_distance']:.0f} m   (pace-dependent, not a target)")
    else:
        lines.append(f"Total work time  : {fmt_time(overall['total_time'])}  ({overall['total_time']:.1f} s)")
        lines.append(f"Total distance   : {overall['total_distance']:.0f} m")

    lines += [
        f"Average pace     : {fmt_pace(overall['avg_pace'])} /500m",
        f"Average power    : {overall['avg_watts']:.0f} W   (peak {overall['max_watts']:.0f} W)",
        f"Average stroke   : {overall['avg_sr']:.1f} spm",
        f"Heart rate       : {overall['min_hr']:.0f} -> {overall['max_hr']:.0f} bpm (avg {overall['avg_hr']:.0f})",
    ]

    if extras_stats:
        extras_dist = sum(e["distance"] for e in extras_stats)
        extras_time = sum(e["duration"] for e in extras_stats)
        lines.append(
            f"Extras (warmup/coast, not in main): {len(extras_stats)} segment(s), "
            f"{extras_dist:.0f} m / {fmt_time(extras_time)}  -- excluded from averages above"
        )
    return lines


def infer_goal(overall, stats, is_continuous=False, split_m=0):
    n = overall["n_intervals"]
    avg_dur = mean(i["duration"] for i in stats)
    avg_pace = overall["avg_pace"]
    max_hr = overall["max_hr"]
    avg_hr = overall["avg_hr"]
    total_dist = overall["total_distance"]
    bullets = []

    if is_continuous:
        if total_dist >= 5000:
            bullets.append(
                f"Single continuous piece, {total_dist:.0f} m in {fmt_time(overall['total_time'])} "
                f"-- long aerobic / threshold steady state (analyzed as {n} virtual {split_m}m splits)"
            )
        else:
            bullets.append(
                f"Single continuous piece, {total_dist:.0f} m in {fmt_time(overall['total_time'])} "
                f"-- tempo / test piece (analyzed as {n} virtual {split_m}m splits)"
            )
    elif n >= 6 and 30 <= avg_dur <= 120:
        bullets.append(f"Format looks like short intervals ({n} x ~{avg_dur:.0f}s) -- aerobic capacity / VO2 work")
    elif n >= 3 and 120 < avg_dur <= 300:
        bullets.append(f"Format looks like medium intervals ({n} x ~{avg_dur:.0f}s) -- threshold / lactate tolerance")
    elif n <= 2 and avg_dur > 300:
        bullets.append("Single steady-state piece -- aerobic base / endurance")
    else:
        bullets.append(f"Format: {n} segments, average {avg_dur:.0f}s each")

    # Intensity classification uses AVG HR (peak HR is one spike, not the workout).
    est_hrmax = 190
    if avg_hr > 0:
        pct = avg_hr / est_hrmax * 100
        if pct >= 88:
            zone = "anaerobic / VO2max"
        elif pct >= 82:
            zone = "threshold (Z4)"
        elif pct >= 75:
            zone = "tempo (Z3)"
        elif pct >= 65:
            zone = "steady aerobic (Z2 / UT1)"
        else:
            zone = "easy aerobic (Z1 / UT2)"
        bullets.append(
            f"Intensity by AVG HR: {avg_hr:.0f} bpm (~{pct:.0f}% of estimated HRmax 190) -- {zone}"
            f"   |   peak HR {max_hr:.0f} bpm"
        )

    bullets.append(f"Sustained pace ~{fmt_pace(avg_pace)} /500m at ~{overall['avg_watts']:.0f} W, "
                   f"avg stroke rate {overall['avg_sr']:.1f} spm")
    return bullets


def evaluate(overall, stats, is_continuous=False):
    notes = []
    score = 0

    pace_cv = overall["pace_cv"]
    if pace_cv == 0:
        notes.append("Pacing: single segment -- no inter-segment variation to score")
        score += 18
    elif pace_cv < 3:
        notes.append(f"Pacing: EXCELLENT consistency (CV {pace_cv:.1f}%)"); score += 25
    elif pace_cv < 6:
        notes.append(f"Pacing: GOOD consistency (CV {pace_cv:.1f}%) -- minor drift"); score += 20
    elif pace_cv < 10:
        notes.append(f"Pacing: FAIR consistency (CV {pace_cv:.1f}%) -- noticeable variation"); score += 13
    else:
        notes.append(f"Pacing: VARIABLE (CV {pace_cv:.1f}%) -- work on holding a steadier split"); score += 7

    w_cv = overall["watts_cv"]
    if w_cv == 0:
        notes.append("Power: single segment -- no inter-segment variation to score"); score += 18
    elif w_cv < 5:
        notes.append(f"Power: EXCELLENT consistency (CV {w_cv:.1f}%) -- evenly applied"); score += 25
    elif w_cv < 10:
        notes.append(f"Power: GOOD (CV {w_cv:.1f}%)"); score += 20
    else:
        notes.append(f"Power: VARIABLE (CV {w_cv:.1f}%) -- watch for fatigue or pacing dropoff"); score += 10

    # Cardiac drift: for continuous pieces, skip the first split (HR is ramping
    # from rest) and compare the middle to the end instead of first to last.
    if len(stats) >= 4:
        if is_continuous:
            half = len(stats) // 2
            ref_hr = mean([s["avg_hr"] for s in stats[1:half] if s["avg_hr"] > 0]) if half > 1 else stats[0]["avg_hr"]
            end_hr = mean([s["avg_hr"] for s in stats[half:] if s["avg_hr"] > 0])
            drift = end_hr - ref_hr
            label = "first-half-steady -> second-half avg HR"
        else:
            ref_hr = stats[0]["avg_hr"]
            end_hr = stats[-1]["avg_hr"]
            drift = end_hr - ref_hr
            label = "interval #1 -> last interval avg HR"
        if ref_hr > 0 and end_hr > 0:
            if drift < 5:
                notes.append(f"Cardiac drift: LOW ({drift:+.0f} bpm, {label}) -- strong aerobic signal"); score += 25
            elif drift < 15:
                notes.append(f"Cardiac drift: MODERATE ({drift:+.0f} bpm, {label}) -- normal aerobic response"); score += 18
            else:
                notes.append(f"Cardiac drift: HIGH ({drift:+.0f} bpm, {label}) -- fatigue, dehydration, or pace above threshold"); score += 10

    if overall["max_hr"] >= 160:
        notes.append(f"Effort: pushed into upper aerobic / anaerobic zone (peak {overall['max_hr']:.0f} bpm)"); score += 25
    elif overall["max_hr"] >= 140:
        notes.append(f"Effort: solid aerobic zone (peak {overall['max_hr']:.0f} bpm)"); score += 18
    else:
        notes.append(f"Effort: easy zone (peak {overall['max_hr']:.0f} bpm)"); score += 12

    if score >= 90:
        grade = "A -- excellent execution"
    elif score >= 75:
        grade = "B -- solid workout"
    elif score >= 60:
        grade = "C -- room to improve pacing or power consistency"
    else:
        grade = "D -- focus on holding steadier splits"
    notes.append(f"Overall grade: {grade}   (score {score}/100)")
    return notes


# ---------- critical coaching advice ----------

def coaching_advice(overall, stats, is_continuous=False, split_m=0):
    """Return (criticisms, actions) -- blunt, data-grounded coaching feedback.

    For interval workouts, judge inter-interval consistency.
    For a single continuous piece, judge negative/positive split, drift, and
    consistency across the virtual distance splits.
    """
    criticisms = []
    actions = []

    if len(stats) < 2:
        criticisms.append(
            "Workout too short or single-segment without enough distance to split -- "
            "no sub-piece analysis possible."
        )
        return criticisms, actions

    paces = [s["avg_pace"] for s in stats]
    pace_first, pace_last = paces[0], paces[-1]
    pace_median = sorted(paces)[len(paces) // 2]
    pace_avg = overall["avg_pace"]
    ws = [s["avg_watts"] for s in stats]
    hrs = [s["avg_hr"] for s in stats]
    n = len(stats)
    unit = f"{split_m}m split" if is_continuous else "interval"
    units = f"{split_m}m splits" if is_continuous else "intervals"

    # ----- positive/negative split (first half avg pace vs second half) -----
    half = n // 2
    first_half_pace = mean(paces[:half]) if half else paces[0]
    second_half_pace = mean(paces[half:]) if half else paces[-1]
    split_delta = second_half_pace - first_half_pace  # +ve = slower 2nd half = positive split (bad)

    if is_continuous:
        if split_delta > 3:
            criticisms.append(
                f"POSITIVE SPLIT: first half averaged {fmt_pace(first_half_pace)} /500m, "
                f"second half {fmt_pace(second_half_pace)} /500m -- you slowed by {split_delta:.1f}s. "
                f"For a steady-state piece this means the opener was too hot, not that the body 'gave up'."
            )
        elif split_delta < -3:
            criticisms.append(
                f"Good negative split ({fmt_pace(first_half_pace)} -> {fmt_pace(second_half_pace)}, "
                f"{-split_delta:.1f}s faster in the second half). Strong pacing discipline."
            )

    # ----- over-paced opener -----
    if pace_first > 0 and pace_median - pace_first >= 3:
        gap = pace_median - pace_first
        criticisms.append(
            f"OVER-PACED OPENER: first {unit} ran {fmt_pace(pace_first)} /500m, "
            f"{gap:.1f}s faster than the median {fmt_pace(pace_median)}. "
            f"Classic positive-split error -- you spent a reserve you could not pay back."
        )

    # ----- fade (last vs first) for true intervals; skip if it's just first-split warmup in continuous -----
    if not is_continuous and pace_first > 0 and pace_last - pace_first >= 3:
        fade = pace_last - pace_first
        criticisms.append(
            f"PACE FADE: final interval {fmt_pace(pace_last)} vs opening {fmt_pace(pace_first)} = "
            f"+{fade:.1f}s/500m drift ({fade / pace_first * 100:.0f}% slower)."
        )

    # ----- power decay (linear regression) -----
    total_loss_pct = 0.0
    slope = 0.0
    if n >= 3 and ws[0] > 0:
        xs = list(range(n))
        mx, my = sum(xs) / n, sum(ws) / n
        den = sum((x - mx) ** 2 for x in xs)
        slope = sum((xs[i] - mx) * (ws[i] - my) for i in range(n)) / den if den else 0
        total_loss_pct = -slope * (n - 1) / ws[0] * 100
        if total_loss_pct >= 10:
            criticisms.append(
                f"POWER DECAY: avg watts fell from {ws[0]:.0f} W ({unit} #1) to {ws[-1]:.0f} W "
                f"({unit} #{n}) -- {total_loss_pct:.0f}% loss, ~{-slope:.1f} W per {unit}. "
                f"Aerobic blowout, not minor fatigue."
            )
        elif total_loss_pct >= 5:
            criticisms.append(
                f"Mild power decay ({total_loss_pct:.0f}% from first to last {unit}). "
                f"Tolerable but flatten it -- target a band, not a downhill slope."
            )

    # ----- HR drift -----
    # For continuous pieces some drift is normal as HR ramps to steady state.
    # Compare second-half avg HR to first-half avg HR (excluding very first split where HR may still be climbing).
    if n >= 4:
        fh_hr = mean(hrs[1:half]) if half > 1 else hrs[0]
        sh_hr = mean(hrs[half:])
        drift = sh_hr - fh_hr
        if is_continuous:
            if drift > 15:
                criticisms.append(
                    f"HIGH cardiac drift: HR rose {drift:.0f} bpm from first to second half "
                    f"({fh_hr:.0f} -> {sh_hr:.0f}). Suggests the pace was above aerobic threshold "
                    f"or fueling/hydration was off."
                )
            elif drift > 8:
                criticisms.append(
                    f"Moderate cardiac drift (+{drift:.0f} bpm 1st half -> 2nd half). "
                    f"Expected for a hard aerobic piece; watch it stays under +10 next time."
                )

    # ----- cold start (intervals only) -----
    if not is_continuous:
        first_hr = hrs[0]
        rest_hr = mean(hrs[1:]) if len(hrs) > 1 else 0
        if first_hr > 0 and rest_hr > 0 and rest_hr - first_hr >= 15:
            criticisms.append(
                f"UNDER-WARMED START: interval #1 avg HR was {first_hr:.0f} bpm vs {rest_hr:.0f} bpm "
                f"for the rest -- a {rest_hr - first_hr:.0f} bpm gap means you weren't aerobically ready."
            )

    # ----- pacing CV -----
    cv_target = 2.0 if is_continuous else 3.0
    if overall["pace_cv"] >= cv_target + 2:
        criticisms.append(
            f"Pacing CV {overall['pace_cv']:.1f}% is loose for {'a steady-state piece' if is_continuous else 'this interval set'}. "
            f"Target <{cv_target:.0f}%. Lock the split on the PM5 and refuse to chase a fast opener."
        )

    # ----- stroke rate sanity -----
    sr = overall["avg_sr"]
    if is_continuous:
        # For long aerobic pieces SR 18-22 is typical UT2/UT1; up to 24-26 for tempo.
        if sr and sr < 17:
            criticisms.append(
                f"Stroke rate {sr:.1f} spm is low even for steady state. Consider 18-22 spm "
                f"for UT1/UT2 work -- too low compromises drive length and posture."
            )
        elif sr and sr > 26 and overall["avg_watts"] < 200:
            criticisms.append(
                f"Stroke rate {sr:.1f} spm is high but power averages only {overall['avg_watts']:.0f} W. "
                f"You're 'spinning'. Lower rate, push harder per stroke."
            )
    else:
        if sr and sr < 24 and overall["max_hr"] >= 160:
            criticisms.append(
                f"Stroke rate {sr:.1f} spm is low for the intensity reached (peak HR {overall['max_hr']:.0f}). "
                f"Rate up to ~28 to match the effort."
            )

    if not criticisms:
        criticisms.append("No major flaws detected. Pacing, power and HR all stayed within sensible bands.")

    # ---------- actions ----------
    target_open = max(pace_median, pace_avg)
    actions.append(f"Open {unit} #1 at {fmt_pace(target_open)} /500m or slower -- not the {fmt_pace(pace_first)} you did.")
    actions.append(f"Hold every {unit} within +/- 2 sec of {fmt_pace(pace_avg)} /500m.")

    if is_continuous and split_delta > 3:
        target_first_half = pace_avg + 1
        target_second_half = pace_avg - 1
        actions.append(
            f"Aim for a slight negative split: first half ~{fmt_pace(target_first_half)} /500m, "
            f"second half ~{fmt_pace(target_second_half)} /500m."
        )

    if not is_continuous:
        first_hr = hrs[0]
        rest_hr = mean(hrs[1:]) if len(hrs) > 1 else 0
        if rest_hr - first_hr >= 10:
            actions.append("Warm up 8-10 min easy until HR reaches ~120 bpm BEFORE piece #1 starts.")
        if total_loss_pct >= 10 and ws:
            suggested = ws[0] - (ws[0] - ws[-1]) / 2
            actions.append(f"Cap opener power at ~{suggested:.0f} W. You proved you cannot pay {ws[0]:.0f} W back.")

    progression = "increase distance by ~10%" if is_continuous else f"same set at {overall['avg_watts'] * 1.03:.0f} W avg (+3%)"
    actions.append(f"Once the above is clean, next progression: {progression}, same rate, same shape.")
    return criticisms, actions


# ---------- ASCII charts ----------

def ascii_chart(series, title, width=64, height=10, fmt="{:.0f}"):
    series = [v for v in series if v is not None]
    if not series:
        print(f"\n{title}: no data")
        return
    vmin, vmax = min(series), max(series)
    if vmax == vmin:
        vmax = vmin + 1
    n = len(series)
    buckets = []
    for i in range(width):
        a = int(i * n / width)
        b = max(a + 1, int((i + 1) * n / width))
        chunk = series[a:b]
        buckets.append(mean(chunk) if chunk else vmin)
    grid = [[" "] * width for _ in range(height)]
    for x, v in enumerate(buckets):
        y_norm = (v - vmin) / (vmax - vmin)
        y = height - 1 - int(round(y_norm * (height - 1)))
        y = max(0, min(height - 1, y))
        grid[y][x] = "●"
    print(f"\n{title}")
    for y, row in enumerate(grid):
        v = vmax - y * (vmax - vmin) / (height - 1)
        print(f"  {fmt.format(v):>6} │{''.join(row)}")
    print(f"  {'':>6} └" + "─" * width)


def interval_bars(stats, attr, label, pace=False):
    print(f"\n{label}:")
    vals = [i[attr] for i in stats]
    vmax = max(vals) if vals else 1
    for idx, v in enumerate(vals, 1):
        bar = "█" * (int(v / vmax * 40) if vmax > 0 else 0)
        shown = fmt_pace(v) if pace else f"{v:.0f}"
        print(f"  #{idx:>2}  {shown:>6}  {bar}")


# ---------- LLM analysis (OpenAI-compatible chat completions) ----------

LLM_SYSTEM_PROMPT = """You are a seasoned rowing / Concept2 erg coach. The user will paste structured workout data from a single session, optionally preceded by a "USER INTENT" line describing what they were trying to do.

Your output MUST be valid Markdown with exactly these four headings, in this order:

## Workout Goal
If a USER INTENT was provided, restate it in your own words and judge whether the executed session matched it (planned distance / structure / target pace / zone). If no intent was provided, infer the most likely goal from the data. 2-4 sentences.

## Execution Evaluation
Grade pacing consistency, power application, HR response, and stroke rate appropriateness. CITE the actual numbers from the data (CV, peak HR, watts, etc). If a USER INTENT was given, score the session against THAT target (e.g. "you said UT2 ~2:20 pace but ran 2:10 -- too hard for UT2"). End with a single letter grade A/B/C/D and a one-line justification.

## Critical Issues
Bullet list. Be blunt and specific. Quote the exact numbers that prove the issue. Aim for 2-5 bullets. When a USER INTENT is given, flag every place where execution deviated from the stated plan. If genuinely no issues, say so in one line and stop -- do not invent problems.

## Action Items
Numbered list. Each item is a concrete numeric prescription for the next session (target pace, target watts, warmup HR, stroke-rate band, etc). If a USER INTENT was given, anchor recommendations to that intent. No vague "be consistent" -- give numbers.

Tone: experienced coach who has seen this mistake a thousand times. Direct, no flattery, no hedging. All output in English."""


def format_workout_for_llm(overall, stats, is_continuous, split_m, planned=None, extras_stats=None):
    unit = f"{split_m}m split" if is_continuous else "interval"
    units = unit + "s"
    lines = [
        f"WORKOUT MODE: {'continuous piece, auto-split into ' + units if is_continuous else 'multi-interval set'}",
    ]
    if planned:
        lines.append(f"PLANNED (set on PM5): {fmt_planned(planned)}   [mode={planned['mode']}]")
    lines += [
        f"ACTUAL TOTAL TIME: {fmt_time(overall['total_time'])}  ({overall['total_time']:.1f} s)",
        f"ACTUAL TOTAL DISTANCE: {overall['total_distance']:.0f} m",
        f"AVG PACE: {fmt_pace(overall['avg_pace'])} /500m",
        f"AVG POWER: {overall['avg_watts']:.0f} W (peak {overall['max_watts']:.0f} W)",
        f"AVG STROKE RATE: {overall['avg_sr']:.1f} spm",
        f"HR: avg {overall['avg_hr']:.0f}, peak {overall['max_hr']:.0f}, min {overall['min_hr']:.0f} bpm",
        f"PACE CV across {units}: {overall['pace_cv']:.2f}%",
        f"POWER CV across {units}: {overall['watts_cv']:.2f}%",
        f"ESTIMATED HRmax (assumed for zone calc): 190 bpm",
    ]
    if extras_stats:
        extras_dist = sum(e["distance"] for e in extras_stats)
        extras_time = sum(e["duration"] for e in extras_stats)
        lines.append(
            f"EXTRAS (warmup / coast, EXCLUDED from above): {len(extras_stats)} segment(s), "
            f"{extras_dist:.0f} m, {fmt_time(extras_time)}"
        )
    lines.append("")
    lines.append(f"PER-{unit.upper()} BREAKDOWN (main set only):")
    lines.append(f"  #   time    dist     pace      watts   SR    avgHR  maxHR")
    for i, it in enumerate(stats, 1):
        lines.append(
            f"  {i:<2}  {fmt_time(it['duration']):<6} {it['distance']:>5.0f}m  "
            f"{fmt_pace(it['avg_pace']):<6} /500m  {it['avg_watts']:>4.0f} W  "
            f"{it['avg_sr']:>4.1f}  {it['avg_hr']:>5.0f}  {it['max_hr']:>5.0f}"
        )
    return "\n".join(lines)


def llm_analyze(overall, stats, is_continuous, split_m, intent="", planned=None, extras_stats=None):
    """Call an OpenAI-compatible chat completions endpoint. Returns (text, err)."""
    api_key = os.environ.get("LLM_API_KEY")
    base_url = (os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("LLM_MODEL") or "gpt-4o-mini"

    if not api_key:
        return None, ("LLM_API_KEY not set. Create a .env file next to the script:\n"
                      "  LLM_API_KEY=...\n  LLM_BASE_URL=https://your-endpoint/v1\n  LLM_MODEL=your-model")

    user_content = ""
    if intent.strip():
        user_content += f"USER INTENT: {intent.strip()}\n\n"
    user_content += "Workout data:\n\n" + format_workout_for_llm(
        overall, stats, is_continuous, split_m, planned, extras_stats)
    user_content += "\n\nProduce the analysis."

    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.4,
        "stream": False,
    }).encode("utf-8")

    url = f"{base_url}/chat/completions"
    req = Request(url, data=payload, method="POST", headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    })
    try:
        with urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        return data["choices"][0]["message"]["content"], None
    except HTTPError as e:
        return None, f"HTTP {e.code} from {url}: {e.read().decode('utf-8', 'replace')[:500]}"
    except URLError as e:
        return None, f"Network error to {url}: {e.reason}"
    except TimeoutError as e:
        return None, f"Timeout connecting to {url}: {e}"
    except (KeyError, ValueError) as e:
        return None, f"Unexpected response shape from {url}: {e}"


# ---------- rule-based fallback markdown ----------

def build_rule_based_markdown(overall, stats, is_continuous, split_m):
    goal = infer_goal(overall, stats, is_continuous, split_m)
    ev = evaluate(overall, stats, is_continuous)
    crits, acts = coaching_advice(overall, stats, is_continuous, split_m)
    out = ["## Workout Goal"]
    out += [f"- {x}" for x in goal]
    out += ["", "## Execution Evaluation"]
    out += [f"- {x}" for x in ev]
    out += ["", "## Critical Issues"]
    out += [f"- {x}" for x in crits]
    out += ["", "## Action Items"]
    out += [f"{i+1}. {a}" for i, a in enumerate(acts)]
    return "\n".join(out)


# ---------- minimal Markdown -> HTML ----------

def md_to_html(text):
    lines = text.split("\n")
    out = []
    list_stack = []  # entries: "ul" or "ol"

    def close_lists(target_depth=0):
        while len(list_stack) > target_depth:
            tag = list_stack.pop()
            out.append(f"</{tag}>")

    def inline(s):
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return s

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            close_lists(0)
            continue
        if line.startswith("### "):
            close_lists(0); out.append(f"<h4>{inline(line[4:])}</h4>"); continue
        if line.startswith("## "):
            close_lists(0); out.append(f"<h3>{inline(line[3:])}</h3>"); continue
        if line.startswith("# "):
            close_lists(0); out.append(f"<h2>{inline(line[2:])}</h2>"); continue
        m = re.match(r"^(\s*)[-*]\s+(.*)$", line)
        if m:
            if not list_stack or list_stack[-1] != "ul":
                close_lists(0); out.append("<ul>"); list_stack.append("ul")
            out.append(f"<li>{inline(m.group(2))}</li>")
            continue
        m = re.match(r"^(\s*)\d+\.\s+(.*)$", line)
        if m:
            if not list_stack or list_stack[-1] != "ol":
                close_lists(0); out.append("<ol>"); list_stack.append("ol")
            out.append(f"<li>{inline(m.group(2))}</li>")
            continue
        close_lists(0)
        out.append(f"<p>{inline(line)}</p>")
    close_lists(0)
    return "\n".join(out)


# ---------- HTML / SVG report ----------

def write_html_report(overall, stats, samples, content_lines, analysis_html, out_path, unit_label="interval", intent=""):
    # Build continuous-time series across intervals.
    cum_t = 0.0
    last_t = None
    hr_pts, watts_pts, pace_pts = [], [], []
    for s in samples:
        t = s["t"]
        if last_t is not None and t < last_t - 5:
            cum_t += last_t
        last_t = t
        x = cum_t + t
        if s["hr"] is not None:
            hr_pts.append((x, s["hr"]))
        if s["watts"] is not None and s["watts"] > 20:
            watts_pts.append((x, s["watts"]))
        if s["pace"] is not None and 0 < s["pace"] < 200:
            pace_pts.append((x, s["pace"]))

    def svg_line(points, color, ylabel, w=820, h=220, invert=False):
        if not points:
            return ""
        xs = [p[0] for p in points]; ys = [p[1] for p in points]
        xmin, xmax = min(xs), max(xs); ymin, ymax = min(ys), max(ys)
        if xmax == xmin: xmax = xmin + 1
        if ymax == ymin: ymax = ymin + 1
        def sx(x): return 60 + (x - xmin) / (xmax - xmin) * (w - 80)
        def sy(y):
            n = (y - ymin) / (ymax - ymin)
            if invert: n = 1 - n
            return 30 + (1 - n) * (h - 60)
        poly = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in points)
        # y-axis ticks
        ticks = ""
        for i in range(5):
            yv = ymin + (ymax - ymin) * i / 4
            ypx = sy(yv)
            ticks += f'<line x1="55" y1="{ypx:.1f}" x2="60" y2="{ypx:.1f}" stroke="#666"/>'
            ticks += f'<text x="50" y="{ypx+4:.1f}" font-size="10" text-anchor="end" fill="#555">{yv:.0f}</text>'
        # x-axis ticks (time in seconds)
        xticks = ""
        for i in range(6):
            xv = xmin + (xmax - xmin) * i / 5
            xpx = sx(xv)
            xticks += f'<line x1="{xpx:.1f}" y1="{h-30}" x2="{xpx:.1f}" y2="{h-25}" stroke="#666"/>'
            xticks += f'<text x="{xpx:.1f}" y="{h-12}" font-size="10" text-anchor="middle" fill="#555">{xv:.0f}s</text>'
        return f'''
<svg width="{w}" height="{h}" xmlns="http://www.w3.org/2000/svg" style="background:#fafafa;border:1px solid #ddd;border-radius:4px">
  <text x="10" y="18" font-size="13" font-weight="600" fill="#333">{ylabel}</text>
  <line x1="60" y1="30" x2="60" y2="{h-30}" stroke="#888"/>
  <line x1="60" y1="{h-30}" x2="{w-20}" y2="{h-30}" stroke="#888"/>
  {ticks}{xticks}
  <polyline points="{poly}" fill="none" stroke="{color}" stroke-width="1.5"/>
</svg>'''

    def svg_bars(values, labels, color, ylabel, pace=False, w=820, h=220):
        if not values:
            return ""
        vmax = max(values); vmin = 0 if not pace else min(values) * 0.95
        bw = (w - 80) / len(values)
        bars = ""
        for i, v in enumerate(values):
            norm = (v - vmin) / (vmax - vmin) if vmax > vmin else 0
            bh = norm * (h - 60)
            x = 60 + i * bw
            y = h - 30 - bh
            label_v = fmt_pace(v) if pace else f"{v:.0f}"
            bars += f'<rect x="{x+2:.1f}" y="{y:.1f}" width="{bw-4:.1f}" height="{bh:.1f}" fill="{color}" opacity="0.85"/>'
            bars += f'<text x="{x+bw/2:.1f}" y="{y-3:.1f}" font-size="10" text-anchor="middle" fill="#333">{label_v}</text>'
            bars += f'<text x="{x+bw/2:.1f}" y="{h-15:.1f}" font-size="10" text-anchor="middle" fill="#555">#{labels[i]}</text>'
        return f'''
<svg width="{w}" height="{h}" xmlns="http://www.w3.org/2000/svg" style="background:#fafafa;border:1px solid #ddd;border-radius:4px">
  <text x="10" y="18" font-size="13" font-weight="600" fill="#333">{ylabel}</text>
  <line x1="60" y1="30" x2="60" y2="{h-30}" stroke="#888"/>
  <line x1="60" y1="{h-30}" x2="{w-20}" y2="{h-30}" stroke="#888"/>
  {bars}
</svg>'''

    metrics_html = "".join(
        f'<span class="metric"><b>{lbl}</b> {val}</span>' for lbl, val in [
            ("Time", fmt_time(overall["total_time"])),
            ("Distance", f"{overall['total_distance']:.0f} m"),
            ("Pace/500m", fmt_pace(overall["avg_pace"])),
            ("Avg W", f"{overall['avg_watts']:.0f}"),
            ("Peak W", f"{overall['max_watts']:.0f}"),
            ("Avg HR", f"{overall['avg_hr']:.0f}"),
            ("Peak HR", f"{overall['max_hr']:.0f}"),
            ("Avg SR", f"{overall['avg_sr']:.1f}"),
        ])

    interval_table = "<table><tr><th>#</th><th>Time</th><th>Dist</th><th>Pace</th><th>Watts</th><th>SR</th><th>AvgHR</th><th>MaxHR</th></tr>"
    for i, it in enumerate(stats, 1):
        interval_table += (
            f"<tr><td>{i}</td><td>{fmt_time(it['duration'])}</td><td>{it['distance']:.0f}</td>"
            f"<td>{fmt_pace(it['avg_pace'])}</td><td>{it['avg_watts']:.0f}</td>"
            f"<td>{it['avg_sr']:.1f}</td><td>{it['avg_hr']:.0f}</td><td>{it['max_hr']:.0f}</td></tr>"
        )
    interval_table += "</table>"

    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Concept2 Workout Report</title>
<style>
 body{{font-family:-apple-system,BlinkMacSystemFont,system-ui,sans-serif;max-width:920px;margin:2em auto;padding:0 1.2em;color:#222;line-height:1.5}}
 h1{{border-bottom:2px solid #1a73e8;padding-bottom:.3em}}
 h2{{color:#1a73e8;margin-top:1.6em;font-size:1.15em}}
 pre{{background:#f5f7fa;padding:.9em 1em;border-radius:6px;overflow-x:auto;font-size:13px;line-height:1.55}}
 .metric{{display:inline-block;background:#eef4ff;border-radius:6px;padding:.45em .8em;margin:.25em .25em .25em 0;font-size:13px}}
 .metric b{{color:#1a73e8;margin-right:.3em}}
 .chart{{margin:.7em 0}}
 ul{{line-height:1.7;padding-left:1.3em}}
 table{{border-collapse:collapse;width:100%;font-size:13px;margin:.6em 0}}
 th,td{{border:1px solid #e0e0e0;padding:.4em .6em;text-align:right}}
 th{{background:#f5f7fa;text-align:center}}
 td:first-child,th:first-child{{text-align:center}}
 .critique{{background:#fff4f4;border-left:4px solid #d32f2f;padding:.8em 1em;border-radius:4px;margin:.6em 0}}
 .action{{background:#f1f8e9;border-left:4px solid #558b2f;padding:.8em 1em;border-radius:4px;margin:.6em 0}}
 .critique strong,.action strong{{display:block;margin-bottom:.3em}}
 .analysis{{background:#fafbff;border-left:4px solid #1a73e8;padding:.4em 1.1em 1em 1.1em;border-radius:4px;margin:.6em 0}}
 .analysis h3{{color:#1a73e8;font-size:1.05em;margin:.9em 0 .3em 0}}
 .analysis h4{{color:#444;font-size:.95em;margin:.7em 0 .25em 0}}
 .analysis code{{background:#eef1f5;padding:0 .25em;border-radius:3px;font-size:.9em}}
 .intent{{background:#fff8e1;border-left:4px solid #f9a825;padding:.6em 1em;border-radius:4px;margin:.8em 0;font-size:14px}}
 .intent strong{{color:#a96f00;margin-right:.4em}}
</style></head>
<body>
<h1>Concept2 Workout Report</h1>
<div>{metrics_html}</div>
{f'<div class="intent"><strong>Your stated intent for this session:</strong><br>{intent}</div>' if intent else ''}

<h2>1. Workout Content</h2>
<pre>{chr(10).join(content_lines)}</pre>
{interval_table}

<h2>2. Analysis</h2>
<div class="analysis">{analysis_html}</div>

<h2>3. Heart Rate over Time</h2>
<div class="chart">{svg_line(hr_pts, "#d32f2f", "Heart rate (bpm)")}</div>

<h2>4. Pace over Time (lower is faster)</h2>
<div class="chart">{svg_line(pace_pts, "#1976d2", "Pace (sec / 500m)")}</div>

<h2>5. Power over Time</h2>
<div class="chart">{svg_line(watts_pts, "#388e3c", "Power (W)")}</div>

<h2>6. Per-{unit_label.capitalize()} Average Power</h2>
<div class="chart">{svg_bars([i["avg_watts"] for i in stats], [str(i+1) for i in range(len(stats))], "#388e3c", f"Avg Watts per {unit_label}")}</div>

<h2>7. Per-{unit_label.capitalize()} Average Pace</h2>
<div class="chart">{svg_bars([i["avg_pace"] for i in stats], [str(i+1) for i in range(len(stats))], "#1976d2", f"Avg pace (sec/500m) per {unit_label}", pace=True)}</div>

<h2>8. Per-{unit_label.capitalize()} Average HR</h2>
<div class="chart">{svg_bars([i["avg_hr"] for i in stats], [str(i+1) for i in range(len(stats))], "#d32f2f", f"Avg HR per {unit_label}")}</div>
</body></html>
"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)


# ---------- main ----------

def parse_args():
    p = argparse.ArgumentParser(
        description="Concept2 workout analyzer with LLM coaching.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("csv_path", nargs="?", help="Path to Concept2 CSV (default: newest in this directory)")
    p.add_argument("-i", "--intent", default="",
                   help="What you were trying to do this session "
                        '(e.g. "UT2 30min steady around 2:15", "10x1min VO2 at 1:40", "2k TT")')
    p.add_argument("--no-prompt", action="store_true",
                   help="Don't ask interactively for intent if --intent is not given")
    return p.parse_args()


def get_intent(args):
    if args.intent:
        return args.intent.strip()
    if args.no_prompt or not sys.stdin.isatty():
        return ""
    print("\nWhat were you trying to do this session?")
    print("  (Enter to skip, or e.g. \"UT2 30min steady at 2:15\", \"2k TT\", \"10x1' VO2 at 1:40\")")
    try:
        line = input("  > ").strip()
    except EOFError:
        line = ""
    return line


def main():
    args = parse_args()
    csv_path = args.csv_path or find_csv()
    intent = get_intent(args)

    print(f"Reading: {os.path.basename(csv_path)}")
    samples = read_csv(csv_path)
    intervals = detect_intervals(samples)
    intervals, is_continuous, split_m = split_continuous(intervals)
    all_stats = [interval_stats(seg) for seg in intervals]

    # Separate the main set from warmup / cool-down extras. For a continuous
    # piece the virtual splits are equal by construction, so no extras.
    if is_continuous:
        main_idx, extra_idx = list(range(len(all_stats))), []
    else:
        main_idx, extra_idx = detect_main_set(all_stats)
    stats = [all_stats[i] for i in main_idx]
    extras_stats = [all_stats[i] for i in extra_idx]
    overall = overall_stats(stats)
    planned = infer_planned(stats, is_continuous)
    unit_label = f"{split_m}m split" if is_continuous else "interval"

    print()
    print("=" * 72)
    print("                     CONCEPT2 WORKOUT REPORT")
    print("=" * 72)

    print("\n[1] WORKOUT CONTENT")
    print("-" * 72)
    content_lines = describe_content(overall, stats, is_continuous, split_m, planned, extras_stats)
    for line in content_lines:
        print(f"  {line}")

    table_title = f"Per-{unit_label} breakdown:"
    print(f"\n  {table_title}")
    print(f"  {'#':>2}  {'Time':>5}  {'Dist':>5}  {'Pace':>5}  {'Watts':>5}  {'SR':>4}  {'AvgHR':>5}  {'MaxHR':>5}")
    for i, it in enumerate(stats, 1):
        print(f"  {i:>2}  {fmt_time(it['duration']):>5}  {it['distance']:>5.0f}  "
              f"{fmt_pace(it['avg_pace']):>5}  {it['avg_watts']:>5.0f}  "
              f"{it['avg_sr']:>4.1f}  {it['avg_hr']:>5.0f}  {it['max_hr']:>5.0f}")

    print("\n[2] LLM ANALYSIS")
    print("-" * 72)
    model = os.environ.get("LLM_MODEL") or "gpt-4o-mini"
    base = (os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    print(f"  Model: {model}    Endpoint: {base}")
    if intent:
        print(f"  Your stated intent: {intent}")
    print("  Calling LLM ...")
    llm_text, err = llm_analyze(overall, stats, is_continuous, split_m, intent, planned, extras_stats)
    if err:
        print(f"\n  LLM unavailable: {err}")
        print("  Falling back to local rule-based analysis.\n")
        llm_text = build_rule_based_markdown(overall, stats, is_continuous, split_m)
        if intent:
            llm_text = f"**Your stated intent:** {intent}\n\n" + llm_text
        print(llm_text)
    else:
        for line in llm_text.split("\n"):
            print(f"  {line}")
    analysis_html = md_to_html(llm_text)

    print("\n[3] VISUALIZATION (ASCII)")
    print("-" * 72)
    all_hr = [s["hr"] for s in samples if s["hr"] is not None]
    all_pace = [s["pace"] for s in samples if s["pace"] is not None and 0 < s["pace"] < 300]
    all_watts = [s["watts"] for s in samples if s["watts"] is not None and s["watts"] > 20]
    ascii_chart(all_hr, "Heart Rate (bpm) over workout")
    ascii_chart(all_pace, "Pace (sec/500m) over workout  -- lower line = faster")
    ascii_chart(all_watts, "Power (W) over workout")
    interval_bars(stats, "avg_pace", f"Per-{unit_label} avg pace (sec/500m)", pace=True)
    interval_bars(stats, "avg_watts", f"Per-{unit_label} avg power (W)")
    interval_bars(stats, "avg_hr", f"Per-{unit_label} avg HR (bpm)")

    out = os.path.join(HERE, "workout_report.html")
    write_html_report(overall, stats, samples, content_lines, analysis_html, out, unit_label, intent)
    print(f"\n[4] HTML report written to: {out}")
    print("    Open it in a browser for SVG charts.")
    print()


if __name__ == "__main__":
    main()
