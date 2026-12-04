import io
import json
import math
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from care import weave
from care.common import STEMS


class TestWeave(unittest.TestCase):
    def test_zero_count_stems_and_missing_categories_do_not_crash(self):
        # One solo being with 'keeper', zero stacked, zero ensemble, and 11 other stems completely absent
        beings = [
            (1, "t1", "model-a", "keeper", 1, 0, 1, 0, 1),
        ]
        nsent = {"t1": 10}
        cover = {1: 5}
        _, kind = weave.classify_texts(beings)
        self.assertEqual(kind, {"t1": "solo"})

        for w in STEMS:
            g = [b for b in beings if w in b[3].split()]
            parts = {k: [b for b in g if kind[b[1]] == k] for k in ("solo", "stacked", "ensemble")}
            st = {k: weave.stats(v, cover, nsent) for k, v in parts.items()}
            row = weave.format_stem_row(w, g, parts, st)
            self.assertIn(w, row)
            if w == "keeper":
                self.assertIn("100%", row)
                self.assertIn("n/a", row)  # stacked and ensemble are absent
            else:
                self.assertIn("n/a", row)

    def test_main_runs_end_to_end_on_sparse_sqlite_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "care.db"
            out_path = Path(tmpdir) / "weave.json"
            with sqlite3.connect(db_path) as conn:
                conn.executescript("""
                    CREATE TABLE beings (
                        id INTEGER PRIMARY KEY,
                        text_id TEXT,
                        model TEXT,
                        words TEXT,
                        n_role INTEGER,
                        n_relation INTEGER,
                        n_cost INTEGER,
                        n_origin INTEGER,
                        n_fate INTEGER
                    );
                    CREATE TABLE texts (text_id TEXT PRIMARY KEY, n_sentences INTEGER);
                    CREATE TABLE sentences (being_id INTEGER, no INTEGER);
                """)
                conn.executemany(
                    "INSERT INTO texts VALUES (?, ?)",
                    [("t1", 10), ("t2", 8)],
                )
                conn.executemany(
                    "INSERT INTO beings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (1, "t1", "m1", "keeper", 1, 0, 1, 0, 0),
                        (2, "t2", "m1", "keeper warden", 1, 1, 0, 1, 1),
                    ],
                )
                conn.executemany(
                    "INSERT INTO sentences VALUES (?, ?)",
                    [(1, 1), (1, 2), (2, 1)],
                )
                conn.commit()

            buf = io.StringIO()
            with redirect_stdout(buf):
                weave.main(db_path=str(db_path), out_path=str(out_path))

            output = buf.getvalue()
            self.assertIn("keeper", output)
            self.assertIn("cultivator", output)

            saved = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["kind"], {"t1": "solo", "t2": "stacked"})

    def test_bh_fdr_exact_values_and_monotonicity(self):
        # Classic example where step-up monotonicity binds:
        # p = [0.001, 0.04, 0.03, 0.5]
        # Sorted p: [0.001 (r=1), 0.03 (r=2), 0.04 (r=3), 0.5 (r=4)]
        # Raw p*m/r: [0.004, 0.06, 0.053333..., 0.5]
        # Monotone right-to-left: [0.004, 0.053333..., 0.053333..., 0.5]
        # Mapped back to original indices: [0.004, 0.053333..., 0.053333..., 0.5]
        pvals = [0.001, 0.04, 0.03, 0.5]
        qvals = weave.bh_fdr(pvals)
        self.assertAlmostEqual(qvals[0], 0.004, places=12)
        self.assertAlmostEqual(qvals[1], 0.04 * 4 / 3, places=12)
        self.assertAlmostEqual(qvals[2], 0.04 * 4 / 3, places=12)
        self.assertAlmostEqual(qvals[3], 0.5, places=12)

        self.assertEqual(weave.bh_fdr([]), [])
        self.assertEqual(weave.bh_fdr([0.9, 0.8]), [0.9, 0.9])

    def test_fisher_exact_and_log_odds_ci(self):
        # Lady Tasting Tea: [[4, 0], [0, 4]] -> two-sided p = 2 / C(8,4) = 2/70
        p = weave.fisher_exact_2x2(4, 0, 0, 4)
        self.assertAlmostEqual(p, 2.0 / 70.0, places=12)

        # Symmetric null table: [[5, 5], [5, 5]] -> p = 1.0, log_or = 0.0
        self.assertAlmostEqual(weave.fisher_exact_2x2(5, 5, 5, 5), 1.0, places=12)
        ci_null = weave.log_odds_ci(5, 5, 5, 5)
        self.assertAlmostEqual(ci_null["log_or"], 0.0, places=12)
        self.assertLess(ci_null["ci_low"], 0.0)
        self.assertGreater(ci_null["ci_high"], 0.0)

        # Zero cell handled smoothly via Haldane-Anscombe correction
        ci_zero = weave.log_odds_ci(4, 0, 0, 4)
        self.assertTrue(math.isfinite(ci_zero["log_or"]))
        self.assertLess(ci_zero["ci_low"], ci_zero["log_or"])
        self.assertGreater(ci_zero["ci_high"], ci_zero["log_or"])

    def test_analyze_pair_cooccurrence_produces_all_66_pairs(self):
        beings = []
        # Strong positive co-occurrence between keeper & warden
        for i in range(20):
            beings.append((i, f"t{i}", "m", "keeper warden", 1, 0, 0, 0, 0))
        for i in range(20, 60):
            beings.append((i, f"t{i}", "m", "shepherd", 1, 0, 0, 0, 0))

        pairs = weave.analyze_pair_cooccurrence(beings, STEMS)
        self.assertEqual(len(pairs), 66)  # C(12, 2) = 66

        by_pair = {r["pair"]: r for r in pairs}
        kw = by_pair[("keeper", "warden")]
        self.assertEqual(kw["observed"], 20)
        self.assertLess(kw["p_value"], 1e-10)
        self.assertLess(kw["q_value"], 1e-8)
        self.assertGreater(kw["log_or"], 0.0)


if __name__ == "__main__":
    unittest.main()
