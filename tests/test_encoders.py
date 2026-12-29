"""
 * FAAC Benchmark Suite - Unit Tests for Encoder Classes & Auto-Detection
"""

import unittest
from unittest.mock import patch
import codec_bench.encoders as enc
import compare_codecs as cd
from tests.helpers import scenario_at

import contextlib
import re
from types import SimpleNamespace
from unittest import mock as _mock


@contextlib.contextmanager
def unittest_mock_ffmpeg(path):
    with _mock.patch.object(enc, "get_ffmpeg_path", return_value=path):
        yield


class TestEncoders(unittest.TestCase):
    def test_profile_labels(self):
        self.assertEqual(enc.profile_label("lc"), "LC")
        self.assertEqual(enc.profile_label("he"), "HE-v1")
        self.assertEqual(enc.profile_label("hev2"), "HE-v2")
        self.assertEqual(enc.profile_label("standard"), "Other codecs")

    def test_channel_support_51(self):
        lame = enc.LameEncoder("LAME", "/usr/bin/lame")
        ok_2ch, _ = lame.supports_scenario(128, 2, 44100)
        self.assertTrue(ok_2ch)
        ok_6ch, reason = lame.supports_scenario(256, 6, 44100)
        self.assertFalse(ok_6ch)
        self.assertIn("max 2 channels", reason)

        fdk_hev2 = enc.FDKAACEncoder("fdkaac", "/usr/bin/fdkaac", profile="hev2")
        ok_hev2_2ch, _ = fdk_hev2.supports_scenario(16, 2, 44100)
        self.assertTrue(ok_hev2_2ch)
        ok_hev2_6ch, reason_hev2 = fdk_hev2.supports_scenario(256, 6, 44100)
        self.assertFalse(ok_hev2_6ch)
        self.assertIn("exactly 2 channels", reason_hev2)

    def test_encoder_commands(self):
        faac_enc = enc.FAACEncoder("FAAC 2.0", "/usr/bin/faac", tool_id="faac_2_0", profile="lc")
        cmd = faac_enc.get_encode_cmd("in.wav", "out.m4a", 128, 2, 44100)
        self.assertIn("faac", cmd[0])
        self.assertIn("-b", cmd)
        self.assertIn("128", cmd)

    def test_faac_default_rate_control_follows_cbr_support(self):
        e = enc.FAACEncoder("FAAC", "/nonexistent/faac")
        e.legacy, e.supports_cbr = False, True
        self.assertNotIn("--cbr", e.get_encode_cmd("in.wav", "o.m4a", 64, 2, 48000))
        e.default_rate_control = "cbr"   # what compare_codecs sets when supports_cbr
        cmd = e.get_encode_cmd("in.wav", "o.m4a", 64, 2, 48000)
        self.assertIn("--cbr", cmd)
        self.assertEqual(cmd[cmd.index("-b") + 1], "64")
        # an explicit caller (phase1, phase4_haze) still wins over the default
        self.assertNotIn("--cbr", e.get_encode_cmd("in.wav", "o.m4a", 64, 2, 48000, rate_control="abr"))

    def test_faac_without_cbr_in_help_is_not_cbr_capable(self):
        from unittest import mock
        enc._FAAC_OPTION_CACHE.clear()
        out = mock.Mock(stdout="usage: faac --object-type", stderr="")
        with mock.patch.object(enc, "safe_run", return_value=out):
            self.assertFalse(enc.faac_has_option("/x/faac", "--cbr"))
        enc._FAAC_OPTION_CACHE.clear()
        out = mock.Mock(stdout="-b ABR  --cbr CBR", stderr="")
        with mock.patch.object(enc, "safe_run", return_value=out):
            self.assertTrue(enc.faac_has_option("/y/faac", "--cbr"))
        enc._FAAC_OPTION_CACHE.clear()

    def test_faac_turns_pns_off_the_way_its_build_does(self):
        from unittest import mock
        for help_text, legacy, option in (("--object-type --no-pns", False, ["--no-pns"]),
                                          ("--object-type --pns", False, ["--pns", "0"]),
                                          ("--pns", True, ["--pns", "0"])):
            enc._FAAC_OPTION_CACHE.clear()
            out = mock.Mock(stdout=help_text, stderr="")
            with mock.patch.object(enc, "safe_run", return_value=out), \
                    mock.patch.object(enc, "is_faac_legacy", return_value=legacy):
                cmd = enc.FAACEncoder("FAAC", "/x/faac", pns=False).get_encode_cmd("in", "out", 128, 2, 48000)
                self.assertEqual(cmd[-1 - len(option):-1], option)
                cmd = enc.FAACEncoder("FAAC", "/x/faac").get_encode_cmd("in", "out", 128, 2, 48000)
                self.assertFalse([a for a in cmd if "pns" in a])
        enc._FAAC_OPTION_CACHE.clear()

    def test_afconvert_is_forced_to_cbr(self):
        af = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="lc")
        with unittest_mock_ffmpeg(None):
            cmd = af.get_encode_cmd("in.wav", "o.m4a", 64, 2, 44100)
        self.assertEqual(cmd[cmd.index("-s") + 1], "0")

    def test_exhale_encoder_commands(self):
        exhale_enc = enc.ExhaleEncoder("xHE-AAC", "/usr/bin/exhale", tool_id="exhale")
        for target, channels, rate, preset in (
                (48, 2, 48000, "a"), (64, 2, 48000, "c"), (96, 2, 48000, "e"), (128, 2, 48000, "5"), (192, 2, 48000, "8"),
                (48, 2, 32000, "0"), (64, 2, 32000, "1"), (64, 2, 44100, "1"), (16, 1, 16000, "1"), (24, 1, 16000, "5"), (448, 6, 44100, "6"), (24, 1, 24000, "2"), (32, 1, 24000, "3"),
                (128, 2, 96000, "5")):  # not measured, so the nearest rate
            self.assertEqual(exhale_enc.select_preset(target, channels, rate)[0], preset, (target, channels, rate))

        self.assertEqual(exhale_enc.get_encode_cmd("in.wav", "out.m4a", 32, 2, 48000),
                         ["/usr/bin/exhale", "a", "in.wav", "out.m4a"])
        self.assertEqual(exhale_enc.get_encode_cmd("in.wav", "out.m4a", 64, 2, 48000),
                         ["/usr/bin/exhale", "c", "in.wav", "out.m4a"])
        self.assertEqual(exhale_enc.get_encode_cmd("in.wav", "out.m4a", 128, 2, 48000),
                         ["/usr/bin/exhale", "5", "in.wav", "out.m4a"])
        self.assertEqual(exhale_enc.get_encode_cmd("in.wav", "out.m4a", 192, 2, 48000),
                         ["/usr/bin/exhale", "8", "in.wav", "out.m4a"])

        # Capability check rejects targets >15% away from closest preset
        ok_16, _ = exhale_enc.supports_scenario(16, 2, 48000)
        ok_24, _ = exhale_enc.supports_scenario(24, 2, 48000)
        ok_32, _ = exhale_enc.supports_scenario(32, 2, 48000)
        ok_40, _ = exhale_enc.supports_scenario(40, 2, 48000)
        ok_128, _ = exhale_enc.supports_scenario(128, 2, 48000)
        self.assertFalse(ok_16)
        self.assertFalse(ok_24)
        self.assertFalse(ok_32)  # no preset goes below 40 kbps
        self.assertTrue(ok_40)
        self.assertTrue(ok_128)

    def test_detect_encoders_explicit_exhale_is_usac(self):
        from argparse import Namespace
        from unittest.mock import patch
        import tempfile, os
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            exhale_path = tf.name
        try:
            args = Namespace(
                faac_bin=None, fdkaac_bin=None, aac_enc_bin=None, falabaac_bin=None,
                xaac_enc_bin=None, ffmpeg_bin=None, afconvert_bin=None, fdkenc_bin="/nonexistent",
                exhale_bin=exhale_path, include_other_codecs=False,
            )
            with patch.object(enc, "probe_version", return_value="1.2.2"), \
                 patch.object(enc, "probe_encoder_capability", return_value=True), \
                 patch.object(enc.shutil, "which", return_value=None):
                detected = enc.detect_encoders(args)
            exhale_rows = [e for e in detected if isinstance(e, enc.ExhaleEncoder)]
            self.assertEqual(len(exhale_rows), 1)
            self.assertEqual(exhale_rows[0].profile, "usac")
        finally:
            os.unlink(exhale_path)

    def test_exhale_is_xhe_aac_however_it_is_found(self):
        from argparse import Namespace
        for args in (Namespace(exhale_bin="/bin/ls"), Namespace()):
            with patch.object(enc, "probe_encoder_capability", side_effect=lambda e, *_, **__: isinstance(e, enc.ExhaleEncoder)), \
                 patch.object(enc, "probe_version", return_value=None), \
                 patch.object(enc.shutil, "which", side_effect=lambda n: "/bin/ls" if n == "exhale" else None):
                rows = [(e.tool_id, e.profile) for e in enc.detect_encoders(args)]
            self.assertEqual([p for t, p in rows if "exhale" in t], ["usac"])
            self.assertEqual(len(rows), 1)
        self.assertEqual(enc.get_encoder_instance("exhale", binary_path="/bin/ls", profile="lc").profile, "usac")

    def test_saved_exhale_rows_move_to_xhe_aac(self):
        import json, tempfile
        rows = [{"tool": "xHE-AAC (exhale) 1.2.2", "profile": "standard", "row_key": "exhale_1_2_2_standard"},
                {"tool": "Opus", "profile": "standard", "row_key": "opus_standard"},
                {"tool": "xHE-AAC (exhale)", "profile": "standard"}]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(rows, f)
            f.flush()
            loaded = cd.load_all_saved_results([f.name])[0]
        self.assertEqual([(r["profile"], r.get("row_key")) for r in loaded],
                         [("usac", "exhale_1_2_2_usac"), ("standard", "opus_standard"), ("usac", None)])

    def test_exhale_takes_the_preset_that_fits_the_clip(self):
        exhale = enc.ExhaleEncoder("exhale", "/usr/bin/exhale")
        average = exhale.preset_rates(2, 48000)
        self.assertEqual(exhale.select_preset(64, 2, 48000)[0], "c")
        for factor, target, expected in ((1.0, 64, "c"), (1.2, 64, "0"), (0.7, 64, "e"), (1.5, 40, "a")):
            with patch.object(exhale, "measure_preset", lambda p, _: average[p] * factor):
                self.assertEqual(exhale.preset_for_clip("clip.wav", target, 2, 48000), expected, (factor, target))
        with patch.object(exhale, "measure_preset", return_value=None):
            self.assertEqual(exhale.preset_for_clip("clip.wav", 64, 2, 48000), "c")

    def test_faac_xhe_aac_is_mono_and_stereo_only(self):
        for profile, supported in (("usac", False), ("lc", True)):
            encoder = enc.FAACEncoder("FAAC", "/usr/bin/faac", "FAAC", profile=profile)
            self.assertTrue(encoder.supports_scenario(64, 2, 48000)[0])
            self.assertEqual(encoder.supports_scenario(448, 6, 44100)[0], supported)

    def test_get_encoder_instance_exhale(self):
        e1 = enc.get_encoder_instance("exhale", binary_path="/usr/bin/exhale")
        self.assertIsInstance(e1, enc.ExhaleEncoder)
        self.assertEqual(e1.binary_path, "/usr/bin/exhale")

        e2 = enc.get_encoder_instance("xhe", binary_path="/usr/bin/exhale")
        self.assertIsInstance(e2, enc.ExhaleEncoder)

    def test_generate_leaderboard_with_exhale_encoder(self):
        import tempfile
        import os
        exhale_enc = enc.ExhaleEncoder("exhale", "/usr/bin/exhale")
        encoders = [exhale_enc]
        results = [
            {
                "tool": "exhale", "profile": "usac", "row_key": "exhale_usac",
                "scenario": "48k_stereo_64k", "filename": "s1.wav", "duration": 0.5,
                "audio_duration": 10.0, "size": 800, "actual_bitrate": 64.0,
                "target_bitrate": 64, "decode_valid": True, "decode_error": "",
                "mos": 4.12, "ic_err": 0.03, "attack_centroid_ms": [0.8]
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            scenario_list = ["48k_stereo_64k"]
            cd.generate_leaderboard(encoders, results, out_md, scenario_list, skip_graphs=False)

            with open(out_md) as f:
                content = f.read()

            self.assertIn("| exhale |", content)
            self.assertIn("4.120", content)
            self.assertIn("exhale has presets instead of bitrates.", content)

    def test_ittiam_aac_encoder_commands_and_support(self):
        enc_lc = enc.IttiamAACEncoder("Ittiam AAC 2.0", "/usr/bin/xaacenc", tool_id="xaac_enc", profile="lc")
        self.assertEqual(enc_lc.file_ext, ".m4a")
        cmd_lc = enc_lc.get_encode_cmd("in.wav", "out.m4a", 128, 2, 48000)
        self.assertEqual(cmd_lc, ["/usr/bin/xaacenc", "-ifile:in.wav", "-ofile:out.m4a", "-br:128000", "-aot:2", "-adts:1"])

        enc_he = enc.IttiamAACEncoder("Ittiam AAC 2.0", "/usr/bin/xaacenc", tool_id="xaac_enc", profile="he")
        cmd_he = enc_he.get_encode_cmd("in.wav", "out.m4a", 64, 2, 48000)
        self.assertEqual(cmd_he, ["/usr/bin/xaacenc", "-ifile:in.wav", "-ofile:out.m4a", "-br:64000", "-aot:5", "-adts:1"])

        enc_hev2 = enc.IttiamAACEncoder("Ittiam AAC 2.0", "/usr/bin/xaacenc", tool_id="xaac_enc", profile="hev2")
        cmd_hev2 = enc_hev2.get_encode_cmd("in.wav", "out.m4a", 32, 2, 48000)
        self.assertEqual(cmd_hev2, ["/usr/bin/xaacenc", "-ifile:in.wav", "-ofile:out.m4a", "-br:32000", "-aot:29", "-adts:1"])

        enc_usac = enc.IttiamAACEncoder("Ittiam AAC 2.0", "/usr/bin/xaacenc", tool_id="xaac_enc", profile="usac")
        cmd_usac = enc_usac.get_encode_cmd("in.wav", "out.m4a", 64, 2, 48000)
        self.assertEqual(cmd_usac, ["/usr/bin/xaacenc", "-ifile:in.wav", "-ofile:out.m4a", "-br:64000", "-aot:42"])
        # Ittiam USAC rows route to xaacdec because FDK misdecodes them.

        # Channel support
        ok_2ch, _ = enc_lc.supports_scenario(128, 2, 48000)
        self.assertTrue(ok_2ch)
        ok_6ch, reason_6ch = enc_lc.supports_scenario(256, 6, 48000)
        self.assertFalse(ok_6ch)
        self.assertIn("max 2 channels", reason_6ch)

        # USAC bitrates
        ok_usac_64, _ = enc_usac.supports_scenario(64, 2, 48000)
        self.assertTrue(ok_usac_64)
        ok_usac_48, reason_usac = enc_usac.supports_scenario(48, 2, 48000)
        self.assertFalse(ok_usac_48)
        self.assertIn("restricted to 64 or 96 kbps", reason_usac)

    def test_get_encoder_instance_ittiam(self):
        e1 = enc.get_encoder_instance("ittiam", binary_path="/usr/bin/xaacenc")
        self.assertIsInstance(e1, enc.IttiamAACEncoder)
        self.assertEqual(e1.binary_path, "/usr/bin/xaacenc")

        e2 = enc.get_encoder_instance("xaacenc", binary_path="/usr/bin/xaacenc")
        self.assertIsInstance(e2, enc.IttiamAACEncoder)

    def test_afconvert_rebranding(self):
        af_enc = enc.AFConvertEncoder("Apple AAC 15.3", "/usr/bin/afconvert", tool_id="afconvert", profile="lc")
        self.assertEqual(af_enc.name, "Apple AAC 15.3")

    def test_afconvert_encodes_7_1_with_the_front_side_back_layout(self):
        af = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="lc")
        self.assertTrue(af.supports_scenario(448, 8, 48000)[0])
        self.assertFalse(af.supports_scenario(448, 7, 48000)[0])
        self.assertFalse(enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="he")
                         .supports_scenario(448, 8, 48000)[0])
        cmd = af.get_encode_cmd("in.wav", "out.m4a", 448, 8, 48000)
        # AAC_7_1_B carries the back pair; MPEG_7_1_B/AAC_7_1 is the wide 7.1 and drops it.
        self.assertEqual(cmd[cmd.index("-l") + 1], "AAC_7_1_B")
        self.assertEqual(cmd[0], "/usr/bin/afconvert")

    def test_afconvert_supports_scenario(self):
        af_lc = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="lc")
        ok_lc_6ch, _ = af_lc.supports_scenario(256, 6, 44100)
        self.assertTrue(ok_lc_6ch)
        self.assertFalse(af_lc.supports_scenario(96, 6, 44100)[0])
        cmd = af_lc.get_encode_cmd("in.wav", "out.m4a", 256, 6, 44100)
        self.assertEqual(cmd[cmd.index("-l") + 1], "AAC_5_1")

        af_he = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="he")
        ok_he_2ch, _ = af_he.supports_scenario(48, 2, 44100)
        self.assertTrue(ok_he_2ch)
        ok_he_6ch, reason = af_he.supports_scenario(160, 6, 44100)
        self.assertFalse(ok_he_6ch)
        self.assertIn("max 2 channels", reason)

        ok_he_invalid, reason_he = af_he.supports_scenario(16, 2, 44100)
        self.assertFalse(ok_he_invalid)
        self.assertIn("12-32 kbps/ch", reason_he)

        af_hev2 = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="hev2")
        ok_v2_valid, _ = af_hev2.supports_scenario(32, 2, 44100)
        self.assertTrue(ok_v2_valid)
        ok_v2_invalid, reason_v2 = af_hev2.supports_scenario(64, 2, 44100)
        self.assertFalse(ok_v2_invalid)
        self.assertIn("16-48 kbps total", reason_v2)

    def test_fdkenc_replaces_fdkaac_for_the_profiles_it_has(self):
        def detect(profiles, banner, **asked):
            args = SimpleNamespace(fdkenc_bin="/bin/ls", ffmpeg_bin="/nonexistent", **asked)
            with patch.object(enc.shutil, "which", side_effect=lambda n: "/bin/ls" if n == "fdkaac" else None), \
                 patch.object(enc, "probe_version", side_effect=lambda _b, _f, patterns: next(
                     (m.group(1) for m in (re.search(p, banner) for p in patterns) if m), None)), \
                 patch.object(enc, "probe_encoder_capability",
                              side_effect=lambda e, *_, **_k: e.profile in profiles if isinstance(e, enc.FDKEncEncoder)
                              else isinstance(e, enc.FDKAACEncoder)):
                return [(e.name, e.profile) for e in enc.detect_encoders(args)]
        every = ("lc", "he", "hev2", "usac")
        new = "fdkenc (FDK AAC, AOSP 2026-08)"
        self.assertEqual(detect(every, new), [("FDK AOSP 2026-08", p) for p in every])
        self.assertEqual(len(detect(every, new, fdkaac_bin=["/bin/ls"])), 7)
        # Builds from before it had the other profiles.
        self.assertEqual(detect(("usac",), "fdkenc (1.1AOSP)"),
                         [("FDK AAC", "usac")] + [("fdkaac", p) for p in ("lc", "he", "hev2")])

    def test_apple_probe_uses_scenario_format(self):
        apple = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="hev2")
        low = scenario_at(32000, 2, 16)
        high = scenario_at(32000, 2, 64)
        names = [low, high]
        with patch.object(cd, "probe_encoder_capability", return_value=False) as probe:
            eligible = cd.supported_encoder_scenarios([apple], names)
        self.assertEqual(eligible[low], [])
        self.assertEqual(eligible[high], [])
        probe.assert_called_once_with(apple, 16, 2, 32000)

    def test_he_is_not_asked_for_more_than_the_format_holds(self):
        for profile, channels, rate, most in (("he", 2, 48000, 288), ("hev2", 2, 48000, 144), ("hev2", 2, 32000, 96),
                                              ("he", 6, 48000, 864)):
            encoder = enc.Encoder("x", "x", "x", profile)
            self.assertTrue(encoder.supports_scenario(most, channels, rate)[0])
            self.assertFalse(encoder.supports_scenario(most + 1, channels, rate)[0])
        self.assertTrue(enc.Encoder("x", "x", "x", "lc").supports_scenario(448, 2, 48000)[0])

    def test_old_apple_failures_are_not_reused(self):
        apple = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="he")
        unsupported = scenario_at(32000, 2, 16)
        supported = scenario_at(32000, 2, 48)
        eligible = {unsupported: [], supported: [apple]}
        rows = [
            {"row_key": "afconvert_he", "scenario": unsupported, "decode_valid": False},
            {"row_key": "afconvert_he", "scenario": supported, "decode_valid": False},
            {"row_key": "afconvert_he", "scenario": supported, "decode_valid": True},
        ]
        kept = cd.reusable_encoder_results(rows, [apple], list(eligible), eligible)
        self.assertEqual(kept, [rows[2]])

    def test_saved_rows_without_mos_are_run_again(self):
        apple = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="lc")
        speech = scenario_at(16000, 1, 20)
        eligible = {speech: [apple]}
        row = {"row_key": "afconvert_lc", "scenario": speech,
               "decode_valid": True, "mos": None}
        self.assertEqual(cd.reusable_encoder_results([row], [apple], list(eligible), eligible,
                                                     require_mos=True), [])

    def test_legacy_rows_need_unique_active_eligible_encoder(self):
        apple = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert", profile="he")
        unsupported = scenario_at(32000, 2, 16)
        supported = scenario_at(32000, 2, 48)
        eligible = {unsupported: [], supported: [apple]}
        rows = [
            {"tool": "Apple AAC", "profile": "he", "scenario": unsupported, "decode_valid": True},
            {"tool": "Apple AAC", "profile": "he", "scenario": supported, "decode_valid": True},
            {"tool": "Old Apple AAC", "profile": "he", "scenario": supported, "decode_valid": True},
            {"row_key": "old_apple_he", "scenario": supported, "decode_valid": True},
        ]
        kept = cd.reusable_encoder_results(rows, [apple], list(eligible), eligible)
        self.assertEqual(kept, [{**rows[1], "row_key": "afconvert_he"}])
        duplicate = enc.AFConvertEncoder("Apple AAC", "/usr/bin/afconvert",
                                         tool_id="other_afconvert", profile="he")
        self.assertEqual(cd.reusable_encoder_results([rows[1]], [apple, duplicate],
                                                      list(eligible), eligible), [])

    def test_detect_encoders_optin_variations(self):
        import argparse
        # By default, variations like PNS-off and ADTS should be omitted.
        args_default = argparse.Namespace(mode="both", faac_bin=["/usr/bin/true"], faac_lib=None,
                                          faac_bin_version="1.0.8", fdkaac_bin=None, aac_enc_bin=None,
                                          falabaac_bin=None, ffmpeg_bin=None, afconvert_bin=None)
        encs = enc.detect_encoders(args_default)
        self.assertTrue(all(not getattr(e, "pns_free", False) for e in encs))
        self.assertTrue(all(not getattr(e, "adts", False) for e in encs))

        # When opt-in flags are provided, variations should be included.
        args_variations = argparse.Namespace(mode="both", faac_bin=["/usr/bin/true"], faac_lib=None,
                                             faac_bin_version="1.0.8", fdkaac_bin=None, aac_enc_bin=None,
                                             falabaac_bin=None, ffmpeg_bin=None, afconvert_bin=None,
                                             include_encoder_variations=True)
        encs_var = enc.detect_encoders(args_variations)
        has_pns_free = any(getattr(e, "pns_free", False) for e in encs_var)
        self.assertTrue(has_pns_free)

if __name__ == "__main__":
    unittest.main()
