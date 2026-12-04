#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one snapshot of Roblox games (JSON: snapshot_date + games, each with
visits, favorites, avg_session_min, days_since_release and 14 daily visit
counts) and writes a ranked shortlist of at most 10 eligible game ids
(visits < 25,000) most likely to reach 100,000 visits within 30 days.

Grader convention: read /input/<id>.in, write /output/<id>.out (same id).
Local testing: read stdin / write stdout when /input does not exist.
Standard library only, no network, fully deterministic.
"""

import json
import math
import os
import sys

ELIGIBLE_MAX = 25000
TARGET = 100000
MAX_PICKS = 10
DAYS_AHEAD = 30

# --- tuned constants (fitted on the 12 public practice snapshots) ---
GROW_DAYS = 14        # growth is projected for this many days, then flat
SPIKE_MULT = 4.0      # a day above this x the nonzero median is spike-cleaned
SHRINK_K = 4.0        # Bayesian shrinkage of the log-linear slope by leverage
R_MIN = -0.05         # clamp on daily log-growth
R_MAX = 0.30
W_FAV = 6.0           # retention: favorites share above the 0.045 baseline
W_SESS = 0.5          # retention: session length above the 13 min baseline
LOG_A = 2.5           # score -> breakout probability (logistic on log score)
LOG_B = -0.26
EV_K = 5.0            # evidence discount for games with few history days
DRIFT_MID = 0.93      # platform-drift cliff for "nothing breaks out" weeks
DRIFT_SCALE = 0.02


def _fit(xs, ys):
    """Least-squares log-linear fit; returns (intercept, slope, sxx)."""
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return my, 0.0, 0.0
    r = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - r * mx, r, sxx


def game_score(game):
    """Score one game: projected 30-day visits / visits still needed,
    adjusted for staying power. Higher is likelier to break out."""
    daily = game.get("daily_visits") or []
    visits = game.get("visits") or 0
    need = TARGET - visits
    if need <= 0 or not daily:
        return 0.0, 0
    last_idx = len(daily) - 1
    nz = sum(1 for x in daily if x > 0)
    favr = (game.get("favorites") or 0) / visits if visits else 0.0
    sess = game.get("avg_session_min") or 0.0

    # Spike cleaning: one huge day is a viral blip, not a trend. Replace any
    # day above SPIKE_MULT x the nonzero median with that median.
    nzvals = [x for x in daily if x > 0]
    med = sorted(nzvals)[len(nzvals) // 2] if nzvals else 0
    clean = [med if (x > 0 and med > 0 and x > SPIKE_MULT * med) else x
             for x in daily]

    # Log-linear slope of daily visits, full series and recent 7 days.
    # The conservative slope (the smaller of the two) punishes games whose
    # growth already faded; shrinkage by fit leverage makes 2-point slopes
    # from brand-new launches nearly worthless.
    xs = [i for i, x in enumerate(clean) if x > 0]
    ys = [math.log(x) for x in clean if x > 0]
    if len(xs) >= 2:
        _a, r_full, sxx = _fit(xs, ys)
    else:
        r_full, sxx = 0.0, 0.0
    r_recent = r_full
    if len(xs) >= 3:
        _a2, r_recent, _s = _fit(xs[-7:], ys[-7:])
    r_raw = min(r_full, r_recent)
    r = r_raw * sxx / (sxx + SHRINK_K) if sxx > 0 else 0.0
    r = max(R_MIN, min(R_MAX, r))
    if xs:
        mx = sum(xs) / len(xs)
        my = sum(ys) / len(ys)
        level = math.exp(my + r * (last_idx - mx))
    else:
        level = 0.0

    # Projected visits over the next 30 days: grow at r for GROW_DAYS,
    # then flat at the level reached.
    gain = 0.0
    for t in range(1, DAYS_AHEAD + 1):
        gain += level * math.exp(r * min(t, GROW_DAYS))
    feas = gain / need

    # Staying power: favorites share and session length, noisily visible.
    retain = 1.0 + W_FAV * (favr - 0.045) + W_SESS * (sess - 13.0) / 10.0
    retain = max(0.7, min(1.5, retain))
    score = feas * retain

    # Fade check: if the last 3 days collapsed vs the 3 before them, the
    # spike's tail is decaying, not a launch. Discount hard.
    if len(nzvals) >= 6:
        last3 = sum(nzvals[-3:]) / 3.0
        prior3 = sum(nzvals[-6:-3]) / 3.0
        if prior3 > 0:
            fade = last3 / prior3
            if fade < 0.7:
                score *= max(0.25, fade)
    # End-decay check: last 3 days strictly falling off a cliff (a launch
    # burst that already peaked and is halving day by day). A genuine
    # grower can dip, but it does not halve three days running.
    if len(nzvals) >= 5:
        tail = nzvals[-3:]
        peak = max(nzvals[-7:])
        if tail[0] > tail[1] > tail[2] and peak > 0 and tail[2] < 0.5 * peak:
            score *= 0.25
    return score, nz


def breakout_prob(score, nz):
    """Calibrated breakout probability: logistic on log score, discounted
    for games with few days of history."""
    if score <= 0:
        return 0.0
    logit = LOG_A * math.log(score) + LOG_B
    p = 1.0 / (1.0 + math.exp(-logit))
    ev = nz / (nz + EV_K) if nz > 0 else 0.0
    return p * (0.35 + 0.65 * ev)


def platform_drift(games):
    """Whole-platform drift from established games only (visits >= 25,000):
    total daily visits of the last 3 days over the first 3. Viral weeks
    drift up, quiet weeks drift down, no-breakout weeks weakest."""
    est = [g for g in games if (g.get("visits") or 0) >= ELIGIBLE_MAX]
    if not est:
        return 1.0
    last3 = sum(sum((g.get("daily_visits") or [])[-3:]) for g in est)
    first3 = sum(sum((g.get("daily_visits") or [])[:3]) for g in est)
    return last3 / first3 if first3 else 1.0


def rank_snapshot(snapshot):
    """Return the ranked pick list for one snapshot."""
    games = snapshot.get("games") or []
    drift = platform_drift(games)
    scored = []
    for game in games:
        if (game.get("visits") or 0) >= ELIGIBLE_MAX:
            continue
        score, nz = game_score(game)
        p = breakout_prob(score, nz)
        scored.append((p, score, str(game.get("id"))))
    # Likeliest first; id tiebreak keeps the order deterministic.
    scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
    expected = sum(p for p, _s, _i in scored)

    # P(this is a week where nothing breaks out), from platform drift.
    q_none = 1.0 / (1.0 + math.exp((drift - DRIFT_MID) / DRIFT_SCALE))
    # Expected breakout count: the calibrated sum, but a strong platform
    # drift means a viral week (11-18 breakouts), where the DCG denominator
    # is capped at 10 and extra picks are free.
    t_prior = 16.0 / (1.0 + math.exp(-(drift - 1.17) / 0.045))
    t_hat = min(10.0, max(expected, t_prior))

    # DCG weights: a pick at rank i earns 1/log2(i+1) if it breaks out.
    w = [1.0 / math.log2(i + 2) for i in range(MAX_PICKS)]
    # Greedy list length: keep adding the next pick while the expected
    # score of the list grows. An empty list wins when q_none is high.
    best_k, best_ev = 0, q_none
    for k in range(1, min(MAX_PICKS, len(scored)) + 1):
        num = sum(scored[i][0] * w[i] for i in range(k))
        den_n = max(k, int(round(t_hat)))
        den = sum(w[:den_n]) if den_n >= 1 else 1.0
        ev = (1.0 - q_none) * (num / den)
        if ev > best_ev:
            best_ev, best_k = ev, k
    return [gid for _p, _s, gid in scored[:best_k]]


def _find_input():
    """Locate the single .in file under /input (grader) or return None."""
    in_dir = os.environ.get("RADAR_INPUT_DIR", "/input")
    try:
        names = sorted(n for n in os.listdir(in_dir) if n.endswith(".in"))
    except OSError:
        return None, None
    if not names:
        return None, None
    return in_dir, names[0]


def main():
    in_dir, in_name = _find_input()
    if in_name is None:
        # Local-testing fallback: snapshot on stdin, answer on stdout.
        snapshot = json.load(sys.stdin)
        picks = rank_snapshot(snapshot)
        sys.stdout.write(json.dumps({"ranked": picks}) + "\n")
        return
    in_path = os.path.join(in_dir, in_name)
    with open(in_path, "r", encoding="utf-8") as fh:
        snapshot = json.load(fh)
    picks = rank_snapshot(snapshot)
    out_dir = os.environ.get("RADAR_OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    out_name = in_name[:-3] + ".out"
    with open(os.path.join(out_dir, out_name), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ranked": picks}) + "\n")


if __name__ == "__main__":
    main()
