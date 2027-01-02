"""The stereo axis in the comparison: one scannable row when it matters, one quiet gate, details apart."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import compare_results as C
import stereo_axis as SA

HF = "12000-16000"
RUNGS = (128, 160, 192, 256)
LC, HE = "Low Complexity", "HE-AAC"


def ic(ps, level=0.0):
    """ps: {decoder: error, or {band: error}}; level: delivered level (dB), or {band: dB}."""
    def per_band(v):
        return {b: (v.get(b, 0.5) if isinstance(v, dict) else v) for b in SA.BANDS}
    return {"version": 3, "decoders": {name: {"ps": per_band(v), "raw": {}, "level_db": per_band(level)}
                                       for name, v in ps.items()}}


def matrix(per_rung, object_type=LC, clips=3, with_scores=True, family="44k1", rate=1.0, level=0.0):
    """per_rung: {rung: {decoder: ps error}} for `clips` clips of a ladder; `rate` scales the
    bitrate each rung delivered, the way a VBR build's output moves."""
    out = {}
    for rung in RUNGS:
        for i in range(clips):
            rec = {"scenario": f"{family}_stereo_{rung}k", "filename": f"c{i}.wav", "bitrate_target": rung * 1000.0,
                   "bitrate": rung * rate, "object_type": object_type}
            if with_scores:
                rec["ic_icc"] = ic(per_rung[rung], level)
            out[f"{family}/{rung}/{i}"] = rec
    return out


def ladder(**decoders):
    return {rung: {name: base for name, base in decoders.items()} for rung in RUNGS}


BASE = ladder(faad3=0.5, ffmpeg=0.5)


def suite(bd_rate_status=None, mode="abr"):
    s = {"gates": [], "has_regression": False, "rate_control_mode": mode}
    if bd_rate_status:
        s["gates"].append({"name": "bd_rate", "status": bd_rate_status, "detail": "x"})
    return s


def run(base, cand, bd_rate_status=None, mode="abr", bd_mean=None):
    s = suite(bd_rate_status, mode)
    if bd_mean is not None:
        s["bd_rate_segments"] = [{"corpus": "audio_44k1", "object_type": LC, "stats": {"mean": bd_mean}}]
    C.check_stereo_axis(s, {"matrix": base}, {"matrix": cand})
    return s


def gate(s):
    return next(g for g in s["gates"] if g["name"] == "stereo")


def summary(s):
    metrics = {
        "total_mos_count": 20, "total_mos_delta": 0.0, "total_clip_wins": 0, "total_clip_losses": 0,
        "total_regressions": 0, "total_reg_critical": 0, "total_reg_significant": 0, "total_reg_minor": 0,
        "worst_mos_drop": (0, "N/A"), "worst_bitrate_err": (0, "N/A"), "total_new_wins": 0,
        "total_significant_wins": 0, "bit_exact_percent": 100.0, "avg_tp_reduction": 0.0,
        "tp_details_source": [], "worst_tp_delta": 0.0, "avg_lib_chg": 0.0, "avg_bitrate_chg": 0.0,
        "total_bitrate_acc_count": 0, "total_ic_count": 0, "total_decode_errors": 0, "total_missing_mos": 0,
        "stereo_rows": [s["stereo_row"]] if s.get("stereo_row") else [],
    }
    return C.render_summary_table(metrics, "MOS", "ABR")


class Ladder(unittest.TestCase):
    def test_a_constant_difference_is_the_ladder_figure(self):
        res = SA.analyze(matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.5)))
        lad = res["ladders"][0]
        self.assertAlmostEqual(lad["decoders"]["faad3"]["aggregate"], 0.1)
        self.assertAlmostEqual(lad["decoders"]["ffmpeg"]["aggregate"], 0.0)
        self.assertEqual(lad["decoders"]["faad3"]["bands"][HF]["clips"], [3, 3, 3, 3])

    def test_fallback_names_are_not_a_decoders_score(self):
        res = SA.analyze(matrix(ladder(**{"faad3->ffmpeg": 0.5, "ffmpeg": 0.5})),
                         matrix(ladder(**{"faad3->ffmpeg": 0.1, "ffmpeg": 0.5})))
        self.assertEqual(set(res["ladders"][0]["decoders"]), {"ffmpeg"})

    def test_only_clips_both_builds_scored_are_compared(self):
        base, cand = matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.5))
        del cand["44k1/128/0"]
        res = SA.analyze(base, cand)
        self.assertEqual(res["ladders"][0]["decoders"]["faad3"]["bands"][HF]["clips"], [2, 3, 3, 3])


