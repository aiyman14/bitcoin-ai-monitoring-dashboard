"""Walk-forward backtest of the pattern matcher.

Answers one question: at a past date, did the ten most similar completed windows
say anything about the return that actually followed, beyond what ten random
past windows would have said?

The scorer here is the same cosine distance over the same rolling z-scored
features as ``ml/pattern.py``. The rolling z-score only looks backward, so
normalizing the whole history once and slicing it at each evaluation date gives
the same numbers the live matcher would have produced on that date. A parity
test in ``ml/tests/test_backtest.py`` checks that claim against
``find_similar_windows`` on a truncated frame.

Usage:
    python ml/backtest.py --window 24h
    python ml/backtest.py --window all --step-hours 24 --draws 200
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

if __package__ in {None, ""}:
    current_dir = Path(__file__).resolve().parent
    sys.path = [path for path in sys.path if Path(path or ".").resolve() != current_dir]
    sys.path.insert(0, str(current_dir.parent))
    __package__ = "ml"

# Imported after the path fix: subprocess pulls in the stdlib ``signal`` module,
# which must not resolve to ``ml/signal.py`` when this file runs as a script.
import subprocess  # noqa: E402

import numpy as np
import pandas as pd

from .assets import AssetConfig, enabled_assets
from .features import FEATURE_COLUMNS, build_features
from .pattern import (
    DEFAULT_ZSCORE_HOURS,
    PATTERN_HORIZONS,
    _hours_to_rows,
    _infer_row_interval_hours,
    _iso,
    _rolling_zscore,
)
from .refresh import PATTERN_WINDOWS

DEFAULT_K = 10
DEFAULT_STEP_HOURS = 24
DEFAULT_DRAWS = 200
DEFAULT_MIN_HISTORY_DAYS = 730
BOOTSTRAP_REPS = 1000


def prepare_normalized(source_frame: pd.DataFrame, zscore_rows: int) -> pd.DataFrame:
    """Same normalization the live matcher applies before scoring."""
    normalized = _rolling_zscore(source_frame, FEATURE_COLUMNS, zscore_rows)
    normalized = normalized.assign(raw_close=source_frame["close"].to_numpy())
    return normalized.dropna(subset=FEATURE_COLUMNS).reset_index(drop=True)


def window_distances(
    values: np.ndarray,
    current_rows: np.ndarray,
    n_candidates: int,
    row_sq_cumsum: np.ndarray,
) -> np.ndarray:
    """Cosine distance from the current window to candidate windows 0..n_candidates-1.

    Equivalent to ``pattern._cosine_distances`` but computed as ``window_rows``
    matrix-vector products over the feature matrix instead of materializing
    every candidate window, so it runs thousands of times without copying the
    history on each call.
    """
    window_rows = current_rows.shape[0]
    numerator = np.zeros(n_candidates, dtype=float)
    for offset in range(window_rows):
        numerator += values[offset : offset + n_candidates] @ current_rows[offset]
    squared = (
        row_sq_cumsum[window_rows : window_rows + n_candidates]
        - row_sq_cumsum[:n_candidates]
    )
    norms = np.sqrt(np.clip(squared, 0, None))
    denominator = norms * np.linalg.norm(current_rows)
    similarity = np.divide(
        numerator, denominator, out=np.zeros_like(numerator), where=denominator != 0
    )
    return 1 - np.clip(similarity, -1, 1)


def top_matches_at(
    values: np.ndarray,
    row_sq_cumsum: np.ndarray,
    end_index: int,
    window_rows: int,
    max_offset: int,
    k: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Top-k candidate window starts for the window ending at ``end_index``.

    Eligibility mirrors the live matcher on a frame truncated at ``end_index``:
    a candidate must have finished its window and its longest forward horizon
    by then, so nothing after the evaluation date is ever visible.
    """
    n_candidates = (end_index + 1) - window_rows - max_offset + 1
    if n_candidates <= 0:
        return np.array([], dtype=int), np.array([], dtype=float)
    current_rows = values[end_index - window_rows + 1 : end_index + 1]
    distances = window_distances(values, current_rows, n_candidates, row_sq_cumsum)
    top = np.argsort(distances)[:k]
    return top, distances[top]


