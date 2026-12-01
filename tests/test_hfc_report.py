"""The per-band coherence line in the comparison summary: sign, decoder naming, and the full pair path."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import compare_results as C


def metrics(hfc, base_decoders, cand_decoders=None):
    return {
        "total_mos_count": 20, "total_mos_delta": 0.0, "total_clip_wins": 0, "total_clip_losses": 0,
        "total_regressions": 0, "total_reg_critical": 0, "total_reg_significant": 0, "total_reg_minor": 0,
        "worst_mos_drop": (0, "N/A"), "worst_bitrate_err": (0, "N/A"), "total_new_wins": 0,
        "total_significant_wins": 0, "bit_exact_percent": 100.0, "avg_tp_reduction": 0.0,
        "tp_details_source": [], "worst_tp_delta": 0.0, "avg_lib_chg": 0.0, "avg_bitrate_chg": 0.0,
        "total_bitrate_acc_count": 0, "total_ic_count": 0, "total_decode_errors": 0, "total_missing_mos": 0,
        "hfc": hfc, "hfc_base_decoders": base_decoders,
        "hfc_cand_decoders": base_decoders if cand_decoders is None else cand_decoders,
    }


class HfcSummaryLine(unittest.TestCase):
    def test_error_reduction_is_positive_and_the_decoder_is_named(self):
        m = metrics({"5000-8000": [0.04, 4], "12000-16000": [0.40, 4]}, {"faad3"}, {"fdk_aac_dec"})
        line = next(l for l in C.render_summary_table(m, "MOS", "ABR") if "HF L/R Coherence" in l)
        self.assertIn("5-8 kHz +0.010", line)
        self.assertIn("12-16 kHz +0.100", line)
        self.assertIn("decoder: base faad3 / candidate fdk_aac_dec", line)

    def test_one_decoder_on_both_sides_is_named_once(self):
        m = metrics({"12000-16000": [0.20, 2]}, {"faad3"})
        line = next(l for l in C.render_summary_table(m, "MOS", "ABR") if "HF L/R Coherence" in l)
        self.assertIn("decoder: faad3)", line)

    def test_an_unchanged_band_still_shows_the_line(self):
        m = metrics({"5000-8000": [-0.0001, 4], "12000-16000": [0.0, 4]}, {"ffmpeg"})
        line = next(l for l in C.render_summary_table(m, "MOS", "ABR") if "HF L/R Coherence" in l)
        self.assertIn("5-8 kHz +0.000", line)
        self.assertIn("12-16 kHz +0.000", line)
        self.assertIn("decoder: ffmpeg)", line)

    def test_a_fallback_decoder_stays_visible(self):
        m = metrics({"12000-16000": [0.20, 2]}, {"fdk_aac_dec->ffmpeg"})
        line = next(l for l in C.render_summary_table(m, "MOS", "ABR") if "HF L/R Coherence" in l)
        self.assertIn("fdk_aac_dec->ffmpeg", line)

    def test_no_line_without_band_data(self):
        lines = C.render_summary_table(metrics({}, set()), "MOS", "ABR")
        self.assertFalse(any("HF L/R Coherence" in l for l in lines))

    def test_metrics_without_the_keys_still_render(self):
        m = metrics({}, set())
        del m["hfc"], m["hfc_base_decoders"], m["hfc_cand_decoders"]
        summary = "\n".join(C.render_summary_table(m, "MOS", "ABR"))
        self.assertIn("| **Regressions** |", summary)
        self.assertNotIn("HF L/R Coherence", summary)


def entry(bands, decoder="fdk_aac_dec"):
    return dict(scenario="48k_stereo_128k", filename="clip.wav", mos=4.0, decode_valid=True, decode_error="",
                size=1000, time=1.0, ic_err=0.05, ic_bands=bands, ic_decoder=decoder)


class HfcPairPath(unittest.TestCase):
    """analyze_pair reads the bitrate accuracy after the band accumulators; they must not share a name."""

    def pair(self, base_bands, cand_bands, base_dec="fdk_aac_dec", cand_dec="fdk_aac_dec"):
        with tempfile.TemporaryDirectory() as td:
            base, cand = Path(td) / "base.json", Path(td) / "cand.json"
            base.write_text(json.dumps({"matrix": {"k": entry(base_bands, base_dec)}}))
            cand.write_text(json.dumps({"matrix": {"k": entry(cand_bands, cand_dec)}}))
            return C.analyze_pair(base, cand)

    def test_a_pair_with_band_data_analyzes_and_reports_the_reduction(self):
        data = self.pair({"5000-8000": 0.10, "12000-16000": 0.30}, {"5000-8000": 0.08, "12000-16000": 0.10})
        summary = "\n".join(C.render_summary_table(C.aggregate_suite_metrics([("t", data)]), "MOS", "ABR"))
        self.assertIn("12-16 kHz +0.200", summary)
        self.assertIn("5-8 kHz +0.020", summary)

    def test_the_decoder_of_each_side_is_collected(self):
        data = self.pair({"12000-16000": 0.3}, {"12000-16000": 0.1}, "faad3", "faad3->ffmpeg")
        self.assertEqual(data["hfc_base_decoders"], {"faad3"})
        self.assertEqual(data["hfc_cand_decoders"], {"faad3->ffmpeg"})

    def test_a_non_finite_score_is_ignored(self):
        nan = float("nan")
        data = self.pair({"5000-8000": 0.10, "12000-16000": 0.30}, {"5000-8000": 0.08, "12000-16000": nan})
        self.assertEqual(list(data["hfc"]), ["5000-8000"])
        data = self.pair({"12000-16000": nan}, {"12000-16000": 0.1})
        self.assertEqual((data["hfc"], data["hfc_cand_decoders"]), ({}, set()))

    def test_a_good_row_still_reports_beside_a_non_finite_one(self):
        rows = lambda value: {"matrix": {"good": entry({"12000-16000": 0.2}),
                                         "bad": dict(entry({"12000-16000": value}), filename="b.wav")}}
        with tempfile.TemporaryDirectory() as td:
            base, cand = Path(td) / "base.json", Path(td) / "cand.json"
            base.write_text(json.dumps(rows(0.3)))
            cand.write_text(json.dumps(rows(float("nan"))))
            total, count = C.analyze_pair(base, cand)["hfc"]["12000-16000"]
        self.assertEqual(count, 1)
        self.assertAlmostEqual(total, 0.0)

    def test_a_pair_without_band_data_is_unchanged(self):
        data = self.pair(None, None)
        self.assertEqual(data["hfc"], {})


if __name__ == "__main__":
    unittest.main()