class Gate(unittest.TestCase):
    def test_identical_builds_pass_quietly_with_no_row(self):
        s = run(matrix(BASE), matrix(BASE))
        self.assertEqual(gate(s)["status"], "pass")
        self.assertFalse(C.gate_is_reported(gate(s)))
        self.assertIsNone(s["stereo_row"] if "stereo_row" in s else None)
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_an_image_gain_on_one_decoder_is_one_row_and_a_pass(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.5)))
        self.assertEqual(gate(s)["status"], "pass")
        rows = [l for l in summary(s) if "Stereo image" in l]
        self.assertEqual(len(rows), 1)
        self.assertIn("closer on faad3 +0.100", rows[0])
        self.assertIn("unchanged on ffmpeg", rows[0])

    def test_a_gain_just_over_the_floor_does_not_read_as_zero(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.496, ffmpeg=0.5)))
        self.assertIn("closer on faad3 +0.004", s["stereo_row"])

    def test_a_gain_inside_the_noise_floor_is_not_reported(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.5 - SA.MDE_STEPS / 2, ffmpeg=0.5)))
        self.assertEqual(gate(s)["status"], "pass")
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_a_gain_that_costs_bitrate_is_a_trade_to_decide_not_a_failure(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.4)), bd_rate_status="warn")
        self.assertEqual(gate(s)["status"], "warn")
        self.assertIn("needs a decision", gate(s)["detail"])
        self.assertTrue(C.gate_is_reported(gate(s)))
        self.assertFalse(s["has_regression"])

    def test_a_farther_image_on_one_decoder_only_warns(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.5, ffmpeg=0.6)))
        self.assertEqual(gate(s)["status"], "warn")
        self.assertIn("farther", gate(s)["detail"])
        self.assertFalse(s["has_regression"])
        self.assertEqual(len([l for l in summary(s) if "Stereo image" in l]), 1)

    def test_a_farther_image_on_both_decoders_only_warns_until_the_fail_line_is_set(self):
        for mode in ("abr", "cbr"):
            s = run(matrix(BASE), matrix(ladder(faad3=0.6, ffmpeg=0.6)), mode=mode)
            self.assertEqual(gate(s)["status"], "warn", mode)
            self.assertFalse(s["has_regression"], mode)

    def test_with_a_fail_line_both_decoders_beyond_it_fail_abr_and_cbr(self):
        with mock.patch.object(SA, "FAIL_STEPS", 0.05):
            for mode in ("abr", "cbr"):
                s = run(matrix(BASE), matrix(ladder(faad3=0.7, ffmpeg=0.7)), mode=mode)
                self.assertEqual(gate(s)["status"], "fail", mode)
                self.assertTrue(s["has_regression"], mode)
                self.assertTrue(C.gate_is_reported(gate(s)))

    def test_between_the_floor_and_the_fail_line_only_warns(self):
        with mock.patch.object(SA, "FAIL_STEPS", 0.5):
            s = run(matrix(BASE), matrix(ladder(faad3=0.6, ffmpeg=0.6)))
        self.assertEqual(gate(s)["status"], "warn")
        self.assertFalse(s["has_regression"])

    def test_the_fail_line_needs_both_decoders(self):
        with mock.patch.object(SA, "FAIL_STEPS", 0.05):
            s = run(matrix(BASE), matrix(ladder(faad3=0.5, ffmpeg=0.9)))
        self.assertEqual(gate(s)["status"], "warn")
        self.assertFalse(s["has_regression"])

    def test_a_farther_image_that_buys_bitrate_is_a_trade_not_a_failure(self):
        with mock.patch.object(SA, "FAIL_STEPS", 0.05):
            s = run(matrix(BASE), matrix(ladder(faad3=0.9, ffmpeg=0.9)), bd_mean=-0.6)
        self.assertEqual(gate(s)["status"], "warn")
        self.assertIn("a trade, needs a decision", gate(s)["detail"])
        self.assertIn("bd_rate improved", gate(s)["detail"])
        self.assertFalse(s["has_regression"])

    def test_a_farther_image_without_an_improved_rate_still_counts_as_a_loss(self):
        with mock.patch.object(SA, "FAIL_STEPS", 0.05):
            s = run(matrix(BASE), matrix(ladder(faad3=0.9, ffmpeg=0.9)), bd_mean=0.0)
        self.assertEqual(gate(s)["status"], "fail")

    def test_vbr_only_warns_until_its_floor_is_known(self):
        with mock.patch.object(SA, "FAIL_STEPS", 0.05):
            s = run(matrix(BASE), matrix(ladder(faad3=0.9, ffmpeg=0.9)), mode="vbr")
        self.assertEqual(gate(s)["status"], "warn")
        self.assertFalse(s["has_regression"])

    def test_a_loss_inside_the_floor_does_not_fail(self):
        d = SA.MDE_STEPS / 2
        s = run(matrix(BASE), matrix(ladder(faad3=0.5 + d, ffmpeg=0.5 + d)))
        self.assertEqual(gate(s)["status"], "pass")
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_a_trade_is_flagged_and_never_failed(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.4)), bd_rate_status="fail")
        self.assertEqual(gate(s)["status"], "warn")
        self.assertFalse(s["has_regression"])

    def test_a_farther_he_ladder_is_never_gated(self):
        s = run(matrix(BASE, HE), matrix(ladder(faad3=0.9, ffmpeg=0.9), HE))
        self.assertEqual(gate(s)["status"], "skip")
        self.assertFalse(s["has_regression"])

    def test_a_baseline_without_scores_skips_and_says_why(self):
        s = run(matrix(BASE, with_scores=False), matrix(BASE))
        self.assertEqual(gate(s)["status"], "skip")
        self.assertIn("baseline", gate(s)["detail"])
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_he_ladders_are_not_gated(self):
        s = run(matrix(BASE, HE), matrix(ladder(faad3=0.2, ffmpeg=0.9), HE))
        self.assertEqual(gate(s)["status"], "skip")
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_too_few_rungs_skip(self):
        base = {k: v for k, v in matrix(BASE).items() if not k.startswith(("44k1/192", "44k1/256"))}
        s = run(base, base)
        self.assertEqual(gate(s)["status"], "skip")

    def test_the_summary_grows_by_at_most_one_line(self):
        none = summary(run(matrix(BASE), matrix(BASE)))
        some = summary(run(matrix(BASE), matrix(ladder(faad3=0.1, ffmpeg=0.9)), bd_rate_status="warn"))
        self.assertLessEqual(len(some) - len(none), 1)