def run_backtest(
    featured: pd.DataFrame,
    asset: AssetConfig,
    window_hours: int,
    k: int = DEFAULT_K,
    step_hours: int = DEFAULT_STEP_HOURS,
    draws: int = DEFAULT_DRAWS,
    min_history_days: int = DEFAULT_MIN_HISTORY_DAYS,
    zscore_hours: int = DEFAULT_ZSCORE_HOURS,
    seed: int = 0,
) -> tuple[pd.DataFrame, dict]:
    """Return per-date rows and a summary dict for one lookback window."""
    interval = _infer_row_interval_hours(featured)
    window_rows = _hours_to_rows(window_hours, interval)
    zscore_rows = _hours_to_rows(zscore_hours, interval)
    horizons = PATTERN_HORIZONS.get(window_hours, PATTERN_HORIZONS[24])
    offsets = {
        label: _hours_to_rows(hours, interval) for label, hours in horizons.items()
    }
    max_offset = max(offsets.values())
    step = _hours_to_rows(step_hours, interval)

    normalized = prepare_normalized(featured, zscore_rows)
    values = normalized[FEATURE_COLUMNS].to_numpy(dtype=float)
    close = normalized["raw_close"].to_numpy(dtype=float)
    times = pd.to_datetime(normalized["open_time"], utc=True)
    n = len(normalized)
    row_sq_cumsum = np.concatenate([[0.0], np.cumsum((values**2).sum(axis=1))])

    forward = {}
    for label, offset in offsets.items():
        series = np.full(n, np.nan)
        series[: n - offset] = close[offset:] / close[: n - offset] - 1
        forward[label] = series

    min_rows = _hours_to_rows(min_history_days * 24, interval)
    first_end = max(min_rows - 1, window_rows - 1 + max_offset)
    if interval == 1 and step_hours % 24 == 0:
        while first_end < n and times.iloc[first_end].hour != 0:
            first_end += 1
    last_end = n - 1 - max_offset
    eval_ends = list(range(first_end, last_end + 1, step))

    rng = np.random.default_rng(seed)
    rows: list[dict] = []
    base_covered = {label: [] for label in offsets}
    base_hit = {label: [] for label in offsets}
    for end_index in eval_ends:
        top, distances = top_matches_at(
            values, row_sq_cumsum, end_index, window_rows, max_offset, k
        )
        if len(top) == 0:
            continue
        match_ends = top + window_rows - 1
        n_candidates = (end_index + 1) - window_rows - max_offset + 1
        record = {
            "as_of": times.iloc[end_index],
            "n_candidates": int(n_candidates),
            "nearest_distance": float(distances[0]),
            "nearest_match_start": times.iloc[int(top[0])],
        }
        baseline_idx = rng.integers(0, n_candidates, size=(draws, k)) + window_rows - 1
        for label in offsets:
            realized = forward[label][end_index]
            outcomes = forward[label][match_ends]
            record[f"{label}_realized"] = float(realized)
            record[f"{label}_median"] = float(np.median(outcomes))
            record[f"{label}_p10"] = float(np.percentile(outcomes, 10))
            record[f"{label}_p90"] = float(np.percentile(outcomes, 90))
            record[f"{label}_n_positive"] = int(np.sum(outcomes > 0))

            sampled = forward[label][baseline_idx]
            medians = np.median(sampled, axis=1)
            p10 = np.percentile(sampled, 10, axis=1)
            p90 = np.percentile(sampled, 90, axis=1)
            base_covered[label].append((p10 <= realized) & (realized <= p90))
            base_hit[label].append(np.sign(medians) == np.sign(realized))
        rows.append(record)

    rows_frame = pd.DataFrame(rows)
    summary = summarize_backtest(
        rows_frame,
        {label: np.array(v) for label, v in base_covered.items()},
        {label: np.array(v) for label, v in base_hit.items()},
        offsets,
        step,
        rng,
    )
    summary.update(
        {
            "asset": asset.id,
            "window_hours": window_hours,
            "window_rows": window_rows,
            "source_interval_hours": interval,
            "step_hours": step_hours,
            "k": k,
            "baseline_draws": draws,
            "min_history_days": min_history_days,
            "zscore_hours": zscore_hours,
            "seed": seed,
            "n_dates": int(len(rows_frame)),
            "eval_start": _iso(rows_frame["as_of"].iloc[0])
            if len(rows_frame)
            else None,
            "eval_end": _iso(rows_frame["as_of"].iloc[-1]) if len(rows_frame) else None,
            "history_start": _iso(times.iloc[0]),
            "history_end": _iso(times.iloc[-1]),
        }
    )
    return rows_frame, summary


