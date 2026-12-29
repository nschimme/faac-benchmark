"""Unit tests for scripts/bd_rate.py compare_codecs list JSON support."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from scripts import bd_rate


def _synthetic_list():
    rows = []
    rungs = [
        ("48k_stereo_16k", 16, 2.5, 2.6),
        ("48k_stereo_24k", 24, 3.1, 3.3),
        ("48k_stereo_32k", 32, 3.6, 3.8),
        ("48k_stereo_40k", 40, 4.0, 4.1),
    ]
    for clip in ("a.wav", "b.wav"):
        for scen, br, bm, cm in rungs:
            rows.append({
                "row_key": "faac_base_he",
                "profile": "he",
                "scenario": scen,
                "filename": clip,
                "actual_bitrate": float(br),
                "target_bitrate": br,
                "mos": bm,
                "decode_error": "",
            })
            rows.append({
                "row_key": "faac_cand_usac",
                "profile": "usac",
                "scenario": scen,
                "filename": clip,
                "actual_bitrate": float(br),
                "target_bitrate": br,
                "mos": cm,
                "decode_error": "",
            })
    return rows


class TestBdRateList(unittest.TestCase):
    def test_self_check_on_list_json(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(_synthetic_list(), tf)
            path = tf.name
        try:
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPT_DIR, "scripts", "bd_rate.py"),
                 path, "--self-check"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Self-check: max |BD-rate| = 0.000000%", proc.stdout)
        finally:
            os.unlink(path)

    def test_cross_profile_pair_and_per_rung(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(_synthetic_list(), tf)
            path = tf.name
        try:
            proc = subprocess.run(
                [sys.executable, os.path.join(SCRIPT_DIR, "scripts", "bd_rate.py"),
                 path, "--base-row", "faac_*_he", "--cand-row", "faac_*_usac",
                 "--scenarios", "48k_stereo_16k,48k_stereo_24k,48k_stereo_32k",
                 "--per-rung"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("List JSON pair mode:", proc.stdout)
            self.assertIn("audio_48k / pair", proc.stdout)
            self.assertIn("### Per-rung comparison", proc.stdout)
            self.assertIn("48k_stereo_24k", proc.stdout)
            self.assertNotIn("48k_stereo_40k", proc.stdout)
            # Candidate dominates on every rung, so BD-rate must be negative.
            base, _ = bd_rate._select_list_rows(
                _synthetic_list(), "faac_*_he",
                scenarios=["48k_stereo_16k", "48k_stereo_24k", "48k_stereo_32k"],
                object_type_override="pair",
            )
            cand, _ = bd_rate._select_list_rows(
                _synthetic_list(), "faac_*_usac",
                scenarios=["48k_stereo_16k", "48k_stereo_24k", "48k_stereo_32k"],
                object_type_override="pair",
            )
            st = bd_rate.analyze(base, cand)["segments"][0]["stats"]
            self.assertLess(st["mean"], 0.0)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
