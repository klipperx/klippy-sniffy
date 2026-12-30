import os
import sys
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy")
sys.path.insert(0, SRC)

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


@unittest.skipUnless(HAS_NUMPY, "numpy not installed")
class SweepFoldTests(unittest.TestCase):
    """server.max_hold keeps the strongest reading per column.

    These pin the semantics (max-hold across calls, duplicates within a call,
    NaN never overwriting, out-of-range ignored) against a naive reference.
    The speed comparison that chose the np.fmax.at implementation is in
    bench_sweep_fold.py next to this file.
    """

    @staticmethod
    def reference(row, idx, vals):
        """Max-hold in plain Python with fmax semantics, ignoring out-of-range."""
        for i, v in zip(idx.tolist(), vals.tolist()):
            if not 0 <= i < len(row):
                continue
            if v != v:  # NaN never wins
                continue
            old = row[i]
            if old != old or v > old:
                row[i] = v

    def test_matches_reference_on_random_data(self):
        import server
        rng = np.random.default_rng(7)
        for _ in range(20):
            row_got = np.full(64, np.nan, dtype=np.float32)
            row_ref = np.full(64, np.nan, dtype=np.float32)
            for _ in range(30):
                idx = rng.integers(-5, 69, size=200)
                vals = rng.uniform(-100, -10, 200).astype(np.float32)
                vals[rng.random(200) < 0.1] = np.nan  # stray NaNs must not poison columns
                self.assertTrue(server.max_hold(row_got, idx, vals))
                self.reference(row_ref, idx, vals)
            self.assertTrue(np.all((row_got == row_ref) | (np.isnan(row_got) & np.isnan(row_ref))),
                            msg="\ngot: %s\nref: %s" % (row_got, row_ref))

    def test_out_of_range_only_is_a_noop(self):
        import server
        row = np.full(4, np.nan, dtype=np.float32)
        self.assertFalse(server.max_hold(row, np.array([-3, 9, 100]), np.array([1.0, 2.0, 3.0])))
        self.assertTrue(np.all(np.isnan(row)))

    def test_strongest_wins_and_hold_across_calls(self):
        import server
        row = np.full(4, np.nan, dtype=np.float32)
        server.max_hold(row, np.array([1, 1, 2]), np.array([-50.0, -20.0, -30.0]))
        self.assertEqual(row[1], -20.0)   # duplicate column in one call: strongest wins
        self.assertEqual(row[2], -30.0)
        server.max_hold(row, np.array([1]), np.array([-60.0]))
        self.assertEqual(row[1], -20.0)   # max-hold across calls: a weaker reading never wins
        self.assertTrue(np.isnan(row[0]))
        self.assertTrue(np.isnan(row[3]))


if __name__ == "__main__":
    unittest.main()