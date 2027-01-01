"""One-sided sound check: what counts as lost, and what the gate fails."""
import os
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import compare_results  # noqa: E402
import onesided  # noqa: E402


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.cases = onesided.make_cases()
        self.ref, self.side = self.cases["tone R, silence L"]

    def judge(self, dec, rate=onesided.RATE):
        return onesided.judge(self.ref, dec, rate, self.side)

    def test_cases_put_the_loud_sound_on_the_named_side(self):
        for name, (x, side) in self.cases.items():
            level = np.abs(x.astype(float)).mean(axis=0)
            self.assertEqual(name.split(",")[0][-1], "LR"[side])
            self.assertGreater(level[side], 10 * level[1 - side], name)

    def test_the_source_itself_plays_right(self):
        for name, (x, side) in self.cases.items():
            self.assertIsNone(onesided.judge(x, x, onesided.RATE, side), name)

    def test_a_codec_delay_and_a_small_gain_are_fine(self):
        self.assertIsNone(self.judge((np.roll(self.ref, 300, axis=0) * 0.9).astype(np.int16)))

    def test_a_channel_that_goes_silent_is_lost(self):
        dec = self.ref.copy()
        dec[2 * onesided.RATE:, self.side] = 0
        self.assertIn("dB", self.judge(dec))

    def test_a_short_gap_is_lost_too(self):
        dec = self.ref.copy()
        dec[2 * onesided.RATE:2 * onesided.RATE + 6000] = 0
        self.assertIn("dB", self.judge(dec))

    def test_the_wrong_side_is_lost(self):
        self.assertIn("dB", self.judge(self.ref[:, ::-1]))

    def test_short_mono_and_resampled_decodes(self):
        self.assertIn("decoded", self.judge(self.ref[:onesided.RATE]))
        self.assertIn("1 channel", self.judge(self.ref[:, :1]))
        self.assertIn("24000 Hz", self.judge(self.ref, 24000))


class GateTests(unittest.TestCase):
    def gate(self, base, cand):
        suite = {"gates": [], "has_regression": False}
        compare_results.check_onesided(suite, {"onesided": base} if base else {}, {"onesided": cand} if cand else {})
        return suite["gates"][0]["status"], suite["gates"][0]["detail"]

    @staticmethod
    def block(**cases):
        return {"decoders": ["FAAD", "FFmpeg"], "unsupported": [],
                "cases": {c: {"FAAD": w, "FFmpeg": None} for c, w in cases.items()}}

    def test_all_right_passes(self):
        self.assertEqual(self.gate(self.block(a=None), self.block(a=None))[0], "pass")

    def test_a_new_fault_fails(self):
        status, detail = self.gate(self.block(a=None, b=None), self.block(a="-90 dB", b=None))
        self.assertEqual(status, "fail")
        self.assertIn("a in FAAD (-90 dB)", detail)

    def test_a_known_fault_warns_and_a_fixed_one_passes(self):
        self.assertEqual(self.gate(self.block(a="-90 dB"), self.block(a="-80 dB"))[0], "warn")
        status, detail = self.gate(self.block(a="-90 dB"), self.block(a=None))
        self.assertEqual(status, "pass")
        self.assertIn("1 fixed", detail)

    def test_a_fault_without_a_baseline_warns(self):
        self.assertEqual(self.gate(None, self.block(a="-90 dB"))[0], "warn")
        self.assertEqual(self.gate({"error": "x"}, self.block(a="-90 dB"))[0], "warn")

    def test_a_report_only_decoder_never_fails(self):
        cand = self.block(a=None)
        cand["cases"]["a"]["FFmpeg"] = "-90 dB"
        self.assertEqual(self.gate(self.block(a=None), cand)[0], "pass")
        status, detail = self.gate(cand, cand)
        self.assertEqual(status, "pass")
        self.assertNotIn("fixed", detail)

    def test_a_profile_that_stopped_encoding_fails(self):
        self.assertEqual(self.gate(self.block(a=None, b=None), self.block(a=None))[0], "fail")

    def test_a_check_that_did_not_run(self):
        self.assertEqual(self.gate(None, None)[0], "skip")
        self.assertEqual(self.gate(self.block(a=None), None)[0], "fail")
        self.assertEqual(self.gate(self.block(a=None), {"error": "boom"})[0], "fail")
        self.assertEqual(self.gate({"skipped": "x"}, {"skipped": "x"})[0], "skip")
        self.assertEqual(self.gate(self.block(a=None), {"skipped": "x"})[0], "fail")

    def test_no_faad_skips(self):
        self.assertIn("skipped", onesided.run("/no/such/faac", faad_bin="/no/such/faad"))
        with mock.patch.object(onesided, "default_faad3_path", side_effect=RuntimeError("FAAD3 is unavailable")):
            self.assertIn("skipped", onesided.run("/no/such/faac"))


class DecodeTests(unittest.TestCase):
    def problem(self, script):
        ref, side = onesided.make_cases()["tone R, silence L"]
        decoder = mock.Mock()
        decoder.get_run_env.return_value = {}
        decoder.get_decode_cmd.side_effect = lambda stream, out: [sys.executable, "-c", script, out]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(onesided, "TIMEOUT_S", 1):
            return onesided.decode_problem(decoder, "x.m4a", os.path.join(td, "x.wav"), ref, side)

    def test_a_broken_decoder_is_reported_not_raised(self):
        self.assertIn("exit 3", self.problem("raise SystemExit(3)"))
        self.assertIn("still running", self.problem("import time; time.sleep(30)"))
        self.assertIn("decoder failed", self.problem("import sys; open(sys.argv[1], 'w').write('no wav')"))

    def test_a_missing_decoder_is_reported(self):
        decoder = mock.Mock()
        decoder.get_run_env.return_value = {}
        decoder.get_decode_cmd.return_value = ["/no/such/decoder"]
        self.assertIn("decoder failed", onesided.decode_problem(decoder, "x.m4a", "/no/such/x.wav", None, 0))


if __name__ == "__main__":
    unittest.main()