class Rate(unittest.TestCase):
    """The figure compares quality at equal delivered bitrate, so spending bits earns no credit."""

    def curve_ladder(self, scale):
        f = lambda rate: 0.6 * 2.718281828 ** (-(rate - 128) / 70.0)
        return {rung: {"faad3": f(rung * scale), "ffmpeg": f(rung * scale)} for rung in RUNGS}

    def test_the_same_quality_curve_at_five_percent_more_bits_is_unchanged(self):
        base = matrix(self.curve_ladder(1.0))
        cand = matrix(self.curve_ladder(1.05), rate=1.05)
        res = SA.analyze(base, cand)["ladders"][0]["decoders"]["faad3"]["bands"][HF]
        self.assertLess(abs(res["bd"]), 0.01)
        # at the nominal rungs the candidate looks far closer, which is exactly the mistake
        self.assertGreater(res["per_rung"][0], SA.MDE_STEPS)
        self.assertAlmostEqual(res["rate_shift"][0], 0.05)
        s = run(base, cand)
        self.assertEqual(gate(s)["status"], "pass")
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_a_real_gain_survives_matching_the_rate(self):
        base = matrix(self.curve_ladder(1.0))
        cand = matrix({r: {d: v - 0.1 for d, v in x.items()} for r, x in self.curve_ladder(1.0).items()})
        res = SA.analyze(base, cand)["ladders"][0]["decoders"]["faad3"]["bands"][HF]
        self.assertAlmostEqual(res["bd"], 0.1, places=3)