def summarize_backtest(
    rows: pd.DataFrame,
    base_covered: dict[str, np.ndarray],
    base_hit: dict[str, np.ndarray],
    offsets: dict[str, int],
    step: int,
    rng: np.random.Generator,
) -> dict:
    if rows.empty:
        return {"horizons": {}}
    years = pd.to_datetime(rows["as_of"], utc=True).dt.year.to_numpy()
    result: dict = {"horizons": {}}
    for label, offset in offsets.items():
        realized = rows[f"{label}_realized"].to_numpy(dtype=float)
        median = rows[f"{label}_median"].to_numpy(dtype=float)
        p10 = rows[f"{label}_p10"].to_numpy(dtype=float)
        p90 = rows[f"{label}_p90"].to_numpy(dtype=float)
        covered = (p10 <= realized) & (realized <= p90)
        hit = np.sign(median) == np.sign(realized)
        horizon_steps = max(1, math.ceil(offset / step))

        baseline_cov_rates = base_covered[label].mean(axis=0)  # one rate per draw
        baseline_hit_rates = base_hit[label].mean(axis=0)
        by_year = {}
        for year in sorted(set(years.tolist())):
            mask = years == year
            by_year[str(year)] = {
                "n_dates": int(mask.sum()),
                "coverage": float(covered[mask].mean()),
                "hit_rate": float(hit[mask].mean()),
                "baseline_coverage": float(base_covered[label][mask].mean()),
                "baseline_hit_rate": float(base_hit[label][mask].mean()),
            }
        result["horizons"][label] = {
            "n_dates": int(len(realized)),
            "n_effective": float(len(realized) / horizon_steps),
            "coverage": float(covered.mean()),
            "coverage_ci95": _block_bootstrap_ci(
                covered.astype(float), horizon_steps, rng
            ),
            "baseline_coverage_mean": float(baseline_cov_rates.mean()),
            "baseline_coverage_p5": float(np.percentile(baseline_cov_rates, 5)),
            "baseline_coverage_p95": float(np.percentile(baseline_cov_rates, 95)),
            "hit_rate": float(hit.mean()),
            "hit_rate_ci95": _block_bootstrap_ci(hit.astype(float), horizon_steps, rng),
            "baseline_hit_rate_mean": float(baseline_hit_rates.mean()),
            "baseline_hit_rate_p5": float(np.percentile(baseline_hit_rates, 5)),
            "baseline_hit_rate_p95": float(np.percentile(baseline_hit_rates, 95)),
            "always_up_hit_rate": float(np.mean(realized > 0)),
            "spearman": _spearman(median, realized),
            "mae_match_median": float(np.mean(np.abs(median - realized))),
            "mae_zero": float(np.mean(np.abs(realized))),
            "median_band_width": float(np.median(p90 - p10)),
            "by_year": by_year,
        }
    return result


