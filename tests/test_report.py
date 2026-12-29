"""
 * FAAC Benchmark Suite - Unit Tests for Leaderboard & Report Generation
"""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import codec_bench.report as rep
import codec_bench.decoders as dec
import codec_bench.encoders as enc


class TestReport(unittest.TestCase):
    def test_generate_decoder_leaderboard(self):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            d_obj = dec.FAADDecoder("FAAD", "/bin/true", "faad")
            results = [{
                "tool": "FAAD",
                "row_key": "faad",
                "scenario": "48k_stereo_64k",
                "filename": "clip1.wav",
                "duration": 0.01,
                "audio_duration": 5.0,
                "snr_db": 25.5,
                "alignment_delay_ms": 2.5,
                "mos": 4.2,
                "decode_valid": True,
                "decode_error": ""
            }]

            rep.generate_decoder_leaderboard([d_obj], results, out_md, ["48k_stereo_64k"], skip_graphs=True)
            self.assertTrue(os.path.exists(out_md))
            with open(out_md) as f:
                text = f.read()
                self.assertIn("# 🔊 AAC Decoder Leaderboard", text)
                self.assertIn("FAAD", text)
                self.assertIn("25.5 dB", text)
                self.assertIn("2.50 ms", text)
                self.assertIn("█", text)
                self.assertIn("Decoder Metric Legend", text)

    def test_mono_downmix_is_not_played_correctly(self):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            d1 = dec.FAADDecoder("FAAD", "/bin/true", "faad")
            d2 = dec.HelixAACDecoder("Helix", "/bin/true", "helix")
            results = [
                {
                    "tool": "FAAD", "row_key": "faad", "scenario": "48k_stereo_16k",
                    "filename": "clip1.wav", "profile": "hev2", "duration": 0.01,
                    "audio_duration": 5.0, "snr_db": 30.0, "mos": 4.1,
                    "decode_valid": True, "decode_error": "", "mono_downmix": False
                },
                {
                    "tool": "Helix", "row_key": "helix", "scenario": "48k_stereo_16k",
                    "filename": "clip1.wav", "profile": "hev2", "duration": 0.01,
                    "audio_duration": 5.0, "snr_db": 15.0, "mos": 2.1,
                    "decode_valid": True, "decode_error": "", "mono_downmix": True
                }
            ]

            rep.generate_decoder_leaderboard([d1, d2], results, out_md, ["48k_stereo_16k"], skip_graphs=True)
            self.assertTrue(os.path.exists(out_md))
            with open(out_md) as f:
                text = f.read()
                self.assertIn("| Helix | HE-v2 | Plays stereo as mono | 1 |", text)
                self.assertIn("| HE-v2 | Unknown | ✅ | ❌ 0% |", text)

    def test_unknown_row_key_fallback_and_timeout_rendering(self):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            results = [
                {
                    "tool": "Apple AudioToolbox", "row_key": "apple_aac_2_0_he", "scenario": "48k_stereo_32k",
                    "filename": "clip1.wav", "profile": "he", "duration": 0.0,
                    "audio_duration": 5.0, "actual_bitrate": 32.0, "target_bitrate": 32,
                    "decode_valid": False, "decode_error": "Timeout expired", "timeout": True
                }
            ]

            rep.generate_leaderboard([], results, out_md, ["48k_stereo_32k"], skip_graphs=True)
            self.assertTrue(os.path.exists(out_md))

            rep.generate_decoder_leaderboard([], results, out_md, ["48k_stereo_32k"], skip_graphs=True)
            with open(out_md) as f:
                text = f.read()
                self.assertIn("| HE-v1 | Timed out | 1 |", text)

    def test_methodology_and_failure_diagnostics_sections(self):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            e1 = enc.FAACEncoder("FAAC 2.1", "/bin/true", "faac", profile="lc")
            results = [
                {
                    "tool": "FAAC 2.1", "row_key": "faac_lc", "scenario": "48k_stereo_64k",
                    "filename": "clip1.wav", "profile": "lc", "duration": 0.01,
                    "audio_duration": 5.0, "actual_bitrate": 64.0, "target_bitrate": 64,
                    "mos": 4.5, "decode_valid": True, "decode_error": ""
                },
                {
                    "tool": "FAAC 2.1", "row_key": "faac_lc", "scenario": "48k_stereo_64k",
                    "filename": "clip2.wav", "profile": "lc", "duration": 0.0,
                    "audio_duration": 5.0, "actual_bitrate": None, "target_bitrate": 64,
                    "mos": None, "decode_valid": False, "decode_error": "Encoding failed: exit code 1"
                }
            ]

            rep.generate_leaderboard([e1], results, out_md, ["48k_stereo_64k"], skip_graphs=True)
            self.assertTrue(os.path.exists(out_md))
            with open(out_md) as f:
                text = f.read()
                self.assertIn("Ranked by **1st Percentile MOS**", text)
                self.assertIn("### Failures", text)
                self.assertIn("| Encoding failed: exit code 1 | FAAC 2.1 | LC | 1 | 48k_stereo_64k | `clip2.wav` |", text)

    def _encoder_report(self, rows, scenarios, encoders=(), skip_graphs=True):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            rep.generate_leaderboard(list(encoders), rows, out_md, scenarios, skip_graphs=skip_graphs)
            with open(out_md) as f:
                return f.read()

    def _encoder_row(self, tool, scenario, mos, clip="clip1.wav", profile="lc", error=""):
        rate = int(scenario.rsplit("_", 1)[1][:-1])
        return {
            "tool": tool, "row_key": f"{tool}_{profile}", "scenario": scenario, "filename": clip,
            "profile": profile, "duration": 0.01, "audio_duration": 5.0,
            "actual_bitrate": None if error else float(rate), "target_bitrate": rate,
            "mos": mos, "decode_valid": not error, "decode_error": error
        }

    def test_leaving_out_a_hard_scenario_leaves_the_encoder_unranked(self):
        hard, easy = "48k_stereo_16k", "48k_stereo_64k"
        rows = [self._encoder_row("Complete", hard, 3.0), self._encoder_row("Complete", easy, 4.5)]
        # The same holds whether the scenario failed or was never tried.
        for skipped in ([], [self._encoder_row("Picky", hard, None, error="refused")]):
            text = self._encoder_report(rows + skipped + [self._encoder_row("Picky", easy, 4.9)], [hard, easy])
            self.assertIn("| 🥇 1 | Complete |", text)
            self.assertIn("| – | Picky | – | – | ⚠️ 50.0% |", text)

    def test_an_unranked_encoder_is_compared_on_the_shared_clips(self):
        scenarios = ["48k_stereo_16k", "48k_stereo_64k"]
        rows = [self._encoder_row("Complete", s, m) for s, m in zip(scenarios, (2.0, 4.5))]
        self.assertNotIn("Clips Every Encoder Covers", self._encoder_report(rows, scenarios))
        rows.append(self._encoder_row("Picky", scenarios[1], 4.6))
        rows[-1]["actual_bitrate"] = 80.0
        text = self._encoder_report(rows, scenarios)
        self.assertIn("The same 1 clips from 1 of 2 scenarios", text)
        self.assertIn("| Picky | **4.600** | **4.600** | +25.0% |", text)
        self.assertIn("| Complete | 4.500 | 4.500 | +0.0% |", text)

    def test_ranking_names_the_profiles_used_and_the_scenarios_missing(self):
        scenarios = ["48k_stereo_16k", "48k_stereo_32k", "48k_stereo_64k"]
        rows = [self._encoder_row("Tool", s, mos, profile=p)
                for p, scores in (("lc", (2.0, 3.0, 4.8)), ("usac", (3.0, 4.0, 4.5)))
                for s, mos in zip(scenarios, scores)]
        text = self._encoder_report(rows + [self._encoder_row("Picky", scenarios[2], 4.9)], scenarios)
        self.assertIn("| Tool | xHE-AAC 2, LC 1 | OK |", text)
        self.assertIn("| Picky | LC 1 | OK |", text)
        self.assertIn("| Picky | LC 1 | OK | 1/3 | 48k_stereo_16k, 48k_stereo_32k |", text)

    def test_chart_leaves_out_an_encoder_with_missing_scenarios(self):
        scenarios = ["48k_stereo_16k", "48k_stereo_64k"]
        rows = [self._encoder_row("Complete", s, 4.0) for s in scenarios]
        text = self._encoder_report(rows + [self._encoder_row("Picky", scenarios[1], 4.9)], scenarios,
                                    skip_graphs=False)
        self.assertIn('line "Complete" [4.0000, 4.0000]', text)
        self.assertIn("🟦 Complete\n", text)
        self.assertIn("### Quality by Bitrate (48 kHz Stereo)", text)
        self.assertNotIn('line "Picky"', text)
        self.assertIn("Not charted, as scenarios are missing: Picky.", text)

    def test_failures_are_grouped_by_error(self):
        rows = [self._encoder_row("Tool", s, None, clip, error=f"cannot open /tmp/{clip}")
                for s in ("48k_stereo_16k", "48k_stereo_64k") for clip in ("a.wav", "b.wav")]
        text = self._encoder_report(rows + [self._encoder_row("Tool", "48k_stereo_64k", 4.0, "c.wav")],
                                    ["48k_stereo_16k", "48k_stereo_64k"])
        self.assertIn("| cannot open … | Tool | LC | 4 | 48k_stereo_16k, 48k_stereo_64k | `a.wav` |", text)

    def test_scenarios_far_off_the_target_bitrate_are_listed(self):
        scenarios = ["48k_stereo_32k", "48k_stereo_64k"]
        rows = [self._encoder_row(t, s, 4.0) for t in ("Steady", "Loose") for s in scenarios]
        rows[2].update(actual_bitrate=40.0, mos=4.1)
        rows[3]["actual_bitrate"] = 70.0
        text = self._encoder_report(rows, scenarios)
        self.assertIn("### Bitrate Off Target", text)
        self.assertIn("| 48k_stereo_32k | 4.100 LC ⚠️ +25% | **4.000** LC |", text)
        self.assertIn("| Loose | LC | +25% | 48k_stereo_32k | 40.0 kbps | 48k_stereo_32k |", text)
        self.assertNotIn("| Steady | LC | +", text)
        self.assertNotIn("Bitrate Off Target", self._encoder_report(rows[:2], scenarios))

    def test_bd_rate_compares_encoders_within_a_profile(self):
        scenarios = [f"48k_stereo_{r}k" for r in (32, 48, 64, 96)]
        faac = [enc.FAACEncoder("FAAC 9.9.9", "/bin/true", "FAAC 9.9.9", profile=p) for p in ("lc", "usac")]
        rows = []
        for i, s in enumerate(scenarios):
            for profile, bonus in (("lc", 0.0), ("usac", 0.3)):
                rows.append(self._encoder_row("FAAC 9.9.9", s, 3.5 + 0.2 * i + bonus, profile=profile))
            rows.append(self._encoder_row("Other", s, 3.7 + 0.2 * i, profile="usac"))
        text = self._encoder_report(rows, scenarios, faac)
        self.assertIn("### Bitrate Needed for the Quality of FAAC 9.9.9 (BD-Rate)", text)
        # Better than LC, worse than xHE-AAC: only the second is compared.
        self.assertIn("| Encoder | xHE-AAC |", text)
        self.assertRegex(text, r"\| Other \| \d+% more \|")

    def test_a_profile_nobody_would_choose_does_not_count(self):
        scenarios = [f"48k_stereo_{r}k" for r in (16, 24, 32, 96, 128, 160)]
        faac = [enc.FAACEncoder("FAAC 9.9.9", "/bin/true", "FAAC 9.9.9", profile=p) for p in ("lc", "he")]
        rows = []
        for i, s in enumerate(scenarios):
            low = i < 3
            rows.append(self._encoder_row("FAAC 9.9.9", s, 3.0 + 0.3 * i, profile="lc"))
            rows.append(self._encoder_row("FAAC 9.9.9", s, 3.0 + 0.3 * i + (0.2 if low else -0.2), profile="he"))
            # As good where LC is chosen, and far behind where it is not.
            rows.append(self._encoder_row("Other", s, 3.0 + 0.3 * i - (1.5 if low else 0), profile="lc"))
        text = self._encoder_report(rows, scenarios, faac)
        self.assertIn("| Encoder | LC |", text)
        self.assertIn("| Other | the same |", text)
        self.assertIn("from 1 clips", text)

    def test_a_gap_in_a_profile_the_ranking_skips_is_no_outlier(self):
        rows = [self._encoder_row(name, "48k_stereo_128k", mos, profile=profile) for name, profile, mos in
                (("A", "lc", 4.8), ("B", "lc", 4.8), ("B", "hev2", 3.0))]
        self.assertNotIn("Quality Outliers", self._encoder_report(rows, ["48k_stereo_128k"]))

    def test_bits_needed_reads_without_a_sign(self):
        self.assertEqual([rep.bits_needed(v) for v in (22.3, -4.6, 0.2, None)], ["22% more", "5% less", "the same", "–"])

    def _speed_row(self, tool, clip, seconds, best_ms=None, valid=True):
        row = {"tool": tool, "row_key": tool, "encoder_row_key": "enc", "scenario": "48k_stereo_64k",
               "filename": clip, "duration": seconds, "audio_duration": 10.0, "decode_valid": valid}
        if best_ms is not None:
            row["speed_best_ms"] = best_ms
        return row

    def test_speed_compares_decoders_on_common_clips_only(self):
        # B fails the heavy clip; A's average must not include it either.
        results = [self._speed_row("A", "easy.wav", 0.1), self._speed_row("A", "heavy.wav", 1.0),
                   self._speed_row("B", "easy.wav", 0.2), self._speed_row("B", "heavy.wav", 0.0, valid=False)]
        common, serial = rep._common_speed_clips(results)
        self.assertEqual(common, {("enc", "48k_stereo_64k", "easy.wav")})
        self.assertFalse(serial)

    def test_speed_prefers_serial_best_over_pooled_duration(self):
        results = [self._speed_row("A", "c.wav", 5.0, best_ms=100.0), self._speed_row("B", "c.wav", 0.01)]
        common, serial = rep._common_speed_clips(results)
        self.assertTrue(serial)
        # B has no serial timing, so it cannot be compared and the set is empty -> no filter
        self.assertIsNone(common)
        self.assertAlmostEqual(rep._decode_seconds(results[0]), 0.1)
        self.assertEqual(rep._decode_seconds(results[1]), 0.01)

    def test_decoder_leaderboard_speed_uses_common_clips(self):
        decs = [dec.FAADDecoder("A", "/bin/true", "A"), dec.FAADDecoder("B", "/bin/true", "B")]
        results = [self._speed_row("A", "easy.wav", 0.5, best_ms=100.0), self._speed_row("A", "heavy.wav", 0.5, best_ms=1000.0),
                   self._speed_row("B", "easy.wav", 0.5, best_ms=200.0), self._speed_row("B", "heavy.wav", 0.0, valid=False)]
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "lb.md")
            rep.generate_decoder_leaderboard(decs, results, out_md, ["48k_stereo_64k"], skip_graphs=True)
            text = open(out_md).read()
        self.assertIn("| A | **100x** |", text)  # A: 10 s of audio in 0.1 s on the shared clip only
        self.assertIn("| B | 50x |", text)

    def _decode_row(self, tool, encoder, mos=4.0, profile="usac", **changes):
        return {"tool": tool, "row_key": tool, "encoder_row_key": f"{encoder}_{profile}", "scenario": "48k_stereo_64k",
                "filename": "clip.wav", "profile": profile, "duration": 0.1, "audio_duration": 10.0,
                "mos": mos, "decode_valid": True, "decode_error": "", **changes}

    def _decoder_report(self, results):
        encoders = [{"row_key": f"{enc}_{p}", "tool": f"{enc} 1.0 (build)"} for enc in ("one", "two") for p in ("lc", "usac")]
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "lb.md")
            rep.generate_decoder_leaderboard([], results, out_md, ["48k_stereo_64k"], encoder_results=encoders)
            with open(out_md) as f:
                return f.read()

    def test_leaving_out_a_slow_profile_does_not_raise_the_speed(self):
        text = self._decoder_report([
            self._decode_row("Full", "one", duration=1.0), self._decode_row("Full", "one", profile="lc"),
            self._decode_row("Old", "one", profile="lc", duration=0.2)])
        self.assertIn("| Decoder | LC | xHE-AAC | Size |", text)
        self.assertIn("| Full | **100x** | 10x | – |", text)
        self.assertIn("| Old | 50x | – | – |", text)

    def test_encoders_are_timed_on_the_clips_of_a_profile_they_share(self):
        info = {f"{tool}_{p}": SimpleNamespace(name=tool, profile=p) for tool in ("new", "old") for p in ("lc", "usac")}
        def row(key, clip, duration):
            return {"row_key": key, "scenario": "s", "filename": clip, "duration": duration,
                    "audio_duration": 10.0, "decode_valid": True}
        speeds = rep._encode_speeds([row("new_lc", "a", 0.1), row("new_lc", "b", 10.0), row("new_usac", "a", 1.0),
                                     row("old_lc", "a", 0.2)], info)
        self.assertEqual(speeds, {"lc": {"new": 100.0, "old": 50.0}, "usac": {"new": 10.0}})

    def test_decoders_rank_by_the_files_they_play(self):
        # Picky sounds best on the only file it opens, and Old has no xHE-AAC at all.
        text = self._decoder_report([
            self._decode_row("Full", "one"), self._decode_row("Full", "two"), self._decode_row("Full", "one", profile="lc"),
            self._decode_row("Picky", "one", mos=4.5),
            self._decode_row("Picky", "two", mos=None, decode_valid=False, decode_error="exit code 1"),
            self._decode_row("Picky", "one", mos=1.0, profile="lc", mos_source="duration_mismatch"),
            self._decode_row("Old", "one", profile="lc")])
        self.assertIn("| 🥇 1 | Full | **100.0%** |", text)
        self.assertIn("| xHE-AAC | one 1.0 | ✅ | ✅ | – |", text)
        self.assertIn("| xHE-AAC | two 1.0 | ✅ | ❌ 0% | – |", text)
        self.assertIn("| Picky | xHE-AAC | Refuses the file | 1 | two 1.0 1 |", text)
        self.assertIn("| Picky | LC | Leaves audio out | 1 |", text)

    def test_decoders_are_held_against_the_same_file_only(self):
        # The second encoder is worse, which is not the fault of a decoder.
        results = [self._decode_row(tool, enc, mos=mos) for tool in ("A", "B", "C") for enc, mos in (("one", 4.5), ("two", 2.0))]
        self.assertNotIn("What Goes Wrong", self._decoder_report(results))
        results[0]["mos"] = 3.0
        text = self._decoder_report(results)
        self.assertIn("| A | xHE-AAC | Sounds clearly worse | 1 | one 1.0 1 |", text)
        self.assertIn("| 3.00 | 4.50 |", text)

    def test_mono_downmix_is_excluded_from_decoder_speed(self):
        decs = [dec.FAADDecoder("FAAD3", "/bin/true", "FAAD3"),
                dec.HelixAACDecoder("Helix", "/bin/true", "Helix")]
        faad = self._speed_row("FAAD3", "mof.wav", 0.1, best_ms=100.0)
        helix = self._speed_row("Helix", "mof.wav", 0.0001, best_ms=0.1)
        helix.update({"mono_downmix": True, "dec_channels": 1,
                      "gapless_length_delta": -429736})
        results = [faad, helix]

        common, serial = rep._common_speed_clips(results)
        self.assertTrue(serial)
        self.assertIsNone(common)

        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "lb.md")
            rep.generate_decoder_leaderboard(decs, results, out_md,
                                             ["48k_stereo_64k"], skip_graphs=True)
            with open(out_md) as report_file:
                text = report_file.read()
        self.assertIn("100x", text)
        self.assertNotIn("100000x", text)

    def test_channel_mismatch_is_excluded_from_decoder_speed(self):
        decs = [dec.FAADDecoder("FAAD6", "/bin/true", "FAAD6"),
                dec.HelixAACDecoder("Helix", "/bin/true", "Helix")]
        faad = self._speed_row("FAAD6", "mof.wav", 0.1, best_ms=100.0)
        faad.update({"scenario": "44k1_51_448k", "dec_channels": 6})
        helix = self._speed_row("Helix", "mof.wav", 0.0001, best_ms=0.1)
        helix.update({"scenario": "44k1_51_448k", "dec_channels": 2,
                      "gapless_length_delta": -436904})
        results = [faad, helix]

        self.assertTrue(rep._speed_output_matches(faad))
        self.assertFalse(rep._speed_output_matches(helix))
        legacy = self._speed_row("legacy", "legacy.wav", 0.1, best_ms=100.0)
        self.assertTrue(rep._speed_output_matches(legacy))
        common, serial = rep._common_speed_clips(results)
        self.assertTrue(serial)
        self.assertIsNone(common)

        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "lb.md")
            rep.generate_decoder_leaderboard(decs, results, out_md,
                                             ["44k1_51_448k"], skip_graphs=True)
            with open(out_md) as report_file:
                text = report_file.read()
        self.assertIn("100x", text)
        self.assertNotIn("100000x", text)

if __name__ == "__main__":
    unittest.main()