class Labels(unittest.TestCase):
    def two_ladders(self, f44, f48):
        base = {**matrix(BASE), **matrix(BASE, family="48k")}
        cand = {**matrix(f44), **matrix(f48, family="48k")}
        return base, cand

    def test_a_single_ladder_is_not_labelled(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.5)))
        self.assertTrue(s["stereo_row"].startswith("closer on faad3"))

    def test_two_ladders_say_which_is_which(self):
        base, cand = self.two_ladders(ladder(faad3=0.4, ffmpeg=0.5), ladder(faad3=0.5, ffmpeg=0.5))
        s = run(base, cand)
        row = s["stereo_row"]
        self.assertIn("44k1: closer on faad3 +0.10", row)
        self.assertIn("48k: unchanged on faad3", row)
        self.assertEqual(len([l for l in summary(s) if "Stereo image" in l]), 1)

    def test_a_farther_image_on_one_ladder_warns_for_the_run(self):
        base, cand = self.two_ladders(ladder(faad3=0.4, ffmpeg=0.5), ladder(faad3=0.5, ffmpeg=0.7))
        s = run(base, cand)
        self.assertEqual(gate(s)["status"], "warn")
        self.assertIn("48k: ", s["stereo_row"])
        self.assertIn("farther", s["stereo_row"])

    def test_the_trade_row_says_trade_not_just_a_warning_icon(self):
        s = run(matrix(BASE), matrix(ladder(faad3=0.4, ffmpeg=0.4)), bd_rate_status="fail")
        self.assertIn("a trade, needs a decision", s["stereo_row"])
        self.assertIn("bd_rate is fail", s["stereo_row"])

    def test_several_suites_in_one_mode_share_one_row(self):
        rows = ["44k1: closer on faad3 +0.10", "48k: unchanged on faad3 +0.00"]
        lines = C.render_summary_table(self.metrics(rows), "MOS", "ABR")
        self.assertEqual(len([l for l in lines if "Stereo image" in l]), 1)

    @staticmethod
    def metrics(rows):
        return {
            "total_mos_count": 20, "total_mos_delta": 0.0, "total_clip_wins": 0, "total_clip_losses": 0,
            "total_regressions": 0, "total_reg_critical": 0, "total_reg_significant": 0, "total_reg_minor": 0,
            "worst_mos_drop": (0, "N/A"), "worst_bitrate_err": (0, "N/A"), "total_new_wins": 0,
            "total_significant_wins": 0, "bit_exact_percent": 100.0, "avg_tp_reduction": 0.0,
            "tp_details_source": [], "worst_tp_delta": 0.0, "avg_lib_chg": 0.0, "avg_bitrate_chg": 0.0,
            "total_bitrate_acc_count": 0, "total_ic_count": 0, "total_decode_errors": 0, "total_missing_mos": 0,
            "stereo_rows": rows,
        }



