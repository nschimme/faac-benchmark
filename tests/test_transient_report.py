"""A shift of attacks over all clips: one row when it matters, and a gate that only warns."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import compare_results as C


def pairs(deltas, scenario="48k_stereo_128k"):
    return [{"clip": f"c{i}.wav", "scenario": scenario, "dnper": n, "dres": r} for i, (n, r) in enumerate(deltas)]


def run(ps):
    s = {"gates": [], "has_regression": False, "transients": {"total": len(ps), "pairs": ps}}
    C.check_transients(s)
    return s["gates"][0], s.get("transient_row"), s


class TransientGate(unittest.TestCase):
    def test_a_small_gain_on_every_clip_is_shown(self):
        # No clip comes near the 1 dB flag.
        gate, row, _ = run(pairs([(0, -0.3), (0, -0.2), (0, -0.4), (0, -0.3)]))
        self.assertEqual(gate["status"], "pass")
        self.assertIn("pre-echo unchanged, error after attacks -0.30 dB", row)
        self.assertIn("4 clips, 48k_stereo_128k", row)
        self.assertFalse(C.gate_is_reported(gate))

    def test_a_loss_warns_and_never_fails(self):
        gate, row, s = run(pairs([(2, 3), (2, 4), (3, 3)]))
        self.assertEqual(gate["status"], "warn")
        self.assertIn("worse, needs a decision", row)
        self.assertTrue(C.gate_is_reported(gate))
        self.assertFalse(s["has_regression"])

    def test_one_better_and_one_worse_is_a_trade(self):
        gate, row, _ = run(pairs([(-0.5, 0.3), (-0.6, 0.4), (-0.4, 0.3)]))
        self.assertEqual(gate["status"], "warn")
        self.assertIn("a trade, needs a decision", row)

    def test_a_shift_below_the_limit_has_no_row(self):
        gate, row, _ = run(pairs([(0.03, 0.03)] * 5))
        self.assertEqual(gate["status"], "pass")
        self.assertIsNone(row)

    def test_one_clip_does_not_make_a_shift(self):
        gate, row, _ = run(pairs([(0, 3), (0, 0.01), (0, -0.01), (0, 0.01), (0, -0.01)]))
        self.assertEqual(gate["status"], "pass")
        self.assertIsNone(row)

    def test_unchanged_clips_do_not_dilute_it(self):
        _, row, _ = run(pairs([(0, -0.3)] * 3 + [(0, 0)] * 97))
        self.assertIn("-0.30 dB", row)

    def test_each_clip_counts_once(self):
        ps = [p for s in ("48k_stereo_128k", "44k1_stereo_128k") for p in pairs([(0, -0.3)] * 2, s)]
        gate, row, _ = run(ps)
        self.assertEqual(gate["status"], "skip")
        self.assertIsNone(row)

    def test_no_data_skips(self):
        self.assertEqual(run([])[0]["status"], "skip")


if __name__ == "__main__":
    unittest.main()
