import numpy as np
import pandas as pd

from ml.assets import AssetConfig
from ml.backtest import (
    prepare_normalized,
    run_backtest,
    top_matches_at,
    window_distances,
)
from ml.features import FEATURE_COLUMNS, build_features
from ml.pattern import _cosine_distances, find_similar_windows


def _asset() -> AssetConfig:
    return AssetConfig(
        id="TEST-USD",
        binance_symbol="TESTUSDT",
        yahoo_symbol="TEST-USD",
        display_name="Test Asset",
        accent_color="#000000",
        enabled=True,
    )


def _frame(closes: np.ndarray, volumes: np.ndarray) -> pd.DataFrame:
    periods = len(closes)
    return pd.DataFrame(
        {
            "open_time": pd.date_range(
                "2025-01-01", periods=periods, freq="h", tz="UTC"
            ),
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "volume": volumes,
            "close_time": pd.date_range(
                "2025-01-01 00:59:59", periods=periods, freq="h", tz="UTC"
            ),
        }
    )


def _periodic_frame(periods: int = 1500, seed: int = 1) -> pd.DataFrame:
    """A 48 hour sine wave with tiny noise: the past repeats almost exactly."""
    rng = np.random.default_rng(seed)
    i = np.arange(periods)
    closes = 100 + 10 * np.sin(2 * np.pi * i / 48) + rng.normal(0, 0.01, periods)
    volumes = 1000 + 100 * np.cos(2 * np.pi * i / 48) + rng.normal(0, 1, periods)
    return _frame(closes, volumes)


def _random_walk_frame(periods: int = 3000, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.005, periods)))
    volumes = np.exp(rng.normal(7, 0.3, periods))
    return _frame(closes, volumes)


def test_window_distances_match_production_scorer():
    features = build_features(_periodic_frame(periods=600))
    normalized = prepare_normalized(features, zscore_rows=48)
    values = normalized[FEATURE_COLUMNS].to_numpy(dtype=float)
    cumsum = np.concatenate([[0.0], np.cumsum((values**2).sum(axis=1))])
    window_rows, n_candidates = 24, 300
    current_rows = values[-window_rows:]

    fast = window_distances(values, current_rows, n_candidates, cumsum)
    slow = _cosine_distances(
        current_rows.reshape(-1), values, np.arange(n_candidates), window_rows
    )

    assert fast.shape == slow.shape == (n_candidates,)
    assert np.max(np.abs(fast - slow)) < 1e-9


def test_top_matches_equal_live_matcher_on_truncated_history():
    """Parity: the backtest at date t must pick what the live matcher would have picked at t."""
    features = build_features(_random_walk_frame(periods=1200))
    window_hours, k, zscore_hours = 24, 5, 48
    end_index = 900

    truncated = features.iloc[: end_index + 1].reset_index(drop=True)
    live = find_similar_windows(
        truncated, _asset(), window_hours=window_hours, k=k, zscore_hours=zscore_hours
    )

    normalized = prepare_normalized(features, zscore_rows=zscore_hours)
    values = normalized[FEATURE_COLUMNS].to_numpy(dtype=float)
    cumsum = np.concatenate([[0.0], np.cumsum((values**2).sum(axis=1))])
    # the first rows are dropped by the z-score warm-up; find t in the normalized frame
    t = int(
        normalized.index[normalized["open_time"].eq(truncated["open_time"].iloc[-1])][0]
    )
    top, distances = top_matches_at(
        values, cumsum, t, window_rows=24, max_offset=72, k=k
    )

    live_starts = [m["match_start"] for m in live["matches"]]
    fast_starts = [
        pd.Timestamp(normalized.iloc[int(s)]["open_time"])
        .isoformat()
        .replace("+00:00", "Z")
        for s in top
    ]
    assert fast_starts == live_starts
    live_distances = np.array([m["distance"] for m in live["matches"]])
    assert np.max(np.abs(np.round(distances, 6) - live_distances)) < 1e-6


def test_no_lookahead_in_match_eligibility_and_realized_returns():
    features = build_features(_random_walk_frame(periods=1500))
    normalized = prepare_normalized(features, zscore_rows=48)
    values = normalized[FEATURE_COLUMNS].to_numpy(dtype=float)
    cumsum = np.concatenate([[0.0], np.cumsum((values**2).sum(axis=1))])
    window_rows, max_offset = 24, 72
    for end_index in (200, 777, 1300):
        top, _ = top_matches_at(
            values, cumsum, end_index, window_rows, max_offset, k=10
        )
        assert len(top) == 10
        assert np.all(top + window_rows - 1 + max_offset <= end_index)

    rows, _ = run_backtest(
        features,
        _asset(),
        window_hours=24,
        step_hours=24,
        draws=20,
        min_history_days=10,
        zscore_hours=48,
    )
    close = normalized.set_index("open_time")["raw_close"]
    sample = rows.iloc[len(rows) // 2]
    as_of = pd.Timestamp(sample["as_of"])
    for label, hours in {"1h": 1, "12h": 12, "24h": 24, "72h": 72}.items():
        recomputed = close[as_of + pd.Timedelta(hours=hours)] / close[as_of] - 1
        assert abs(sample[f"{label}_realized"] - recomputed) < 1e-12


def test_repeating_pattern_is_detected():
    """When the past genuinely repeats, matches must beat random windows by a wide margin."""
    features = build_features(_periodic_frame())
    rows, summary = run_backtest(
        features,
        _asset(),
        window_hours=24,
        step_hours=6,
        draws=50,
        min_history_days=10,
        zscore_hours=48,
    )
    assert len(rows) > 100
    stats = summary["horizons"]["72h"]
    assert stats["hit_rate"] > 0.9
    assert stats["hit_rate"] > stats["baseline_hit_rate_p95"]
    assert stats["coverage"] > stats["baseline_coverage_p95"]
    assert stats["mae_match_median"] < 0.05 * stats["mae_zero"]
    assert stats["spearman"] > 0.9


def test_random_walk_shows_no_edge():
    """On a memoryless series the matcher must look like the random baseline."""
    features = build_features(_random_walk_frame())
    rows, summary = run_backtest(
        features,
        _asset(),
        window_hours=24,
        step_hours=6,
        draws=50,
        min_history_days=10,
        zscore_hours=48,
    )
    assert len(rows) > 300
    stats = summary["horizons"]["1h"]
    assert 0.4 < stats["hit_rate"] < 0.6
    assert abs(stats["coverage"] - stats["baseline_coverage_mean"]) < 0.1
    assert 0.55 < stats["coverage"] < 0.95
    assert abs(stats["spearman"]) < 0.15


def test_summary_shape_and_bounds():
    features = build_features(_random_walk_frame(periods=1200))
    rows, summary = run_backtest(
        features,
        _asset(),
        window_hours=24,
        step_hours=24,
        draws=10,
        min_history_days=10,
        zscore_hours=48,
    )
    assert summary["n_dates"] == len(rows)
    assert summary["window_rows"] == 24
    assert set(summary["horizons"]) == {"1h", "12h", "24h", "72h"}
    for stats in summary["horizons"].values():
        assert 0 <= stats["coverage"] <= 1
        assert 0 <= stats["hit_rate"] <= 1
        lo, hi = stats["coverage_ci95"]
        assert lo <= stats["coverage"] <= hi
        assert stats["n_effective"] <= stats["n_dates"]
        assert sum(y["n_dates"] for y in stats["by_year"].values()) == stats["n_dates"]