class Bands(unittest.TestCase):
    def test_the_aggregate_is_the_equal_weight_mean_and_names_the_band_that_moved(self):
        moved = {HF: 0.5 - 0.9}  # one band 0.9 closer, the other eight unchanged
        cand = matrix({r: {"faad3": {HF: 0.5 - 0.9}, "ffmpeg": 0.5} for r in RUNGS})
        res = SA.analyze(matrix(BASE), cand)["ladders"][0]["decoders"]["faad3"]
        self.assertAlmostEqual(res["aggregate"], 0.9 / sum(SA.is_gated(b) for b in SA.BANDS), places=6)
        self.assertEqual(res["lead"], HF)

    def test_a_band_one_build_did_not_deliver_is_left_out_not_read_as_damage(self):
        # the candidate's decode carries nothing above 12 kHz (a lower bandwidth), and that band's
        # error would otherwise look like a collapse of the image
        def with_lowpass(rung_levels):
            return {r: ic({"faad3": {"12000-16000": 4.0, "16000-20000": 4.0}, "ffmpeg": 0.5},
                          level={"12000-16000": -40.0, "16000-20000": -40.0}) for r in RUNGS}
        base = matrix(BASE)
        cand = matrix(BASE)
        for key, rec in cand.items():
            rung = int(key.split("/")[1])
            rec["ic_icc"] = with_lowpass(None)[rung]
        res = SA.analyze(base, cand)["ladders"][0]["decoders"]["faad3"]
        for band in ("12000-16000", "16000-20000"):
            self.assertFalse(res["bands"][band]["included"], band)
            self.assertEqual(res["bands"][band]["kept"][0], 0, band)
        self.assertAlmostEqual(res["aggregate"], 0.0, places=6)
        s = run(base, cand)
        self.assertEqual(gate(s)["status"], "pass")

    def test_a_band_that_differs_in_level_between_builds_is_not_comparable(self):
        base = matrix(BASE)
        cand = matrix(ladder(faad3=0.2, ffmpeg=0.2))
        for rec in cand.values():  # the candidate carries 3 dB less of the 12-16 kHz band
            rec["ic_icc"]["decoders"]["faad3"]["level_db"][HF] = -3.0
        res = SA.analyze(base, cand)["ladders"][0]["decoders"]["faad3"]
        self.assertFalse(res["bands"][HF]["included"])
        self.assertTrue(res["bands"]["200-500"]["included"])

    def test_a_change_confined_to_the_top_band_is_shown_but_does_not_decide_anything(self):
        top = "16000-20000"
        cand = matrix({r: {"faad3": {top: 0.5 - 5.0}, "ffmpeg": 0.5} for r in RUNGS})
        res = SA.analyze(matrix(BASE), cand)["ladders"][0]["decoders"]["faad3"]
        self.assertAlmostEqual(res["bands"][top]["bd"], 5.0, places=6)  # scored and kept
        self.assertAlmostEqual(res["aggregate"], 0.0, places=9)           # but not in the aggregate
        s = run(matrix(BASE), cand)
        self.assertEqual(gate(s)["status"], "pass")
        self.assertFalse(C.gate_is_reported(gate(s)))
        self.assertFalse(any("Stereo image" in l for l in summary(s)))

    def test_the_lead_band_is_never_above_the_gated_range(self):
        top = "16000-20000"
        cand = matrix({r: {"faad3": {top: 0.5 - 5.0, HF: 0.5 - 0.5}, "ffmpeg": 0.5} for r in RUNGS})
        res = SA.analyze(matrix(BASE), cand)["ladders"][0]["decoders"]["faad3"]
        self.assertEqual(res["lead"], HF)
        s = run(matrix(BASE), cand)
        self.assertNotIn("16-20", s["stereo_row"] if s.get("stereo_row") else "")

    def test_the_details_label_the_top_band_as_not_gated(self):
        self.assertTrue(SA.is_gated("12000-16000"))
        self.assertFalse(SA.is_gated("16000-20000"))

    def test_the_row_names_the_band_when_the_image_moved(self):
        cand = matrix({r: {"faad3": {HF: 0.5 - 4.5}, "ffmpeg": 0.5} for r in RUNGS})
        s = run(matrix(BASE), cand)
        self.assertIn("(12-16 kHz)", s["stereo_row"])
        self.assertIn("closer on faad3", s["stereo_row"])


if __name__ == "__main__":
    unittest.main()
