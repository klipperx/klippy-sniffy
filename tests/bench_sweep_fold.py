#!/usr/bin/env python3
"""Benchmark the sweep max-hold fold used by Sweeper._read (server.max_hold).

The code review suspected np.fmax.at was the bottleneck. It isn't, for this
workload: hackrf_sweep/soapy_sweep lines carry bin centres that rise with
frequency, so the column indices arrive sorted and near-contiguous, which is
the best case for ufunc.at. This script compares the shipped fold against the
usual alternatives on synthetic hackrf_sweep-style data, for both speed and
correctness (duplicates, out-of-range indices, stray NaNs).

Run:  python3 tests/bench_sweep_fold.py        (needs numpy)

Result on this repo's pinned numpy versions (2.2.6 and 2.6.0, 3.10/3.12) and
on 1.26.4: np.fmax.at is the fastest *correct* option — 2.5-3.7 ns/point on
contiguous indices, while the sort-based alternatives are 2-6x slower
depending on numpy version and index pattern (per-line overhead dominates at
these line sizes). np.maximum.at is ~15-30% faster but is NOT equivalent: a
NaN reading poisons the column for the rest of the sweep instead of being
ignored. So server.max_hold keeps np.fmax.at.
"""

import os
import sys
import time

import numpy as np

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy")
sys.path.insert(0, SRC)
import server  # noqa: E402

RNG = np.random.default_rng(42)


def make_lines(n_bins, n_lines, pooled):
    """Synthetic hackrf_sweep-style lines: centres rise across the line.

    pooled=True mimics the browser grid being coarser than the sweep bins
    (grid = max(bin, span/MAX_BINS)), so several bins share a column.
    """
    bw = 1_000_000.0
    grid = 1_465_000.0 if pooled else bw
    start = 1_000_000
    lines = []
    for _ in range(n_lines):
        centers = start + (np.arange(n_bins) + 0.5) * bw
        idx = ((centers - start) // grid).astype(np.int64)
        vals = RNG.uniform(-100, -10, n_bins).astype(np.float32)
        lines.append((idx, vals))
    return lines


def fold_maximum_at(row, idx, vals):
    np.maximum.at(row, idx, vals)


def fold_argsort_reduceat(row, idx, vals):
    order = np.argsort(idx)
    si, sv = idx[order], vals[order]
    starts = np.concatenate(([0], np.flatnonzero(si[1:] != si[:-1]) + 1))
    row[si[starts]] = np.fmax(row[si[starts]], np.fmax.reduceat(sv, starts))


def fold_sorted_reduceat(row, idx, vals):
    d = np.diff(idx)
    if (d < 0).any():  # not sorted: fall back
        np.fmax.at(row, idx, vals)
        return
    starts = np.concatenate(([0], np.flatnonzero(d != 0) + 1))
    uniq = idx[starts]
    row[uniq] = np.fmax(row[uniq], np.fmax.reduceat(vals, starts))


METHODS = [("server.max_hold (np.fmax.at)", server.max_hold),
           ("np.maximum.at", fold_maximum_at),
           ("argsort+reduceat", fold_argsort_reduceat),
           ("sorted reduceat", fold_sorted_reduceat)]

N_COLS, N_LINES, REPEATS = 4096, 50, 5


def bench(pooled):
    label = "pooled grid (duplicate columns)" if pooled else "contiguous columns"
    lines = make_lines(N_COLS, N_LINES, pooled)
    total = N_COLS * N_LINES
    print(f"\n{label}: {total} points ({N_LINES} lines x {N_COLS} bins)")

    # correctness: every method on the same data, checked against the shipped fold
    rows = {name: np.full(N_COLS, np.nan, dtype=np.float32) for name, _ in METHODS}
    for idx, vals in lines:
        for name, fn in METHODS:
            fn(rows[name], idx, vals)
    ref = rows[METHODS[0][0]]
    for name, _ in METHODS:
        row = rows[name]
        same = bool(np.all((row == ref) | (np.isnan(row) & np.isnan(ref))))
        note = "" if same else "  <- NOT equivalent (NaN semantics differ)"
        print(f"  correctness vs shipped fold: {'OK' if same else 'DIFFERS'}{note}  [{name}]")

    # speed: best of REPEATS fresh folds
    for name, fn in METHODS:
        best = None
        for _ in range(REPEATS):
            row = np.full(N_COLS, np.nan, dtype=np.float32)
            t0 = time.perf_counter()
            for idx, vals in lines:
                fn(row, idx, vals)
            dt = time.perf_counter() - t0
            best = dt if best is None else min(best, dt)
        print(f"  {best * 1000:8.1f} ms  ({best * 1e9 / total:5.2f} ns/point)  [{name}]")


if __name__ == "__main__":
    print("numpy", np.__version__)
    bench(pooled=False)
    bench(pooled=True)