def _block_bootstrap_ci(
    x: np.ndarray, block_len: int, rng: np.random.Generator, reps: int = BOOTSTRAP_REPS
) -> list[float]:
    """Circular moving-block bootstrap for the mean of an autocorrelated series."""
    n = len(x)
    if n == 0:
        return [float("nan"), float("nan")]
    block_len = max(1, min(block_len, n))
    n_blocks = math.ceil(n / block_len)
    starts = rng.integers(0, n, size=(reps, n_blocks))
    idx = (starts[:, :, None] + np.arange(block_len)[None, None, :]).reshape(reps, -1)
    idx = idx[:, :n] % n
    means = x[idx].mean(axis=1)
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def _spearman(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 3:
        return float("nan")
    ra = pd.Series(a).rank().to_numpy()
    rb = pd.Series(b).rank().to_numpy()
    if ra.std() == 0 or rb.std() == 0:
        return float("nan")
    return float(np.corrcoef(ra, rb)[0, 1])


def backtest_asset(
    asset: AssetConfig,
    repo_root: Path,
    windows: list[str],
    step_hours: int,
    draws: int,
    min_history_days: int,
    seed: int,
) -> None:
    asset_dir = repo_root / "data" / asset.id
    frames: dict[str, pd.DataFrame] = {}
    for label in windows:
        config = PATTERN_WINDOWS[label]
        source = config["source"]
        if source not in frames:
            raw = pd.read_parquet(asset_dir / f"{source}.parquet")
            raw["open_time"] = pd.to_datetime(raw["open_time"], utc=True)
            frames[source] = build_features(raw)
            _log(f"{asset.id} {source}: {len(frames[source])} feature rows")
        rows, summary = run_backtest(
            frames[source],
            asset,
            window_hours=config["window_hours"],
            step_hours=step_hours,
            draws=draws,
            min_history_days=min_history_days,
            seed=seed,
        )
        summary["source"] = source
        summary["generated_at"] = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        summary["matcher_commit"] = _git_sha(repo_root)
        rows.to_parquet(asset_dir / f"backtest_rows_{label}.parquet", index=False)
        (asset_dir / f"backtest_{label}.json").write_text(
            json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8"
        )
        _log_summary(label, summary)


def _log_summary(label: str, summary: dict) -> None:
    _log(
        f"{label}: {summary['n_dates']} dates from {summary['eval_start']} "
        f"to {summary['eval_end']}"
    )
    for horizon, stats in summary["horizons"].items():
        _log(
            f"  {horizon}: coverage {stats['coverage']:.3f} "
            f"(baseline {stats['baseline_coverage_mean']:.3f}), "
            f"hit {stats['hit_rate']:.3f} (baseline {stats['baseline_hit_rate_mean']:.3f}, "
            f"always-up {stats['always_up_hit_rate']:.3f}), "
            f"spearman {stats['spearman']:.3f}"
        )


def _git_sha(repo_root: Path) -> str | None:
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.CalledProcessError):
        return None


def _log(message: str) -> None:
    print(f"[backtest] {message}", flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--window",
        default="all",
        choices=[*PATTERN_WINDOWS.keys(), "all"],
        help="lookback window to evaluate (default: all four)",
    )
    parser.add_argument("--step-hours", type=int, default=DEFAULT_STEP_HOURS)
    parser.add_argument("--draws", type=int, default=DEFAULT_DRAWS)
    parser.add_argument(
        "--min-history-days", type=int, default=DEFAULT_MIN_HISTORY_DAYS
    )
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)

    windows = list(PATTERN_WINDOWS.keys()) if args.window == "all" else [args.window]
    repo_root = Path(__file__).resolve().parents[1]
    for asset in enabled_assets(repo_root):
        backtest_asset(
            asset,
            repo_root,
            windows,
            step_hours=args.step_hours,
            draws=args.draws,
            min_history_days=args.min_history_days,
            seed=args.seed,
        )


if __name__ == "__main__":
    main()
