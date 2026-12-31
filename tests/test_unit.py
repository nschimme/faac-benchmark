"""Unit tests — no ViSQOL needed, fast."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from helpers import REPO, write_wav

sys.path.insert(0, REPO)


class TestDecodeValidate(unittest.TestCase):
    def test_clean_wav_passes(self):
        from utils import decode_validate
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "a.wav")
            write_wav(wav)
            ok, err = decode_validate(wav)
            self.assertTrue(ok, f"clean wav should pass, got: {err}")

    def test_corrupt_file_fails(self):
        from utils import decode_validate
        with tempfile.TemporaryDirectory() as td:
            bad = os.path.join(td, "bad.m4a")
            with open(bad, "wb") as f:
                f.write(b"\xff\xf1" + os.urandom(64))
            ok, err = decode_validate(bad)
            self.assertFalse(ok, "garbage should fail decode validation")
            self.assertTrue(err)


class TestSanitizeM4aEncoderTag(unittest.TestCase):
    def test_sanitize_m4a_encoder_tag_normalizes_git_hash(self):
        from utils import sanitize_m4a_encoder_tag, get_file_hash
        import hashlib

        data1 = b"\x00\x00\x00\x28\xa9too\x00\x00\x00\x20data\x00\x00\x00\x00FAAC 2.1.0 (faac-2.1-51-gc3c8f22)\x00\x00"
        data2 = b"\x00\x00\x00\x28\xa9too\x00\x00\x00\x20data\x00\x00\x00\x00FAAC 2.1.0 (faac-2.1-52-g8aebaa3)\x00\x00"

        s1 = sanitize_m4a_encoder_tag(data1)
        s2 = sanitize_m4a_encoder_tag(data2)

        self.assertEqual(len(s1), len(data1))
        self.assertEqual(len(s2), len(data2))
        self.assertEqual(hashlib.md5(s1).hexdigest(), hashlib.md5(s2).hexdigest())

        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "a.m4a")
            f2 = os.path.join(td, "b.m4a")
            with open(f1, "wb") as f:
                f.write(data1)
            with open(f2, "wb") as f:
                f.write(data2)

            h1 = get_file_hash(f1)
            h2 = get_file_hash(f2)
            self.assertEqual(h1, h2)


class TestProvenanceHash(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        td = self._td.name
        self.binp = os.path.join(td, "faac")
        with open(self.binp, "wb") as f:
            f.write(b"BIN")
        self.lib = os.path.join(td, "lib")
        with open(self.lib, "wb") as f:
            f.write(b"LIB")
        self.inp = os.path.join(td, "in.wav")
        write_wav(self.inp)

    def tearDown(self):
        self._td.cleanup()

    def _hash(self, args="--pns 2", env=None):
        from utils import calculate_provenance_hash
        return calculate_provenance_hash(self.binp, self.lib, args, self.inp, env=env or {})

    def test_deterministic(self):
        self.assertEqual(self._hash(), self._hash())

    def test_args_change_hash(self):
        self.assertNotEqual(self._hash("--pns 2"), self._hash("--pns 4"))

    def test_faac_env_changes_hash(self):
        self.assertNotEqual(self._hash(), self._hash(env={"FAAC_SBR_Q": "6"}))

    def test_unrelated_env_ignored(self):
        self.assertEqual(self._hash(), self._hash(env={"PATH": "/x"}))


class TestFAACEncodeCommands(unittest.TestCase):
    def _encoder(self, profile="auto"):
        from unittest.mock import patch
        from codec_bench.encoders import FAACEncoder
        with patch("codec_bench.encoders.is_faac_legacy", return_value=False):
            return FAACEncoder("FAAC", "faac", profile=profile)

    def test_scenario_auto_rate_control_and_throughput_he(self):
        auto = self._encoder()
        abr = auto.get_encode_cmd("in.wav", "out.m4a", 32, 2, 48000)
        self.assertNotIn("--object-type", abr)

        vbr = auto.get_encode_cmd("in.wav", "out.m4a", 32, 2, 48000,
                                  rate_control="vbr", vbr_q=50)
        self.assertEqual(vbr[vbr.index("-q") + 1], "50")
        self.assertNotIn("-b", vbr)

        cbr = auto.get_encode_cmd("in.wav", "out.m4a", 32, 2, 48000,
                                  rate_control="cbr")
        self.assertIn("--cbr", cbr)

        he = self._encoder("he").get_encode_cmd("in.wav", "out.m4a", 32, 2, 48000)
        self.assertEqual(he[he.index("--object-type") + 1], "he-aac-v1")

        hev2 = self._encoder("hev2").get_encode_cmd("in.wav", "out.m4a", 24, 2, 48000)
        self.assertEqual(hev2[hev2.index("--object-type") + 1], "he-aac-v2")

    def test_legacy_uses_w_flag(self):
        from unittest.mock import patch
        from codec_bench.encoders import FAACEncoder
        with patch("codec_bench.encoders.is_faac_legacy", return_value=True):
            cmd = FAACEncoder("FAAC", "faac").get_encode_cmd(
                "in.wav", "out.m4a", 128, 2, 48000)
        self.assertIn("-w", cmd)


class TestEncodeCommandSanity(unittest.TestCase):
    def test_scenario_rate_control_validates(self):
        from phase1_encode import validate_faac_cmd
        validate_faac_cmd(["faac", "-b", "64", "in.wav"], "abr")
        validate_faac_cmd(["faac", "-q", "80", "in.wav"], "vbr")
        validate_faac_cmd(["faac", "-b", "64", "--cbr", "in.wav"], "cbr")
        with self.assertRaises(RuntimeError):
            validate_faac_cmd(["faac", "-b", "64", "--object-type", "lc"], "abr")
        with self.assertRaises(RuntimeError):
            validate_faac_cmd(["faac", "-b", "64"], "vbr")
        with self.assertRaises(RuntimeError):
            validate_faac_cmd(["faac", "-q", "80"], "abr")
        with self.assertRaises(RuntimeError):
            validate_faac_cmd(["faac", "-b", "64"], "cbr")

    def test_only_scenarios_that_name_an_object_type_set_it(self):
        from phase1_encode import validate_faac_cmd
        cmd = ["faac", "-b", "32", "--object-type", "xhe-aac", "in.wav"]
        validate_faac_cmd(cmd, "abr", object_type="xhe-aac")
        for bad, object_type in ((cmd, None), (["faac", "-b", "32", "in.wav"], "xhe-aac"),
                                 (["faac", "-b", "32", "--object-type", "lc", "in.wav"], "xhe-aac")):
            with self.assertRaises(RuntimeError):
                validate_faac_cmd(bad, "abr", object_type=object_type)

    def test_throughput_object_type_validates(self):
        from phase1_encode import validate_faac_cmd
        validate_faac_cmd(["faac", "-b", "128", "--object-type", "lc"],
                          "abr", "_lc")
        validate_faac_cmd(["faac", "-q", "50", "--object-type", "he-aac-v1"],
                          "vbr", "_he")
        validate_faac_cmd(["faac", "-b", "32", "--object-type", "xhe-aac"],
                          "abr", "_xhe")
        with self.assertRaises(RuntimeError):
            validate_faac_cmd(["faac", "-b", "32", "--object-type", "lc"],
                              "abr", "_he")


class TestXHEScenarios(unittest.TestCase):
    def test_an_encoder_without_xhe_skips_them_and_records_that(self):
        from unittest.mock import patch
        import phase1_encode
        for capable in (False, True):
            with patch.object(phase1_encode, "probe_encoder_capability", return_value=capable), \
                 patch.object(phase1_encode, "EXTERNAL_DATA_DIR", "/nonexistent"), \
                 patch.object(phase1_encode, "get_encoder_instance") as inst, \
                 patch("builtins.print") as out:
                with patch("codec_bench.encoders.is_faac_legacy", return_value=False):
                    inst.return_value = phase1_encode.FAACEncoder("FAAC", "faac", profile="auto")
                data = phase1_encode.run_benchmark("x", scenarios="44k1_stereo_xhe_32k", faad_bin="faad")
            said = " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
            self.assertEqual(data["xhe"], capable)
            self.assertEqual("built without xHE-AAC, skipping" in said, not capable)

    def test_the_encode_names_the_object_type_and_faad_validates_it(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import phase1_encode
        with patch("codec_bench.encoders.is_faac_legacy", return_value=False):
            enc = phase1_encode.FAACEncoder("FAAC", "faac", profile="auto")
        with tempfile.TemporaryDirectory() as td, \
             patch.object(phase1_encode, "OUTPUT_DIR", td), \
             patch.object(phase1_encode, "measure_peak_ram") as run, \
             patch.object(phase1_encode, "get_audio_es_bytes", return_value=4000), \
             patch.object(phase1_encode, "ffmpeg_probe", return_value=1.0), \
             patch.object(phase1_encode, "decode_validate", return_value=(True, "")) as ffmpeg, \
             patch.object(phase1_encode, "decode_validate_faad", return_value=(False, "bad frame")) as faad:
            def encode(cmd, **_):
                open(cmd[cmd.index("-o") + 1], "wb").close()
                return SimpleNamespace(stderr=b"Object type: xHE-AAC (USAC) (MPEG-4) + TNS\n"), 1.0, 1
            run.side_effect = encode
            for name in ("44k1_stereo_xhe_32k", "44k1_stereo_128k"):
                _, row = phase1_encode.process_sample(enc, name, phase1_encode.SCENARIOS[name], "a.wav", td, "p",
                                                      {}, faad="/ci/faad")
                fixed = "xhe" in name
                self.assertEqual("--object-type" in row["cmd"], fixed)
                self.assertEqual(row["cmd"][-1], "a.wav")
                self.assertEqual(row["decode_error"], "bad frame" if fixed else None)
        self.assertEqual((ffmpeg.call_count, faad.call_count), (1, 1))
        self.assertEqual(faad.call_args.args[1], "/ci/faad")

    def test_a_baseline_without_xhe_does_not_count_against_the_candidate(self):
        import compare_results
        def clip(scenario, md5):
            return {"scenario": scenario, "filename": "a.wav", "mos": 4.0, "size": 10, "md5": md5}
        base = {"matrix": {"l": clip("44k1_stereo_128k", "a")}, "throughput": {"s_lc": 100},
                "lib_sections": {"text": 100000}, "xhe": False}
        cand = {"matrix": {"l": clip("44k1_stereo_128k", "a"), "x": clip("44k1_stereo_xhe_32k", "b")},
                "throughput": {"s_lc": 100, "s_xhe": 900}, "lib_sections": {"text": 200000}, "xhe": True}
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for name, data in (("base", base), ("cand", cand)):
                paths.append(os.path.join(td, name))
                with open(paths[-1], "w") as f:
                    json.dump(data, f)
            res = compare_results.analyze_pair(*paths)
        self.assertEqual((res["bit_exact_count"], res["comparable_cases"], res["total_cases"]), (1, 1, 2))
        self.assertEqual(res["tp_reduction"], 0)
        section = "\n".join(compare_results.render_xhe_section([res], "MOS"))
        self.assertIn("nothing to compare with yet", section)
        self.assertIn("| 44k1_stereo_xhe_32k | 1 | 4.000 | N/A |", section)
        self.assertNotIn("44k1_stereo_128k", section)
        gates = {g["name"]: g["status"] for g in res["gates"]}
        self.assertEqual(gates["footprint"], "skip")

    def test_xhe_regressions_gate_but_leave_the_headline_average_alone(self):
        import compare_results
        def side(xhe_mos, tp):
            clip = lambda s, mos: {"scenario": s, "filename": "a.wav", "mos": mos, "size": 10, "md5": str(mos),
                                   "thresh": 2.0, "bitrate": 32.0, "bitrate_target": 32}
            return {"matrix": {"l": clip("44k1_stereo_128k", 4.5), "x": clip("44k1_stereo_xhe_32k", xhe_mos)},
                    "throughput": {"s_lc": 100, "s_xhe": tp}, "xhe": True}
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for name, data in (("base", side(4.0, 100)), ("cand", side(3.5, 200))):
                paths.append(os.path.join(td, name))
                with open(paths[-1], "w") as f:
                    json.dump(data, f)
            res = compare_results.analyze_pair(*paths)
        self.assertEqual((res["mos_delta_sum"], res["mos_count"], res["tp_reduction"]), (0, 1, 0))
        self.assertTrue(res["has_regression"])
        section = "\n".join(compare_results.render_xhe_section([res], "MOS"))
        self.assertIn("| **All** | 1 | 3.500 | -0.500 |", section)
        self.assertIn("speed -100.0%", section)

    def test_a_family_leaves_them_out_and_xhe_selects_them(self):
        from config import SCENARIOS
        from utils import expand_scenario_list
        self.assertFalse(any("xhe" in n for n in expand_scenario_list("44k1_stereo,24k_mono")))
        self.assertEqual(set(expand_scenario_list("xhe")), {n for n, c in SCENARIOS.items() if c.get("object_type")})


class TestSpeechBatchDecoder(unittest.TestCase):
    def test_the_batch_decodes_with_the_scoring_decoder(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import phase2_mos
        api = SimpleNamespace(measure_batch=lambda pairs, parallel: [SimpleNamespace(moslqo=4.0) for _ in pairs])
        info = {"cfg": {"mode": "speech"}, "ref_input_path": __file__, "aac_path": "a.m4a"}
        decoder = SimpleNamespace(tool_id="faad3")
        with patch.object(phase2_mos, "get_process_visqol_python", return_value=api), \
             patch.object(phase2_mos, "get_sample_info", return_value=info), \
             patch.object(phase2_mos, "wav_conv", return_value=True) as ffmpeg, \
             patch.object(phase2_mos, "durations_match", return_value=True), \
             patch.object(phase2_mos, "decode_bitstream", return_value=True) as decode:
            res = phase2_mos.run_visqol_python_batch({"k": {}}, "", "", "", decoder=decoder)
        self.assertEqual(res, {"k": (4.0, "visqol-python")})
        self.assertEqual(ffmpeg.call_count, 1)  # the reference only
        self.assertEqual(decode.call_args.args[:2], (decoder, "a.m4a"))


class TestFdkdecPath(unittest.TestCase):
    def test_a_stale_binary_is_not_used_unless_it_was_asked_for(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import utils
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "bin"))
            os.makedirs(os.path.join(td, "scripts", "fdkdec"))
            binary, source = os.path.join(td, "bin", "fdkdec"), os.path.join(td, "scripts", "fdkdec", "fdkdec.c")
            scripts = [os.path.join(td, "scripts", n) for n in ("build_fdkdec.sh", "aosp_aac.sh")]
            for path in (binary, source, *scripts):
                with open(path, "w") as f:
                    f.write("v2")
            failed = SimpleNamespace(returncode=1, stderr="error: no libfdk-aac", stdout="")
            with patch.object(utils, "__file__", os.path.join(td, "utils.py")), \
                 patch.object(utils.subprocess, "run", return_value=failed) as build, \
                 patch.dict(os.environ):
                os.environ.pop("FDKDEC_BIN", None)
                self.assertIsNone(utils.get_fdkdec_path())
                self.assertEqual(build.call_count, 1)
                with open(binary + ".src", "w") as f:
                    f.write(utils.hashlib.sha256(b"v2" * 3).hexdigest() + "\n")
                self.assertEqual(utils.get_fdkdec_path(), binary)
                self.assertEqual(build.call_count, 1)
                with open(scripts[0], "w") as f:
                    f.write("v3")
                self.assertIsNone(utils.get_fdkdec_path())
                os.environ["FDKDEC_BIN"] = "/opt/fdkdec"
                self.assertEqual(utils.get_fdkdec_path(), "/opt/fdkdec")


class TestHarnessSanity(unittest.TestCase):
    def _result(self, rate, scenario="48k_stereo_32k", md5="a", object_type="HE-AAC"):
        cmd = ["faac", "-q", "50"] if rate == "vbr" else ["faac", "-b", "32"]
        if rate == "cbr":
            cmd.append("--cbr")
        return {"rate_control": rate, "encoder_version": "2.1.0", "matrix": {
            "clip": {"scenario": scenario, "cmd": cmd, "md5": md5,
                     "object_type": object_type}}}

    def test_valid_suite_passes(self):
        from compare_results import harness_sanity_errors
        abr = self._result("abr", md5="abr")
        vbr = self._result("vbr", md5="vbr")
        self.assertEqual(harness_sanity_errors({
            "amd64_abr_gate": (abr, abr), "amd64_vbr_gate": (vbr, vbr)}), [])

    def test_an_xhe_scenario_must_name_its_object_type(self):
        from compare_results import harness_sanity_errors
        run = self._result("abr", scenario="44k1_stereo_xhe_32k", object_type="USAC")
        self.assertTrue(any("lacks --object-type" in e for e in harness_sanity_errors({"amd64_abr_gate": (run, run)})))
        run["matrix"]["clip"]["cmd"] += ["--object-type", "xhe-aac", "a.wav"]
        self.assertEqual(harness_sanity_errors({"amd64_abr_gate": (run, run)}), [])

    def test_rate_control_or_argv_mismatch_fails(self):
        from compare_results import harness_sanity_errors
        bad = self._result("abr")
        bad["matrix"]["clip"]["cmd"] = ["faac", "-q", "50"]
        errors = harness_sanity_errors({"amd64_abr_gate": (bad, bad)})
        self.assertTrue(any("argv disagrees" in e for e in errors))

    def test_identical_rate_control_streams_fail(self):
        from compare_results import harness_sanity_errors
        abr = self._result("abr", md5="same")
        vbr = self._result("vbr", md5="same")
        errors = harness_sanity_errors({
            "amd64_abr_gate": (abr, abr), "amd64_vbr_gate": (vbr, vbr)})
        self.assertTrue(any("identical md5" in e for e in errors))

    def test_missing_he_result_fails_but_legacy_skips(self):
        from compare_results import harness_sanity_errors
        bad = self._result("abr", object_type=None)
        self.assertTrue(any("no HE-AAC" in e for e in harness_sanity_errors(
            {"amd64_abr_gate": (bad, bad)})))
        bad["encoder_version"] = "1.28"
        self.assertFalse(any("no HE-AAC" in e for e in harness_sanity_errors(
            {"amd64_abr_gate": (bad, bad)})))


class TestGateFilter(unittest.TestCase):
    def setUp(self):
        from phase1_encode import gate_filter
        self.gate_filter = gate_filter
        self.music = ["sandman.16b48k.wav", "08 velvet.wav", "x.wav", "y.wav", "z.wav"]

    def test_known_scenario_includes_fixtures(self):
        picked = self.gate_filter("48k_stereo_64k", self.music)
        self.assertIn("sandman.16b48k.wav", picked)
        self.assertIn("08 velvet.wav", picked)

    def test_unknown_scenario_returns_nonempty_subset(self):
        fb = self.gate_filter("does_not_exist", self.music)
        self.assertTrue(0 < len(fb) <= len(self.music))

    def test_empty_input_returns_empty(self):
        self.assertEqual([], self.gate_filter("48k_stereo_64k", []))


class TestScenarioMatrix(unittest.TestCase):
    """Invariants a new scenario or corpus must not break."""

    def setUp(self):
        from config import SCENARIOS, CORPORA, FAMILY_ORDER, METRIC_RATE
        self.SCENARIOS, self.CORPORA = SCENARIOS, CORPORA
        self.FAMILY_ORDER, self.METRIC_RATE = FAMILY_ORDER, METRIC_RATE

    def test_every_scenario_has_a_known_corpus(self):
        for name, cfg in self.SCENARIOS.items():
            self.assertIn(cfg["corpus"], self.CORPORA, f"{name} points at an unknown corpus")

    def test_corpus_directories_are_distinct(self):
        dirs = [c["dir"] for c in self.CORPORA.values()]
        self.assertEqual(len(dirs), len(set(dirs)), "two corpora share a directory")

    def test_scoring_rate_matches_metric_engine(self):
        # ViSQOL speech mode is 16 kHz mono and Zimtohrli is 48 kHz; any other
        # value is a rate neither engine accepts.
        for name, cfg in self.SCENARIOS.items():
            self.assertEqual(cfg["visqol_rate"], self.METRIC_RATE[cfg["mode"]],
                             f"{name} scores at a rate its engine does not accept")

    def test_speech_mode_is_mono(self):
        for name, cfg in self.SCENARIOS.items():
            if cfg["mode"] == "speech":
                self.assertEqual(cfg["channels"], 1, f"{name} scores stereo in speech mode")

    def test_he_heuristic_covers_the_lowest_scenario(self):
        # A floor would silently skip the HE entries there and compare LC only.
        from codec_bench.encoders import Encoder
        lowest = min(self.SCENARIOS.values(),
                     key=lambda c: c["bitrate"] / c["channels"])
        if lowest["rate"] >= 32000:
            self.assertTrue(Encoder("x", "x", "x", "he").supports_scenario(
                lowest["bitrate"], lowest["channels"], lowest["rate"])[0])

    def test_pending_upstream_entries_are_real_scenarios(self):
        # A stale exemption silently suppresses a genuine failure.
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from validate_scenarios import PENDING_UPSTREAM, VBR_DEAD_ZONE
        for name in set(PENDING_UPSTREAM) | VBR_DEAD_ZONE:
            self.assertIn(name, self.SCENARIOS,
                          f"{name} is exempted but no longer exists")

    def test_every_family_is_ordered(self):
        for corpus_name, corpus in self.CORPORA.items():
            self.assertIn(corpus["family"], self.FAMILY_ORDER,
                          f"{corpus_name}'s family is missing from FAMILY_ORDER")

    def test_51_surround_corpus_and_scenarios(self):
        self.assertIn("audio_51", self.CORPORA)
        c51 = self.CORPORA["audio_51"]
        self.assertEqual(c51["channels"], 6)
        self.assertEqual(c51["rate"], 44100)
        self.assertEqual(c51["family"], "44k1_51")
        self.assertIn("44k1_51", self.FAMILY_ORDER)

        scen_51 = [name for name, cfg in self.SCENARIOS.items() if cfg["corpus"] == "audio_51"]
        # One HE rung and one LC rung: enough to see the multichannel paths move.
        self.assertEqual(len(scen_51), 2)
        self.assertIn("44k1_51_96k", self.SCENARIOS)
        self.assertIn("44k1_51_448k", self.SCENARIOS)


class TestScenarioSortKey(unittest.TestCase):
    def setUp(self):
        from utils import get_scenario_sort_key
        self.key = get_scenario_sort_key

    def test_decimal_rate_name_parses(self):
        # 44k1 means 44100 Hz, not 44000.
        self.assertEqual(self.key("44k1_stereo_128k")[1], 44100)

    def test_families_stay_contiguous(self):
        # Rate outranks bitrate: 32k_stereo_48k must not land beside
        # 48k_stereo_48k just because they share a bitrate.
        from config import SCENARIOS
        order = sorted(SCENARIOS, key=self.key)
        seen, last = set(), None
        for name in order:
            fam = self.key(name)[0]
            if fam != last:
                self.assertNotIn(fam, seen, f"family {fam} is split across the ordering")
                seen.add(fam)
                last = fam

    def test_retired_scenario_name_still_parses(self):
        # Archived result JSONs still name scenarios that no longer exist.
        self.assertEqual(self.key("16k_mono_40k")[1:4], (16000, 1, 40))


class TestSelectCorpusClips(unittest.TestCase):
    def setUp(self):
        from utils import select_corpus_clips
        self.select = select_corpus_clips
        self.voip = [f"C_{c:02d}_{deg}_{talker}.wav"
                     for c in range(1, 21)
                     for deg in ("CHOP", "CLIP", "ECHO", "NOISE", "COMPSPKR")
                     for talker in ("FA", "FG", "MK", "ML")]
        self.corpus = {"max_clips": 40, "strata": r"_([A-Z]+)_([A-Z]{2})\.wav$"}

    def test_under_cap_is_untouched(self):
        files = ["b.wav", "a.wav"]
        self.assertEqual(self.select(files, {"max_clips": 40}), ["a.wav", "b.wav"])

    def test_cap_is_honoured(self):
        self.assertEqual(len(self.select(self.voip, self.corpus)), 40)

    def test_every_stratum_survives(self):
        # A prefix slice would keep only CHOP/CLIP; round-robin must not drop
        # a whole degradation type or talker.
        picked = self.select(self.voip, self.corpus)
        for deg in ("CHOP", "CLIP", "ECHO", "NOISE", "COMPSPKR"):
            self.assertTrue(any(f"_{deg}_" in f for f in picked), f"{deg} dropped")
        for talker in ("FA", "FG", "MK", "ML"):
            self.assertTrue(any(f.endswith(f"_{talker}.wav") for f in picked), f"{talker} dropped")

    def test_selection_is_deterministic(self):
        self.assertEqual(self.select(self.voip, self.corpus),
                         self.select(list(reversed(self.voip)), self.corpus))

    def test_unmatched_names_fall_back_to_a_stride(self):
        files = [f"clip_{i}.wav" for i in range(100)]
        picked = self.select(files, self.corpus)
        self.assertEqual(len(picked), 40)


class TestGateClipsSurviveCorpusCap(unittest.TestCase):
    """A corpus cap must never eat a scenario's curated gate clips.

    It did: the cap ran first and 16k_mono_voip_24k's 4 gate clips came out of
    a 48-clip stratified subset that happened to contain only one of them, so
    --gate quietly ran a single clip for that scenario.
    """

    # The real TCD-VoIP listing shape: 20 conditions x 5 degradations x 4 talkers.
    VOIP_FILES = sorted(
        f"C_{c:02d}_{deg}_{talker}.wav"
        for c in range(1, 21)
        for deg in ("CHOP", "CLIP", "COMPSPKR", "ECHO", "NOISE")
        for talker in ("FA", "FG", "MK", "ML"))

    def test_capping_first_would_lose_gate_clips(self):
        # Guards the premise: if this ever stops being true the bug cannot
        # recur and the skip below is free to be simplified away.
        from config import CORPORA, GATE_CLIPS
        from utils import select_corpus_clips
        clips = GATE_CLIPS["16k_mono_voip_24k"]
        capped = select_corpus_clips(self.VOIP_FILES, CORPORA["speech_voip_16k"])
        self.assertTrue(set(clips) - set(capped),
                        "the cap now happens to keep every gate clip; premise stale")

    def test_gate_mode_keeps_every_gate_clip(self):
        from config import GATE_CLIPS
        from phase1_encode import gate_filter
        clips = GATE_CLIPS["16k_mono_voip_24k"]
        # Gate mode passes the uncapped listing through, so gate_filter sees
        # all four curated clips.
        picked = gate_filter("16k_mono_voip_24k", self.VOIP_FILES)
        self.assertEqual(sorted(picked), sorted(clips))

    def test_phase1_skips_the_cap_in_gate_mode(self):
        import inspect
        import phase1_encode
        src = inspect.getsource(phase1_encode.run_benchmark)
        self.assertIn("if gate else select_corpus_clips", src)


class TestExpandScenarioList(unittest.TestCase):
    def setUp(self):
        from utils import expand_scenario_list
        self.expand = expand_scenario_list

    def test_family_expands_to_its_members(self):
        # Derived from config, not hardcoded: rungs get added to a family when a
        # BD-rate ladder needs a 4th point, and that must not break expansion.
        from config import SCENARIOS
        from utils import get_scenario_sort_key, scenario_family
        members = sorted((n for n in SCENARIOS
                          if scenario_family(n) == "44k1_stereo"),
                         key=get_scenario_sort_key)
        self.assertEqual(self.expand("44k1_stereo"), members)
        self.assertTrue(set(members) >= {"44k1_stereo_64k", "44k1_stereo_128k",
                                         "44k1_stereo_192k"})

    def test_scenario_name_passes_through(self):
        self.assertEqual(self.expand("48k_stereo_128k"), ["48k_stereo_128k"])

    def test_unknown_name_is_preserved_for_the_callers_warning(self):
        self.assertEqual(self.expand("nope"), ["nope"])

    def test_duplicates_are_dropped(self):
        self.assertEqual(self.expand("44k1_stereo,44k1_stereo_64k").count("44k1_stereo_64k"), 1)


class TestSweepRejectsBitrate(unittest.TestCase):
    def test_sweep_without_scenarios_fails(self):
        r = subprocess.run(
            [sys.executable, "run_benchmark.py", "n", "out.json", "--sweep", "-b=40,48"],
            cwd=REPO, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("scenario", (r.stdout + r.stderr).lower())


class TestCompareClipsRanking(unittest.TestCase):
    def test_worst_regression_reported(self):
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            a = os.path.join(td, "a.json")
            b = os.path.join(td, "b.json")
            save_results(a, {"matrix": {
                "r_c1.wav": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                             "bitrate": 64, "time": 1.0},
                "r_c2.wav": {"mos": 3.0, "scenario": "48k_stereo_64k", "filename": "c2.wav",
                             "bitrate": 64, "time": 1.0},
            }})
            save_results(b, {"matrix": {
                "r_c1.wav": {"mos": 2.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                             "bitrate": 64, "time": 1.0},
                "r_c2.wav": {"mos": 3.6, "scenario": "48k_stereo_64k", "filename": "c2.wav",
                             "bitrate": 64, "time": 1.0},
            }})
            r = subprocess.run([sys.executable, os.path.join("scripts", "compare_clips.py"), a, b],
                               cwd=REPO, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("48k_stereo_64k", r.stdout)
            self.assertIn("worst", r.stdout)


from unittest.mock import patch, MagicMock

class TestIsFaacLegacy(unittest.TestCase):
    def test_none_faac_path_returns_false(self):
        from utils import is_faac_legacy
        self.assertFalse(is_faac_legacy(None))
        self.assertFalse(is_faac_legacy(""))

    @patch("utils.safe_run")
    def test_modern_faac_advanced_help_returns_false(self, mock_safe_run):
        from utils import is_faac_legacy
        def side_effect(cmd, capture_output=True, check=False, env=None):
            res = MagicMock()
            res.returncode = 0
            if "-H" in cmd or "--help-advanced" in cmd:
                res.stdout = "Usage: faac [options] ...\n  --object-type X   Set AAC object type\n"
            else:
                res.stdout = "Usage: faac [options] ...\nBasic options: -q, -b, -o\n"
            res.stderr = ""
            return res

        mock_safe_run.side_effect = side_effect
        self.assertFalse(is_faac_legacy("/usr/bin/faac"))

    @patch("utils.os.path.exists", side_effect=lambda p: p == "/b/libfaac/libfaac.3.dylib")
    @patch("utils.subprocess.run")
    @patch("utils.sys.platform", "darwin")
    def test_find_linked_lib_follows_rpath(self, mock_run, _exists):
        from utils import find_linked_lib
        # An uninstalled Meson build links its library this way.
        listing = {
            "-L": "/b/frontend/faac:\n\t@rpath/libfaac.3.dylib (compatibility version 3.0.0)\n",
            "-l": "      cmd LC_RPATH\n  cmdsize 40\n     path @loader_path/../libfaam (offset 12)\n"
                  "      cmd LC_RPATH\n  cmdsize 40\n     path @loader_path/../libfaac (offset 12)\n",
        }
        mock_run.side_effect = lambda cmd, **kw: MagicMock(stdout=listing[cmd[1]], returncode=0)
        self.assertEqual(find_linked_lib("/b/frontend/faac", "libfaac"), "/b/libfaac/libfaac.3.dylib")

    @patch("utils.find_linked_lib", return_value=None)
    @patch("utils.safe_run")
    def test_legacy_faac_returns_true(self, mock_safe_run, mock_find_lib):
        from utils import is_faac_legacy
        res = MagicMock()
        res.returncode = 0
        res.stdout = "Usage: faac [options] ...\nOptions: -q, -b, -w, -o\n"
        res.stderr = ""
        mock_safe_run.return_value = res

        self.assertTrue(is_faac_legacy("/usr/bin/faac"))

    @patch("utils.find_linked_lib", return_value="/usr/lib/libfaac.so.0")
    @patch("utils.safe_run")
    def test_libfaac_so_0_override_returns_true(self, mock_safe_run, mock_find_lib):
        from utils import is_faac_legacy
        res = MagicMock()
        res.returncode = 0
        res.stdout = "Usage: faac [options]\n"
        res.stderr = ""
        mock_safe_run.return_value = res

        self.assertTrue(is_faac_legacy("/usr/bin/faac"))


class TestElfSectionSizes(unittest.TestCase):
    def test_nonexistent_file(self):
        from utils import get_elf_section_sizes
        res = get_elf_section_sizes("/does/not/exist")
        self.assertEqual(res, {"text": 0, "rodata": 0, "bss": 0, "data": 0})

    @patch("utils.sys.platform", "linux")
    @patch("subprocess.run")
    def test_size_a_parsing(self, mock_run):
        from utils import get_elf_section_sizes
        # Mock size -A output
        mock_res = MagicMock()
        mock_res.stdout = """/path/to/binary  :
section               size    addr
.text                 12345   1000
.rodata                5678   2000
.data                   999   3000
.bss                    111   4000
Total                 19133
"""
        mock_res.returncode = 0
        mock_run.return_value = mock_res

        with tempfile.NamedTemporaryFile() as tmp:
            res = get_elf_section_sizes(tmp.name)
            self.assertEqual(res, {"text": 12345, "rodata": 5678, "bss": 111, "data": 999})

    @patch("utils.sys.platform", "linux")
    @patch("subprocess.run")
    def test_berkeley_fallback(self, mock_run):
        from utils import get_elf_section_sizes
        # First call to size -A fails or returns empty, second call to size succeeds
        mock_res_a = MagicMock()
        mock_res_a.stdout = ""
        mock_res_a.returncode = 0

        mock_res_berkeley = MagicMock()
        mock_res_berkeley.stdout = """   text	   data	    bss	    dec	    hex	filename
  20000	   1500	    300	  21800	   5528	/path/to/binary
"""
        mock_res_berkeley.returncode = 0

        mock_run.side_effect = [mock_res_a, mock_res_berkeley]

        with tempfile.NamedTemporaryFile() as tmp:
            res = get_elf_section_sizes(tmp.name)
            self.assertEqual(res, {"text": 20000, "rodata": 0, "bss": 300, "data": 1500})
class TestFootprintGate(unittest.TestCase):
    """The footprint gate exists because lib_size was never wired to the
    verdict. These pin the verdict, not the byte counts."""

    def _run(self, base_code, cand_code, allow=0, base_fp=None, cand_fp=None):
        import compare_results as C
        C.FOOTPRINT_ALLOW = allow
        sr = {"gates": [], "has_regression": False}
        fp = {"cc": "gcc"}
        C.check_footprint(
            sr,
            {"lib_sections": {"text": base_code, "rodata": 0},
             "toolchain_fp": base_fp or fp},
            {"lib_sections": {"text": cand_code, "rodata": 0},
             "toolchain_fp": cand_fp or fp})
        C.FOOTPRINT_ALLOW = 0
        return sr

    def test_known_regression_fails(self):
        # f94a81a8: .text+.rodata 76676 -> 80180.
        sr = self._run(76676, 80180)
        self.assertEqual(sr["gates"][0]["status"], "fail")
        self.assertTrue(sr["has_regression"])

    def test_routine_growth_passes(self):
        # Largest routine commit in the 30-commit replay was +1556.
        sr = self._run(76676, 76676 + 1556)
        self.assertIn(sr["gates"][0]["status"], ("pass", "warn"))
        self.assertFalse(sr["has_regression"])

    def test_shrink_passes(self):
        sr = self._run(80180, 76676)
        self.assertEqual(sr["gates"][0]["status"], "pass")

    def test_acknowledged_growth_does_not_fail(self):
        sr = self._run(76676, 80180, allow=4000)
        self.assertEqual(sr["gates"][0]["status"], "warn")
        self.assertFalse(sr["has_regression"])

    def test_toolchain_mismatch_skips_visibly(self):
        sr = self._run(76676, 80180, base_fp={"cc": "gcc-13"},
                       cand_fp={"cc": "gcc-14"})
        self.assertEqual(sr["gates"][0]["status"], "skip")
        self.assertFalse(sr["has_regression"])
        self.assertIn("toolchain differs", sr["gates"][0]["detail"])

    def test_scope_mismatch_skips_visibly(self):
        # A four-library sum compared against a libfaac-only measurement is
        # meaningless; the gate must skip and say why, in both directions.
        import compare_results as C
        fp = {"cc": "gcc"}
        full = {"lib_sections": {"text": 300000}, "toolchain_fp": fp,
                "footprint_scope": "faac-build",
                "lib_footprint_breakdown": {"libfaac": {"text": 100000, "rodata": 0, "data": 0, "bss": 0}}}
        single = {"lib_sections": {"text": 100000}, "toolchain_fp": fp}
        for base, cand in ((single, full), (full, single)):
            sr = {"gates": [], "has_regression": False}
            C.check_footprint(sr, base, cand)
            self.assertEqual(sr["gates"][0]["status"], "skip")
            self.assertFalse(sr["has_regression"])
            self.assertIn("scope mismatch", sr["gates"][0]["detail"])
            self.assertTrue(sr["footprint_scope_mismatch"])

    def test_matching_full_scope_gates_on_the_sum(self):
        import compare_results as C
        fp = {"cc": "gcc"}
        libs = lambda t: {"libfaac": {"text": t, "rodata": 0, "data": 0, "bss": 0}}
        sr = {"gates": [], "has_regression": False}
        C.check_footprint(
            sr,
            {"lib_sections": {"text": 100000}, "toolchain_fp": fp,
             "footprint_scope": "faac-build", "lib_footprint_breakdown": libs(100000)},
            {"lib_sections": {"text": 103000}, "toolchain_fp": fp,
             "footprint_scope": "faac-build", "lib_footprint_breakdown": libs(103000)})
        self.assertEqual(sr["gates"][0]["status"], "fail")
        self.assertEqual(sr["footprint_lib_delta"], {"libfaac": 3000})


class TestFaacBuildFootprint(unittest.TestCase):
    """Discovery and summing over a meson build tree with all four libs."""

    def _fake_tree(self, td):
        # Minimal ELF ET_DYN header: magic + e_type=3 at offset 16.
        elf = b"\x7fELF\x02\x01\x01" + b"\x00" * 9 + b"\x03\x00"
        build = os.path.join(td, "build")
        for lib, names in (("libfaac", ["libfaac.so"]),
                           ("libfaad", ["libfaad.so.2"]),
                           ("libfaam", ["libfaam.so"]),
                           ("libfaar", ["libfaar.so"])):
            os.makedirs(os.path.join(build, lib), exist_ok=True)
            for n in names:
                with open(os.path.join(build, lib, n), "wb") as f:
                    f.write(elf)
            with open(os.path.join(build, lib, lib + ".a"), "wb") as f:
                f.write(b"!<arch>\nstatic, not shared")
        os.symlink("libfaac.so", os.path.join(build, "libfaac", "libfaac.so.0"))
        return build

    def test_sums_all_four_and_dedupes(self):
        from unittest.mock import patch
        import utils
        with tempfile.TemporaryDirectory() as td:
            build = self._fake_tree(td)
            sizes = {"libfaac": 100, "libfaad": 200, "libfaam": 300, "libfaar": 400}
            def fake_sections(path):
                for lib, n in sizes.items():
                    if os.path.basename(path).startswith(lib):
                        return {"text": n, "rodata": n // 10, "bss": 0, "data": n // 100}
                return {}
            with patch.object(utils, "get_section_sizes", side_effect=fake_sections):
                fp = utils.faac_build_footprint(os.path.join(build, "libfaac", "libfaac.so"))
        self.assertEqual(sorted(fp["libs"]), ["libfaac", "libfaad", "libfaam", "libfaar"])
        self.assertEqual(fp["libs"]["libfaac"]["text"], 100)  # symlink counted once
        self.assertEqual(fp["total"]["text"], 1000)
        self.assertEqual(fp["total"]["rodata"], 100)

    def test_build_dir_overrides_inference_and_system_paths_return_empty(self):
        from unittest.mock import patch
        import utils
        with tempfile.TemporaryDirectory() as td:
            build = self._fake_tree(td)
            with patch.object(utils, "get_section_sizes",
                              return_value={"text": 1, "rodata": 0, "bss": 0, "data": 0}):
                self.assertEqual(utils.faac_build_footprint("/usr/bin/faac"), {})
                self.assertEqual(utils.faac_build_footprint(None, build_dir=build)["total"]["text"], 4)
                # Inference from <root>/libfaac/libfaac.so* only.
                self.assertIn("total", utils.faac_build_footprint(
                    os.path.join(build, "libfaac", "libfaac.so")))
                self.assertEqual(utils.faac_build_footprint(
                    os.path.join(build, "libfaad", "libfaad.so.2")), {})

    def test_object_sizes_target_covers_all_four_dirs(self):
        import utils
        with tempfile.TemporaryDirectory() as td:
            build = self._fake_tree(td)
            obj = os.path.join(build, "libfaad", "frame.c.o")
            with open(obj, "wb") as f:
                f.write(b"\x00" * 64)
            with patch.object(utils, "get_section_sizes", return_value={"text": 42}):
                sizes = utils.get_object_sizes(build, target="libfaa")
            self.assertIn("libfaad/frame.c.o", sizes)


class TestThroughputGate(unittest.TestCase):
    def _run(self, base, cand, host_differs=False):
        import compare_results as C
        sr = {"gates": [], "has_regression": False}
        C.check_throughput(
            sr,
            {"throughput_samples": {"s": base}, "host_fp": {"cpu": "a"}},
            {"throughput_samples": {"s": cand},
             "host_fp": {"cpu": "b" if host_differs else "a"}})
        return sr["gates"][0]

    BASE = [1.00, 1.01, 1.02, 1.00, 1.03]

    def test_identical_passes(self):
        self.assertEqual(self._run(self.BASE, self.BASE)["status"], "pass")

    def test_large_slowdown_fails(self):
        # Pre-gate TNS cost +20.9%.
        slow = [x * 1.209 for x in self.BASE]
        self.assertEqual(self._run(self.BASE, slow)["status"], "fail")

    def test_deliberate_small_trade_warns(self):
        # Post-gate TNS cost +5.5%: visible, but not blocking.
        slow = [x * 1.055 for x in self.BASE]
        self.assertEqual(self._run(self.BASE, slow)["status"], "warn")

    def test_noisy_runner_does_not_fail_clean_change(self):
        # Same true minimum, heavy one-sided interference in both arms.
        noisy_b = [1.00, 1.5, 1.02, 2.0, 1.03]
        noisy_c = [1.00, 1.9, 1.02, 1.7, 1.03]
        self.assertEqual(self._run(noisy_b, noisy_c)["status"], "pass")

    def test_host_mismatch_skips_visibly(self):
        # A 50% slower candidate would fail loudly on a matched host. Across a
        # host boundary the comparison is meaningless, so it must skip -- and
        # say why, since a silent skip reads like a pass.
        slow = [x * 1.5 for x in self.BASE]
        g = self._run(self.BASE, slow, host_differs=True)
        self.assertEqual(g["status"], "skip")
        # Assert on the cause and the remedy, not the sentence: a flag name is
        # a stable contract where prose is not.
        self.assertIn("different machine", g["detail"])
        self.assertIn("--throughput-only", g["detail"])

    def test_cachegrind_metric_label(self):
        import compare_results as C
        sr = {"gates": [], "has_regression": False}
        C.check_throughput(
            sr,
            {"throughput_samples": {"s": [1000]}, "host_fp": {"cpu": "a"}, "throughput_metric": "cachegrind"},
            {"throughput_samples": {"s": [1000]}, "host_fp": {"cpu": "a"}, "throughput_metric": "cachegrind"})
        self.assertIn("instruction count", sr["gates"][0]["detail"])


class TestAutoBackendSelection(unittest.TestCase):
    def test_run_benchmark_calls_phase2_mos(self):
        import run_benchmark
        with patch.object(sys, "argv", ["run_benchmark.py", "name", "out.json", "--skip-encode", "--skip-stereo"]):
            with patch("subprocess.run") as mock_subproc, \
                 patch.object(run_benchmark, "resolve_scoring_decoder",
                              return_value=(MagicMock(), "ffmpeg", None)):
                try:
                    run_benchmark.main()
                except SystemExit:
                    pass
                called_phase2 = False
                for call_args in mock_subproc.call_args_list:
                    cmd = call_args[0][0]
                    if "phase2_mos.py" in str(cmd):
                        called_phase2 = True
                        self.assertNotIn("--backend", cmd)
                self.assertTrue(called_phase2)

    def test_phase2_mos_backend_routing(self):
        import phase2_mos
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=16000, ch=1)
            write_wav(deg, seconds=1, sr=16000, ch=1)

            # 16kHz should route to visqol-python
            with patch.object(phase2_mos, "get_process_visqol_python") as mock_vpython:
                mock_api = MagicMock()
                mock_api.measure.return_value = MagicMock(moslqo=4.2)
                mock_vpython.return_value = mock_api
                mos, backend = phase2_mos.score_wav_pair(ref, deg, mode_str="speech", sample_rate=16000)
                self.assertEqual(backend, "visqol-python")
                self.assertAlmostEqual(mos, 4.2)

    def test_phase2_mos_has_zimtohrli_flag(self):
        import phase2_mos
        self.assertTrue(hasattr(phase2_mos, "HAS_ZIMTOHRLI"))


class TestFaadWavConv(unittest.TestCase):
    def test_get_faad_path(self):
        from utils import get_faad_path
        p = get_faad_path()
        if p is None:
            with patch("shutil.which", return_value="/usr/bin/faad"):
                p = get_faad_path()
                self.assertEqual(p, "/usr/bin/faad")
        else:
            self.assertIsNotNone(p)
            self.assertTrue(os.path.exists(p))

    def test_wav_conv_faad_decoding(self):
        from utils import wav_conv
        import soundfile as sf
        with tempfile.TemporaryDirectory() as td:
            ref_wav = os.path.join(td, "ref.wav")
            write_wav(ref_wav, seconds=1, sr=48000, ch=2)
            m4a_path = os.path.join(td, "test.m4a")
            dec_wav = os.path.join(td, "dec.wav")

            r = subprocess.run(["ffmpeg", "-y", "-i", ref_wav, "-c:a", "aac", m4a_path],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

            ok = wav_conv(m4a_path, dec_wav, rate=48000, channels=2)
            self.assertTrue(ok)
            self.assertTrue(os.path.exists(dec_wav))

            data, sr = sf.read(dec_wav)
            self.assertEqual(sr, 48000)
            self.assertEqual(data.shape[1], 2)
            self.assertGreater(len(data), 0)

    def test_wav_conv_faad_resampling_mono(self):
        from utils import wav_conv
        import soundfile as sf
        with tempfile.TemporaryDirectory() as td:
            ref_wav = os.path.join(td, "ref.wav")
            write_wav(ref_wav, seconds=1, sr=48000, ch=2)
            m4a_path = os.path.join(td, "test.m4a")
            dec_wav = os.path.join(td, "dec_16k_mono.wav")

            r = subprocess.run(["ffmpeg", "-y", "-i", ref_wav, "-c:a", "aac", m4a_path],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

            ok = wav_conv(m4a_path, dec_wav, rate=16000, channels=1)
            self.assertTrue(ok)
            self.assertTrue(os.path.exists(dec_wav))

            data, sr = sf.read(dec_wav)
            self.assertEqual(sr, 16000)
            self.assertEqual(data.ndim, 1)

    @patch("utils._wav_conv_ffmpeg", return_value=False)
    @patch("utils._wav_conv_faad")
    def test_wav_conv_ffmpeg_fallback_to_faad(self, mock_faad, mock_ffmpeg):
        from utils import wav_conv
        mock_faad.return_value = True
        with tempfile.TemporaryDirectory() as td:
            m4a_path = os.path.join(td, "test.m4a")
            dec_wav = os.path.join(td, "dec.wav")
            with open(m4a_path, "w") as f:
                f.write("dummy")

            ok = wav_conv(m4a_path, dec_wav, rate=48000, channels=2)
            self.assertTrue(ok)
            mock_ffmpeg.assert_called_once()
            mock_faad.assert_called_once()


class TestRefWavCache(unittest.TestCase):
    """The same reference clip is scored against many scenarios that often
    share identical (rate, channels) conversion params (e.g. every
    48k_stereo_* scenario decodes its clips at 48kHz/2ch) -- ref conversion
    should be deduped across those calls, not repeated per scenario."""

    def test_same_params_reuses_conversion(self):
        from utils import get_cached_ref_wav, wav_conv
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            write_wav(ref, seconds=1, sr=48000, ch=2)
            cache_dir = os.path.join(td, "cache")
            os.makedirs(cache_dir)

            calls = []
            import utils
            orig_wav_conv = utils.wav_conv

            def counting_wav_conv(*args, **kwargs):
                calls.append(args)
                return orig_wav_conv(*args, **kwargs)

            with patch.object(utils, "wav_conv", side_effect=counting_wav_conv):
                p1 = get_cached_ref_wav(cache_dir, ref, 48000, 2)
                p2 = get_cached_ref_wav(cache_dir, ref, 48000, 2)

            self.assertEqual(len(calls), 1, "second call should hit the cache, not re-run ffmpeg")
            self.assertEqual(p1, p2)
            self.assertTrue(os.path.exists(p1))

    def test_replaced_source_is_converted_afresh(self):
        from utils import get_cached_ref_wav
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            write_wav(ref, seconds=1, sr=48000, ch=2)
            cache_dir = os.path.join(td, "cache")
            os.makedirs(cache_dir)

            p_old = get_cached_ref_wav(cache_dir, ref, 48000, 2)
            write_wav(ref, seconds=2, sr=48000, ch=2)  # same name, new content
            p_new = get_cached_ref_wav(cache_dir, ref, 48000, 2)

            self.assertNotEqual(p_old, p_new)
            self.assertGreater(os.path.getsize(p_new), os.path.getsize(p_old))

    def test_different_params_convert_separately(self):
        from utils import get_cached_ref_wav
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            write_wav(ref, seconds=1, sr=48000, ch=2)
            cache_dir = os.path.join(td, "cache")
            os.makedirs(cache_dir)

            p_stereo = get_cached_ref_wav(cache_dir, ref, 48000, 2)
            p_mono16k = get_cached_ref_wav(cache_dir, ref, 16000, 1)

            self.assertNotEqual(p_stereo, p_mono16k)
            self.assertTrue(os.path.exists(p_stereo))
            self.assertTrue(os.path.exists(p_mono16k))


class TestZimtohrliScoring(unittest.TestCase):
    """score_wav_pair's Zimtohrli branch must resample non-48kHz input and
    score stereo channels independently rather than diluting them via a
    mono downmix (Zimtohrli has no native multi-channel mode)."""

    def setUp(self):
        import phase2_mos
        self.phase2_mos = phase2_mos
        if not phase2_mos.HAS_ZIMTOHRLI:
            self.skipTest("zimtohrli not installed")

    def test_32khz_input_is_resampled_before_scoring(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=32000, ch=1)
            write_wav(deg, seconds=1, sr=32000, ch=1)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=32000)

            self.assertEqual(backend, "zimtohrli")
            self.assertIsNotNone(mos)
            self.assertGreater(mos, 1.0)

    def test_48khz_input_is_not_resampled(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=48000, ch=1)
            write_wav(deg, seconds=1, sr=48000, ch=1)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=48000)

            self.assertEqual(backend, "zimtohrli")
            self.assertIsNotNone(mos)
            self.assertGreater(mos, 1.0)

    def test_stereo_channel_only_difference_is_not_diluted(self):
        import numpy as np
        import soundfile as sf

        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=48000, ch=2)
            write_wav(deg, seconds=1, sr=48000, ch=2)

            data, sr = sf.read(deg, dtype='float32', always_2d=True)
            data[:, 1] += (np.random.RandomState(0).rand(len(data)).astype('float32') - 0.5) * 0.5
            sf.write(deg, np.clip(data, -1, 1), sr)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=48000)

            self.assertEqual(backend, "zimtohrli")
            self.assertIsNotNone(mos)
            self.assertLess(mos, 4.9)

    def test_channel_mismatch_ref_stereo_dec_mono(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=48000, ch=2)
            write_wav(deg, seconds=1, sr=48000, ch=1)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=48000)
            self.assertEqual(backend, "zimtohrli")
            self.assertIsNotNone(mos)

    def test_multi_channel_51_surround_scoring(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=44100, ch=6)
            write_wav(deg, seconds=1, sr=44100, ch=6)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=44100)

            self.assertEqual(backend, "zimtohrli")
            self.assertIsNotNone(mos)
            self.assertGreater(mos, 1.0)

    def test_score_wav_pair_empty_audio_files(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=0, sr=48000, ch=2)
            write_wav(deg, seconds=0, sr=48000, ch=2)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=48000)
            self.assertEqual(backend, "zimtohrli")
            self.assertIsNone(mos)

    def test_channel_mismatch_ref_mono_dec_stereo(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.wav")
            deg = os.path.join(td, "deg.wav")
            write_wav(ref, seconds=1, sr=48000, ch=1)
            write_wav(deg, seconds=1, sr=48000, ch=2)

            mos, backend = self.phase2_mos.score_wav_pair(ref, deg, mode_str="audio", sample_rate=48000)
            self.assertEqual(backend, "zimtohrli")
            self.assertIsNotNone(mos)


class TestCompareResultsRendering(unittest.TestCase):
    def test_summary_table_mos_delta_rendering(self):
        import compare_results as C
        metrics_with_churn = {
            "total_mos_count": 20,
            "total_mos_delta": 0.020,
            "total_clip_wins": 15,
            "total_clip_losses": 3,
            "total_regressions": 0,
            "total_reg_critical": 0,
            "total_reg_significant": 0,
            "total_reg_minor": 0,
            "worst_mos_drop": (0, "N/A"),
            "worst_bitrate_err": (0, "N/A"),
            "total_new_wins": 0,
            "total_significant_wins": 0,
            "bit_exact_percent": 85.0,
            "avg_tp_reduction": 0.0,
            "tp_details_source": [],
            "worst_tp_delta": 0.0,
            "avg_lib_chg": 0.0,
            "avg_bitrate_chg": 0.0,
            "total_bitrate_acc_count": 0,
            "total_ic_count": 0,
            "total_decode_errors": 0,
            "total_missing_mos": 0,
        }
        lines = C.render_summary_table(metrics_with_churn, "MOS", "ABR")
        avg_line = next((l for l in lines if "Avg MOS Δ" in l), None)
        self.assertIsNotNone(avg_line, "Expected Avg MOS Δ row to be present when clip movement exists")
        self.assertIn("+0.001", avg_line)
        self.assertIn("15 clips improved, 3 degraded", avg_line)

    def test_summary_table_mos_delta_omitted_for_identical(self):
        import compare_results as C
        metrics_identical = {
            "total_mos_count": 20,
            "total_mos_delta": 0.0,
            "total_clip_wins": 0,
            "total_clip_losses": 0,
            "total_regressions": 0,
            "total_reg_critical": 0,
            "total_reg_significant": 0,
            "total_reg_minor": 0,
            "worst_mos_drop": (0, "N/A"),
            "worst_bitrate_err": (0, "N/A"),
            "total_new_wins": 0,
            "total_significant_wins": 0,
            "bit_exact_percent": 100.0,
            "avg_tp_reduction": 0.0,
            "tp_details_source": [],
            "worst_tp_delta": 0.0,
            "avg_lib_chg": 0.0,
            "avg_bitrate_chg": 0.0,
            "total_bitrate_acc_count": 0,
            "total_ic_count": 0,
            "total_decode_errors": 0,
            "total_missing_mos": 0,
        }
        lines = C.render_summary_table(metrics_identical, "MOS", "ABR")
        avg_line = next((l for l in lines if "Avg MOS Δ" in l), None)
        self.assertIsNone(avg_line, "Avg MOS Δ row should be omitted for identical runs to avoid noise")

    def test_vbr_metrics_rendering_and_anomaly_detection(self):
        import compare_results as C
        vbr_metrics = {
            "total_mos_count": 10,
            "total_mos_delta": 0.0,
            "total_clip_wins": 0,
            "total_clip_losses": 0,
            "total_regressions": 0,
            "total_reg_critical": 0,
            "total_reg_significant": 0,
            "total_reg_minor": 0,
            "worst_mos_drop": (0, "N/A"),
            "worst_bitrate_err": (0, "N/A"),
            "total_new_wins": 0,
            "total_significant_wins": 0,
            "bit_exact_percent": 100.0,
            "avg_tp_reduction": 0.0,
            "tp_details_source": [],
            "worst_tp_delta": 0.0,
            "avg_lib_chg": 0.0,
            "avg_bitrate_chg": 0.0,
            "total_bitrate_acc_count": 0,
            "avg_vbr_bitrate_chg": 2.5,
            "total_vbr_bitrate_chg_count": 10,
            "vbr_anomalies": [("48k_stereo_64k: C_19_NOISE_FA.wav", 25.0)],
            "total_ic_count": 0,
            "total_decode_errors": 0,
            "total_missing_mos": 0,
        }
        lines = C.render_summary_table(vbr_metrics, "MOS", "VBR")
        content = "\n".join(lines)
        self.assertIn("VBR Bitrate Δ (vs Base)", content)
        self.assertIn("+2.50%", content)
        self.assertIn("VBR Bitrate Anomalies", content)
        self.assertIn("1 clip(s) drifted ≥15% vs Base", content)
        self.assertNotIn("Allocation Accuracy", content)
        self.assertNotIn("Allocation Bias", content)

    def test_analyze_pair_vbr_bitrate_anomaly(self):
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            base_json = os.path.join(td, "base.json")
            cand_json = os.path.join(td, "cand.json")
            save_results(base_json, {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                       "bitrate": 60.0, "time": 1.0, "rate_control_mode": "vbr"}
            }})
            save_results(cand_json, {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                       "bitrate": 75.0, "time": 1.0, "rate_control_mode": "vbr"}
            }})
            res = C.analyze_pair(base_json, cand_json)
            self.assertIsNotNone(res)
            self.assertEqual(res["rate_control_mode"], "vbr")
            self.assertEqual(len(res["vbr_anomalies"]), 1)
            self.assertIn("48k_stereo_64k: c1.wav", res["vbr_anomalies"][0][0])
            self.assertAlmostEqual(res["vbr_anomalies"][0][1], 25.0)

    def test_scenario_performance_details_block(self):
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            save_results(os.path.join(results_dir, "test_base.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0}
            }})
            save_results(os.path.join(results_dir, "test_cand.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0}
            }})
            out_file = os.path.join(td, "report.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file]):
                with self.assertRaises(SystemExit):
                    C.main()
            with open(out_file) as f:
                content = f.read()
            self.assertIn("<details><summary><b>📋 View Scenario Performance Details</b></summary>", content)
            self.assertIn("<details><summary><b>View Additional Suite Details</b></summary>", content)

    def test_consolidated_report_omits_details_blocks(self):
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            save_results(os.path.join(results_dir, "abr_base.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0, "rate_control_mode": "abr"}
            }})
            save_results(os.path.join(results_dir, "abr_cand.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0, "rate_control_mode": "abr"}
            }})
            save_results(os.path.join(results_dir, "vbr_base.json"), {"matrix": {
                "s2": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c2.wav", "bitrate": 64.0, "time": 1.0, "rate_control_mode": "vbr"}
            }})
            save_results(os.path.join(results_dir, "vbr_cand.json"), {"matrix": {
                "s2": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c2.wav", "bitrate": 64.0, "time": 1.0, "rate_control_mode": "vbr"}
            }})
            out_file = os.path.join(td, "report.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file]):
                with self.assertRaises(SystemExit):
                    C.main()
            with open(out_file) as f:
                content = f.read()
            self.assertNotIn("<details><summary><b>📋 View Scenario Performance Details</b></summary>", content)
            self.assertNotIn("<details><summary><b>View Additional Suite Details</b></summary>", content)

    def test_mermaid_charts_rendering_and_skip_graphs_option(self):
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            save_results(os.path.join(results_dir, "test_base.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0}
            }})
            save_results(os.path.join(results_dir, "test_cand.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0}
            }})

            # Test default run with Mermaid graphs enabled
            out_file = os.path.join(td, "report.md")
            summary_file = os.path.join(td, "summary.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file, "--summary-output", summary_file]):
                with self.assertRaises(SystemExit):
                    C.main()

            with open(out_file) as f:
                content = f.read()
            self.assertIn("Executive 3-Pillar Balance", content)

            # Test run with --skip-graphs flag
            out_file_no_graphs = os.path.join(td, "report_no_graphs.md")
            summary_file_no_graphs = os.path.join(td, "summary_no_graphs.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file_no_graphs, "--summary-output", summary_file_no_graphs, "--skip-graphs"]):
                with self.assertRaises(SystemExit):
                    C.main()

            with open(out_file_no_graphs) as f:
                content_no_graphs = f.read()
            self.assertNotIn("```mermaid", content_no_graphs)
            self.assertIn("Executive 3-Pillar Balance", content_no_graphs)

    def test_scope_mismatch_suppresses_footprint_delta(self):
        # A libfaac-only baseline (30 KB) against a four-library candidate
        # (537 KB) must not print the bogus cross-scope percentage anywhere.
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            save_results(os.path.join(results_dir, "test_base.json"), {
                "matrix": {"s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                                  "bitrate": 64.0, "time": 1.0}},
                "lib_size": 30000,
                "lib_sections": {"text": 25000, "rodata": 3000, "data": 2000},
                "toolchain_fp": {"cc": "gcc"}})
            save_results(os.path.join(results_dir, "test_cand.json"), {
                "matrix": {"s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                                  "bitrate": 64.0, "time": 1.0}},
                "lib_size": 537000,
                "lib_sections": {"text": 400000, "rodata": 60000, "data": 77000},
                "footprint_scope": "faac-build",
                "lib_footprint_breakdown": {"libfaac": {"text": 100000, "rodata": 0, "data": 0, "bss": 0}},
                "toolchain_fp": {"cc": "gcc"}})
            out_file = os.path.join(td, "report.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file]):
                with self.assertRaises(SystemExit):
                    C.main()
            with open(out_file) as f:
                content = f.read()
            self.assertIn("n/a (scope mismatch)", content)
            self.assertIn("Size Δ: n/a (scope mismatch)", content)
            self.assertNotIn("1690", content)  # the bogus +1690% cross-scope delta
            self.assertNotIn("⚠️ Growth", content)

    def test_matching_scope_still_shows_size_delta(self):
        import compare_results as C
        from utils import save_results
        libs = {"libfaac": {"text": 90000, "rodata": 0, "data": 0, "bss": 0}}
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            for name, lib_size in (("test_base.json", 100000), ("test_cand.json", 103000)):
                save_results(os.path.join(results_dir, name), {
                    "matrix": {"s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav",
                                      "bitrate": 64.0, "time": 1.0}},
                    "lib_size": lib_size,
                    "lib_sections": {"text": lib_size, "rodata": 0, "data": 0},
                    "footprint_scope": "faac-build",
                    "lib_footprint_breakdown": libs,
                    "toolchain_fp": {"cc": "gcc"}})
            out_file = os.path.join(td, "report.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file]):
                with self.assertRaises(SystemExit):
                    C.main()
            with open(out_file) as f:
                content = f.read()
            self.assertIn("Size Δ: +3.00%", content)
            self.assertNotIn("scope mismatch", content)

    def test_find_result_pairs_flexible_naming_and_direct_args(self):
        import compare_results as C
        import io
        with tempfile.TemporaryDirectory() as td:
            # 1. Test direct file arguments
            f_base = os.path.join(td, "my_base.json")
            f_cand = os.path.join(td, "my_cand.json")
            with open(f_base, "w") as f: f.write("{}")
            with open(f_cand, "w") as f: f.write("{}")

            pairs = C.find_result_pairs([f_base, f_cand])
            self.assertEqual(pairs, {"pair": (f_base, f_cand)})

            # 2. Test flexible hyphen and no-prefix file patterns in directory
            f_hyphen_base = os.path.join(td, "arch-base.json")
            f_hyphen_cand = os.path.join(td, "arch-cand.json")
            with open(f_hyphen_base, "w") as f: f.write("{}")
            with open(f_hyphen_cand, "w") as f: f.write("{}")

            pairs_dir = C.find_result_pairs([td])
            self.assertIn("arch", pairs_dir)
            self.assertEqual(pairs_dir["arch"], (f_hyphen_base, f_hyphen_cand))

        # 3. Test cross-matched suffixes (e.g. _base.json and _candidate.json) and leading delimiter stripping
        with tempfile.TemporaryDirectory() as td:
            f_cross_base = os.path.join(td, "_abr_base.json")
            f_cross_cand = os.path.join(td, "_abr_candidate.json")
            with open(f_cross_base, "w") as f: f.write("{}")
            with open(f_cross_cand, "w") as f: f.write("{}")

            pairs_cross = C.find_result_pairs([td])
            self.assertIn("abr", pairs_cross)
            self.assertEqual(pairs_cross["abr"], (f_cross_base, f_cross_cand))

        # 4. Test single baseline / candidate fallback with mismatched prefixes
        with tempfile.TemporaryDirectory() as td:
            f_fb_base = os.path.join(td, "run1_baseline.json")
            f_fb_cand = os.path.join(td, "run2_cand.json")
            with open(f_fb_base, "w") as f: f.write("{}")
            with open(f_fb_cand, "w") as f: f.write("{}")

            pairs_fb = C.find_result_pairs([td])
            self.assertIn("default", pairs_fb)
            self.assertEqual(pairs_fb["default"], (f_fb_base, f_fb_cand))

        # 5. Test diagnostic stderr output when no result pairs are found
        with tempfile.TemporaryDirectory() as td:
            f_dummy = os.path.join(td, "random_output.json")
            with open(f_dummy, "w") as f: f.write("{}")

            buf = io.StringIO()
            with patch.object(sys, "stderr", buf):
                res = C.find_result_pairs([td])
                self.assertEqual(res, {})

            err_msg = buf.getvalue()
            self.assertIn("No result pairs found in directory.", err_msg)
            self.assertIn("Scanned directory contained JSON file(s)", err_msg)
            self.assertIn("random_output.json", err_msg)

    def test_cases_output_and_report_reference(self):
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            save_results(os.path.join(results_dir, "test_base.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0}
            }})
            save_results(os.path.join(results_dir, "test_cand.json"), {"matrix": {
                "s1": {"mos": 3.5, "scenario": "48k_stereo_64k", "filename": "c1.wav", "bitrate": 64.0, "time": 1.0}
            }})

            out_file = os.path.join(td, "report.md")
            summary_file = os.path.join(td, "summary.md")
            cases_file = os.path.join(td, "cases.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file, "--summary-output", summary_file, "--cases-output", cases_file]):
                with self.assertRaises(SystemExit):
                    C.main()

            with open(out_file) as f:
                report_content = f.read()
            self.assertIn("cases.md", report_content)

            with open(cases_file) as f:
                cases_content = f.read()
            self.assertIn("<details><summary><b>📋 View Individual Test Cases</b></summary>", cases_content)
            self.assertIn("# Individual Test Cases Report", cases_content)
            self.assertIn("c1.wav", cases_content)
            self.assertIn("</details>", cases_content)

    def test_wins_and_opportunities_in_cases_md(self):
        import compare_results as C
        from utils import save_results
        with tempfile.TemporaryDirectory() as td:
            results_dir = os.path.join(td, "results")
            os.makedirs(results_dir)
            save_results(os.path.join(results_dir, "test_base.json"), {"matrix": {
                "s1": {"mos": 1.0, "thresh": 2.0, "scenario": "48k_stereo_64k", "filename": "win.wav", "bitrate": 64.0, "time": 1.0},
                "s2": {"mos": 3.0, "thresh": 2.0, "scenario": "48k_stereo_64k", "filename": "sigwin.wav", "bitrate": 64.0, "time": 1.0},
                "s3": {"mos": 1.5, "thresh": 2.0, "scenario": "48k_stereo_64k", "filename": "opp.wav", "bitrate": 64.0, "time": 1.0},
            }})
            save_results(os.path.join(results_dir, "test_cand.json"), {"matrix": {
                "s1": {"mos": 3.0, "thresh": 2.0, "scenario": "48k_stereo_64k", "filename": "win.wav", "bitrate": 64.0, "time": 1.0},
                "s2": {"mos": 3.5, "thresh": 2.0, "scenario": "48k_stereo_64k", "filename": "sigwin.wav", "bitrate": 64.0, "time": 1.0},
                "s3": {"mos": 1.5, "thresh": 2.0, "scenario": "48k_stereo_64k", "filename": "opp.wav", "bitrate": 64.0, "time": 1.0},
            }})

            out_file = os.path.join(td, "report.md")
            summary_file = os.path.join(td, "summary.md")
            cases_file = os.path.join(td, "cases.md")
            with patch.object(sys, "argv", ["compare_results.py", results_dir, "--output", out_file, "--summary-output", summary_file, "--cases-output", cases_file]):
                with self.assertRaises(SystemExit):
                    C.main()

            with open(out_file) as f:
                report_content = f.read()
            self.assertNotIn("**🆕 New Wins**", report_content)
            self.assertNotIn("**🌟 Significant Wins**", report_content)
            self.assertNotIn("**💡 Opportunities**", report_content)

            with open(cases_file) as f:
                cases_content = f.read()
            self.assertIn("**🆕 New Wins**", cases_content)
            self.assertIn("**🌟 Significant Wins**", cases_content)
            self.assertIn("**💡 Opportunities**", cases_content)
            self.assertIn("**All Test Cases**", cases_content)


class TestAttackCentroidShift(unittest.TestCase):
    """Ground-truth checks for transient.py's attack-centroid-shift metric,
    ported from scripts/score_transient.py's cmd_validate_centroid (ref-vs-ref
    exactness, near-total yield) plus a directional sanity check. Uses a
    synthetic click train rather than the external audio corpus so it stays
    hermetic and fast."""

    @staticmethod
    def _click_train(sr=48000, seconds=2.0, click_times_ms=(200, 500, 800, 1100, 1400, 1700)):
        import numpy as np
        n = int(sr * seconds)
        rng = np.random.default_rng(0)
        audio = rng.normal(0, 1e-4, n)
        decay = np.exp(-np.arange(500) / 50.0) * 0.9
        for t_ms in click_times_ms:
            idx = int(t_ms * 1e-3 * sr)
            audio[idx:idx + len(decay)] += decay
        return audio.astype(np.float64), sr, click_times_ms

    def test_ref_vs_ref_exact_and_full_yield(self):
        import transient
        ref, sr, click_times_ms = self._click_train()
        onsets = transient.detect_onsets(ref, sr)
        self.assertEqual(len(onsets), len(click_times_ms), "should detect every synthetic click")

        result = transient.compute_attack_centroid_shift(ref, ref, onsets, sr)
        self.assertEqual(len(result), len(onsets), "ref-vs-ref should score every onset (full yield)")
        for _, delta_ms in result:
            self.assertEqual(delta_ms, 0.0, "ref-vs-ref must read exactly 0.0 by construction")

    def test_delayed_energy_reads_positive(self):
        """A decoded copy whose post-onset energy arrives later than the
        reference should read a positive (smeared) delta at every onset."""
        import numpy as np
        import transient
        ref, sr, click_times_ms = self._click_train()
        shift = int(0.002 * sr)  # 2ms
        dec = ref.copy()
        decay = np.exp(-np.arange(500) / 50.0) * 0.9
        for t_ms in click_times_ms:
            idx = int(t_ms * 1e-3 * sr)
            dec[idx:idx + len(decay)] -= decay  # remove the on-time energy
            dec[idx + shift:idx + shift + len(decay)] += decay  # re-add it shifted later

        onsets = transient.detect_onsets(ref, sr)
        result = transient.compute_attack_centroid_shift(ref, dec, onsets, sr)
        self.assertEqual(len(result), len(onsets))
        for _, delta_ms in result:
            self.assertGreater(delta_ms, 0.0, "delayed post-onset energy should read positive (smeared)")

    def test_end_to_end_wrapper_matches_direct_call(self):
        """attack_centroid_deltas() (find_lag + align + detect + compute) on
        an unshifted ref-vs-ref pair should agree with the direct call."""
        import transient
        ref, sr, _ = self._click_train()
        deltas = transient.attack_centroid_deltas(ref, ref, sr)
        self.assertGreater(len(deltas), 0)
        for d in deltas:
            self.assertEqual(d, 0.0)


class TestCiSigntestVerdict(unittest.TestCase):
    def test_consistent_negative_deltas_verdict_decrease(self):
        import transient
        deltas = [-0.5] * 40
        lo, hi = transient.bootstrap_ci(deltas)
        p, _neg, _n = transient.sign_test_p(deltas)
        verdict = transient.ci_signtest_verdict(lo, hi, p, "decreased", "increased")
        self.assertEqual(verdict, "decreased")

    def test_sign_test_p_large_n_no_overflow(self):
        import transient
        deltas = [-0.5] * 1000
        p, neg, n = transient.sign_test_p(deltas)
        self.assertEqual(n, 1000)
        self.assertEqual(neg, 1000)
        self.assertLess(p, 1e-12)

    def test_noisy_mixed_deltas_are_inconclusive(self):
        """A CI that barely excludes zero but with no consistent per-onset
        direction must not print a confident verdict -- this is the exact
        failure mode found during Stage 1 (an ffmpeg TNS A/B run with CI
        [+0.005, +0.243] but sign-test p=0.458)."""
        import transient
        rng_deltas = ([0.6, -0.5] * 20) + [0.01]  # near 50/50 sign split
        p, _neg, _n = transient.sign_test_p(rng_deltas)
        lo, hi = 0.005, 0.243  # CI that barely excludes zero
        verdict = transient.ci_signtest_verdict(lo, hi, p, "decreased", "increased")
        self.assertIn("inconclusive", verdict)


class TestCompareEncodersLeaderboard(unittest.TestCase):
    def test_leaderboard_refactored_sections_and_worst_mos(self):
        from compare_codecs import generate_leaderboard, Encoder

        class DummyEncoder(Encoder):
            def __init__(self, name, profile):
                self.name = name
                self.profile = profile
                self.tool_id = name.lower()
                self.text_size = 1000
                self.rodata_size = 500
                self.data_size = 200

            def get_encode_cmd(self, input_path, output_path, bitrate_kbps, channels, sample_rate):
                return ["echo"]

        encoders = [
            DummyEncoder("ToolA", "lc"),
            DummyEncoder("ToolA", "he"),
            DummyEncoder("ToolA", "hev2"),
        ]

        results = [
            {
                "tool": "ToolA", "profile": "lc", "row_key": "toola_lc",
                "scenario": "48k_stereo_128k", "filename": "s1.wav", "duration": 1.0,
                "audio_duration": 10.0, "size": 1000, "actual_bitrate": 128.0,
                "target_bitrate": 128, "decode_valid": True, "decode_error": "",
                "mos": 4.2, "ic_err": 0.05, "attack_centroid_ms": [1.0]
            },
            {
                "tool": "ToolA", "profile": "he", "row_key": "toola_he",
                "scenario": "48k_stereo_32k", "filename": "s1.wav", "duration": 1.0,
                "audio_duration": 10.0, "size": 300, "actual_bitrate": 32.0,
                "target_bitrate": 32, "decode_valid": True, "decode_error": "",
                "mos": 3.8, "ic_err": 0.1, "attack_centroid_ms": [2.0]
            },
            {
                "tool": "ToolA", "profile": "hev2", "row_key": "toola_hev2",
                "scenario": "48k_stereo_16k", "filename": "s1.wav", "duration": 1.0,
                "audio_duration": 10.0, "size": 150, "actual_bitrate": 16.0,
                "target_bitrate": 16, "decode_valid": True, "decode_error": "",
                "mos": 3.1, "ic_err": 0.15, "attack_centroid_ms": [3.0]
            }
        ]

        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            scenario_list = ["48k_stereo_128k", "48k_stereo_32k", "48k_stereo_16k"]
            # patch.dict, not assignment: this used to overwrite the real
            # SCENARIOS entries for the rest of the process, so whichever test
            # ran next saw a synthetic matrix.
            import config
            fake = {n: {"mode": "audio", "corpus": "audio_48k", "bitrate": b,
                        "rate": 48000, "channels": 2, "visqol_rate": 48000}
                    for n, b in (("48k_stereo_128k", 128), ("48k_stereo_32k", 32),
                                 ("48k_stereo_16k", 16))}
            with patch.dict(config.SCENARIOS, fake):
                generate_leaderboard(encoders, results, out_md, scenario_list, skip_graphs=False)

            with open(out_md) as f:
                content = f.read()

            self.assertIn("# AAC Encoder Leaderboard", content)
            self.assertIn("### Overall Encoder Rankings", content)
            self.assertIn("## Results by Sample Rate", content)
            self.assertIn("xychart-beta", content)
            self.assertIn("#### Average MOS", content)
            self.assertIn("#### 1st Percentile MOS", content)
            self.assertIn("**LC**", content)
            self.assertIn("**HE-v1**", content)
            self.assertIn("**HE-v2**", content)
            self.assertIn("Peak RAM", content)
            self.assertIn("(BD-Rate)", content)
            self.assertNotIn("BD-rate analysis unavailable", content)

    def test_leaderboard_title_and_standard_profile_with_non_aac(self):
        from compare_codecs import generate_leaderboard, Encoder, OpusEncoder, LameEncoder

        class DummyAAC(Encoder):
            def __init__(self):
                super().__init__("FAAC", "faac", "faac", "lc")
            def get_encode_cmd(self, i, o, b, c, s):
                return ["echo"]

        aac_enc = DummyAAC()
        opus_enc = OpusEncoder("Opus", "opusenc", tool_id="opusenc")
        lame_enc = LameEncoder("LAME", "lame", tool_id="lame")

        encoders = [aac_enc, opus_enc, lame_enc]
        results = [
            {
                "tool": "FAAC", "profile": "lc", "row_key": "faac_lc",
                "scenario": "48k_stereo_128k", "filename": "s1.wav", "duration": 1.0,
                "audio_duration": 10.0, "size": 1000, "actual_bitrate": 128.0,
                "target_bitrate": 128, "decode_valid": True, "decode_error": "",
                "mos": 4.1, "ic_err": 0.05, "attack_centroid_ms": [1.0]
            },
            {
                "tool": "Opus", "profile": "standard", "row_key": "opusenc_standard",
                "scenario": "48k_stereo_128k", "filename": "s1.wav", "duration": 0.5,
                "audio_duration": 10.0, "size": 900, "actual_bitrate": 128.0,
                "target_bitrate": 128, "decode_valid": True, "decode_error": "",
                "mos": 4.5, "ic_err": 0.02, "attack_centroid_ms": [0.5]
            },
            {
                "tool": "LAME", "profile": "standard", "row_key": "lame_standard",
                "scenario": "48k_stereo_128k", "filename": "s1.wav", "duration": 0.8,
                "audio_duration": 10.0, "size": 1100, "actual_bitrate": 128.0,
                "target_bitrate": 128, "decode_valid": True, "decode_error": "",
                "mos": 3.9, "ic_err": 0.08, "attack_centroid_ms": [1.2]
            }
        ]

        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            scenario_list = ["48k_stereo_128k"]
            generate_leaderboard(encoders, results, out_md, scenario_list, skip_graphs=False)

            with open(out_md) as f:
                content = f.read()

            self.assertIn("# Audio Encoder Leaderboard", content)
            self.assertIn("**Other codecs**", content)
            self.assertIn("Opus", content)
            self.assertIn("LAME", content)


class TestOpusLameEncoderCommands(unittest.TestCase):
    def test_opusenc_command_and_ffmpeg_fallback(self):
        from compare_codecs import OpusEncoder
        op1 = OpusEncoder("Opus", "/usr/bin/opusenc", is_ffmpeg=False)
        cmd1 = op1.get_encode_cmd("in.wav", "out.opus", 128, 2, 48000)
        self.assertEqual(cmd1, ["/usr/bin/opusenc", "--hard-cbr", "--bitrate", "128", "in.wav", "out.opus"])

        op2 = OpusEncoder("Opus (FFmpeg)", "/usr/bin/ffmpeg", is_ffmpeg=True)
        cmd2 = op2.get_encode_cmd("in.wav", "out.opus", 128, 2, 48000)
        self.assertEqual(cmd2, ["/usr/bin/ffmpeg", "-y", "-i", "in.wav", "-c:a", "libopus", "-b:a", "128k", "-vbr", "off", "-ac", "2", "out.opus"])

    def test_lame_command_and_ffmpeg_fallback(self):
        from compare_codecs import LameEncoder
        lame1 = LameEncoder("LAME", "/usr/bin/lame", is_ffmpeg=False)
        cmd1 = lame1.get_encode_cmd("in.wav", "out.mp3", 128, 2, 48000)
        self.assertEqual(cmd1, ["/usr/bin/lame", "-b", "128", "-s", "48.0", "in.wav", "out.mp3"])

        lame2 = LameEncoder("LAME (FFmpeg)", "/usr/bin/ffmpeg", is_ffmpeg=True)
        cmd2 = lame2.get_encode_cmd("in.wav", "out.mp3", 128, 2, 48000)
        self.assertEqual(cmd2, ["/usr/bin/ffmpeg", "-y", "-i", "in.wav", "-c:a", "libmp3lame", "-b:a", "128k", "-ac", "2", "out.mp3"])


def _bd_record(scenario, filename, mos, bitrate, target, object_type):
    """A result-matrix record with exactly the keys bd_rate.py reads."""
    return {
        "scenario": scenario, "filename": filename, "mos": mos,
        "bitrate": bitrate, "bitrate_target": target,
        "object_type": object_type, "decode_error": "",
    }


def _bd_ladder(scenario_targets, clips, mos_rows, bitrate_scale=1.0, object_type="lc"):
    """A flat result matrix for one ladder: one scenario per rung, one row of
    MOS values per clip (indexed positionally, same order as scenario_targets).
    Bitrate is the rung's target scaled by bitrate_scale, so a candidate that
    needs more/fewer bits for identical quality is a one-line change."""
    matrix = {}
    for i, (scen, target) in enumerate(scenario_targets):
        for clip, row in zip(clips, mos_rows):
            key = f"{scen}|{clip}"
            matrix[key] = _bd_record(scen, clip, row[i], target * bitrate_scale, target, object_type)
    return matrix


class TestBdRateSelfCheck(unittest.TestCase):
    def test_self_check_is_zero(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import self_check
        scenario_targets = [("bdcorp_16", 16), ("bdcorp_24", 24), ("bdcorp_32", 32),
                            ("bdcorp_48", 48), ("bdcorp_64", 64)]
        clips = ["c1.wav", "c2.wav", "c3.wav"]
        mos_rows = [
            [2.60, 3.00, 3.40, 3.80, 4.10],
            [2.70, 3.10, 3.50, 3.85, 4.15],
            [2.50, 2.95, 3.35, 3.75, 4.05],
        ]
        matrix = _bd_ladder(scenario_targets, clips, mos_rows)
        worst, _out = self_check(matrix)
        # Identical curves must integrate to identical areas whatever the
        # interpolant does in between -- see self_check()'s own docstring.
        self.assertLess(worst, 1e-9)


class TestBdRateDirection(unittest.TestCase):
    """Pins the sign convention: positive = candidate needs more bits = worse."""

    SCENARIO_TARGETS = [("bdcorp_16", 16), ("bdcorp_24", 24), ("bdcorp_32", 32),
                        ("bdcorp_48", 48), ("bdcorp_64", 64)]
    CLIPS = ["c1.wav", "c2.wav", "c3.wav"]
    MOS_ROWS = [
        [2.60, 3.00, 3.40, 3.80, 4.10],
        [2.70, 3.10, 3.50, 3.85, 4.15],
        [2.50, 2.95, 3.35, 3.75, 4.05],
    ]

    def _means(self, bitrate_scale):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import analyze
        base = _bd_ladder(self.SCENARIO_TARGETS, self.CLIPS, self.MOS_ROWS)
        cand = _bd_ladder(self.SCENARIO_TARGETS, self.CLIPS, self.MOS_ROWS,
                          bitrate_scale=bitrate_scale)
        out = analyze(base, cand)
        means = [seg["stats"]["mean"] for seg in out["segments"] if seg["stats"]]
        self.assertTrue(means, "expected at least one scored segment")
        return means

    def test_more_bits_at_equal_mos_is_positive(self):
        for m in self._means(1.10):
            self.assertGreater(m, 0)
            self.assertAlmostEqual(m, 10.0, delta=0.5)

    def test_fewer_bits_at_equal_mos_is_negative(self):
        for m in self._means(0.90):
            self.assertLess(m, 0)
            self.assertAlmostEqual(m, -10.0, delta=0.5)


class TestBdRateDominance(unittest.TestCase):
    """A candidate with fewer bits and higher MOS at every rung is never worse.

    Real rungs from nschimme/faac#595's 44.1 kHz VBR ladder (Severance): the
    old least-squares cubic scored this +11.8%.
    """

    def test_dominating_candidate_is_not_positive(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import bd_rate_curve
        base = [(66.8, 4.5040), (123.1, 4.8745), (148.0, 4.9244),
                (170.6, 4.9501), (213.7, 4.9747)]
        cand = [(65.4, 4.5100), (120.0, 4.8848), (144.9, 4.9355),
                (167.4, 4.9627), (210.7, 4.9814)]
        bd = bd_rate_curve(base, cand)
        self.assertIsNotNone(bd)
        self.assertLess(bd, 0)

    def test_uneven_three_rung_top_win_is_negative(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import bd_rate_curve
        # Lower rungs identical across a wide gap; only the top rung improves.
        # PCHIP coupled the flatter upper slope into the lower interval and
        # scored this +13.77% (nschimme/faac#285 audio_32k/HE-AAC v1).
        base = [(16.0, 2.50), (48.0, 4.10), (64.0, 4.28)]
        cand = [(16.0, 2.50), (48.0, 4.10), (64.0, 4.55)]
        bd = bd_rate_curve(base, cand)
        self.assertIsNotNone(bd)
        self.assertLess(bd, 0.0)

    def test_non_monotone_middle_rung_dominance(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import bd_rate_curve
        base = [(16.0, 3.00), (48.0, 2.99), (64.0, 4.00)]
        cand = [(16.0, 3.00), (48.0, 3.01), (64.0, 4.00)]
        bd = bd_rate_curve(base, cand)
        self.assertIsNotNone(bd)
        self.assertLess(bd, 0.0)
        bd_rev = bd_rate_curve(cand, base)
        self.assertIsNotNone(bd_rev)
        self.assertGreater(bd_rev, 0.0)

        cand_better = [(16.0, 3.00), (48.0, 3.01), (64.0, 4.10)]
        bd_better = bd_rate_curve(base, cand_better)
        self.assertIsNotNone(bd_better)
        self.assertLess(bd_better, 0.0)
        bd_better_rev = bd_rate_curve(cand_better, base)
        self.assertIsNotNone(bd_better_rev)
        self.assertGreater(bd_better_rev, 0.0)

    def test_paired_rate_reordering_dominance(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import bd_rate_curve
        # Closely spaced rungs where candidate actual bitrates invert order
        # (132.95 > 131.88) while dominating base at every rung.
        base = [(64.0, 3.50), (134.88, 4.40), (136.08, 4.20), (180.0, 4.80)]
        cand = [(63.0, 3.55), (132.95, 4.42), (131.88, 4.25), (178.0, 4.85)]
        bd = bd_rate_curve(base, cand)
        bd_rev = bd_rate_curve(cand, base)
        self.assertIsNotNone(bd)
        self.assertIsNotNone(bd_rev)
        self.assertLessEqual(bd, 0.0)
        self.assertGreaterEqual(bd_rev, 0.0)

    def test_candidate_drop_below_cheaper_rung_is_positive(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import bd_rate_curve
        # 48k drops from 4.10 to 2.40 (below 16k's 2.50): must count as a loss.
        base_48 = [(16.0, 2.50), (48.0, 4.10), (64.0, 4.28)]
        cand_48 = [(16.0, 2.50), (48.0, 2.40), (64.0, 4.28)]
        bd_48 = bd_rate_curve(base_48, cand_48)
        self.assertIsNotNone(bd_48)
        self.assertGreater(bd_48, 0.0)

        # 128k drops from 4.50 to 4.39 (below 96k's 4.40): must count as a loss.
        base_128 = [(64.0, 4.20), (96.0, 4.40), (128.0, 4.50), (160.0, 4.70)]
        cand_128 = [(64.0, 4.20), (96.0, 4.40), (128.0, 4.39), (160.0, 4.70)]
        bd_128 = bd_rate_curve(base_128, cand_128)
        self.assertIsNotNone(bd_128)
        self.assertGreater(bd_128, 0.0)

    def test_non_monotone_top_rung_is_not_fatal(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import bd_rate_curve
        # The top rung scores below the one under it (saturation noise).
        base = [(64, 4.30), (96, 4.70), (128, 4.90), (160, 4.89)]
        cand = [(64 * 1.05, 4.30), (96 * 1.05, 4.70), (128 * 1.05, 4.90), (160 * 1.05, 4.89)]
        self.assertAlmostEqual(bd_rate_curve(base, cand), 5.0, delta=0.01)


class TestBdRateImplausibleClips(unittest.TestCase):
    RATES = (16.0, 96.0, 128.0)
    GOOD = (2.50, 4.10, 4.28)
    COLLAPSED = (2.50, 2.40, 4.28)

    def _gate(self, base_mos, cand_mos):
        import compare_results as cr

        def matrix(clips):
            return {"matrix": {f"s{r:.0f}_{fn}": {
                "scenario": f"s_{r:.0f}k", "filename": fn, "mos": m, "bitrate": r,
                "bitrate_target": r, "object_type": "LC"}
                for fn, mos in clips.items() for r, m in zip(self.RATES, mos)}}
        suite = {"gates": [], "has_regression": False}
        with patch.object(cr, "ENABLED_GATES", None):
            cr.check_bd_rate(suite, matrix(base_mos), matrix(cand_mos))
        return suite["gates"][0], suite["bd_rate_notes"]

    def test_quiet_when_nothing_is_left_out(self):
        clips = {"a.wav": self.GOOD, "b.wav": self.GOOD}
        gate, notes = self._gate(clips, clips)
        self.assertEqual(gate["status"], "pass")
        self.assertNotIn("left out", gate["detail"])
        self.assertEqual(notes, [])

    def test_large_loss_warns_and_names_the_clip(self):
        gate, notes = self._gate({"a.wav": self.GOOD, "b.wav": self.GOOD},
                                 {"a.wav": self.GOOD, "b.wav": self.COLLAPSED})
        self.assertEqual(gate["status"], "warn")
        self.assertIn("1 clip(s) worse", gate["detail"])
        self.assertEqual(len(notes), 1)
        self.assertIn("b.wav +", notes[0])

    def test_loss_on_every_clip_warns_instead_of_skipping(self):
        gate, _ = self._gate({"b.wav": self.GOOD}, {"b.wav": self.COLLAPSED})
        self.assertEqual(gate["status"], "warn")


class TestBdRateSegmentation(unittest.TestCase):
    def test_object_types_split_into_separate_ladders(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import find_ladders, index_by_scenario

        # Deliberately out of alphabetical order (b, d, c, a) so a pass means
        # find_ladders sorted by target bitrate, not by scenario name.
        he_targets = [("segcorp_b", 16), ("segcorp_d", 24),
                      ("segcorp_c", 32), ("segcorp_a", 40)]
        lc_targets = [("segcorp_64", 64), ("segcorp_96", 96),
                      ("segcorp_128", 128), ("segcorp_160", 160)]
        clips = ["c1.wav", "c2.wav", "c3.wav"]
        he_mos = [
            [2.60, 3.00, 3.40, 3.80],
            [2.70, 3.10, 3.50, 3.85],
            [2.50, 2.95, 3.35, 3.75],
        ]
        lc_mos = [
            [3.90, 4.00, 4.10, 4.20],
            [3.92, 4.02, 4.12, 4.22],
            [3.88, 3.98, 4.08, 4.18],
        ]

        base = {}
        base.update(_bd_ladder(he_targets, clips, he_mos, object_type="he"))
        base.update(_bd_ladder(lc_targets, clips, lc_mos, object_type="lc"))
        # One rung the two builds disagree about -- must be excluded from
        # every ladder rather than averaged through (see find_ladders' own
        # comment: #454's 48k_stereo HE->LC pooling halved the real loss).
        disputed = [("segcorp_disputed", 50)]
        disputed_mos = [[3.5], [3.5], [3.5]]
        base.update(_bd_ladder(disputed, clips, disputed_mos, object_type="he"))

        cand = dict(base)
        cand.update(_bd_ladder(disputed, clips, disputed_mos, object_type="lc"))

        base_by_scen = index_by_scenario(base)
        cand_by_scen = index_by_scenario(cand)
        ladders, notes = find_ladders(base_by_scen, cand_by_scen)

        self.assertEqual(len(ladders), 2)
        by_ot = {lad["object_type"]: lad for lad in ladders}
        self.assertEqual(set(by_ot), {"he", "lc"})
        self.assertEqual(by_ot["he"]["rungs"],
                         ["segcorp_b", "segcorp_d", "segcorp_c", "segcorp_a"])
        self.assertEqual(by_ot["lc"]["rungs"],
                         ["segcorp_64", "segcorp_96", "segcorp_128", "segcorp_160"])
        self.assertTrue(any("segcorp_disputed" in n for n in notes),
                        f"expected a note naming the disputed scenario, got: {notes}")


class TestBdRateMinRungs(unittest.TestCase):
    def test_ladder_below_min_rungs_is_skipped(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import find_ladders, index_by_scenario, MIN_RUNGS
        scenario_targets = [("mincorp_16", 16), ("mincorp_24", 24)]
        clips = ["c1.wav"]
        mos_rows = [[2.60, 3.00]]
        base = _bd_ladder(scenario_targets, clips, mos_rows, object_type="lc")
        cand = dict(base)

        base_by_scen = index_by_scenario(base)
        cand_by_scen = index_by_scenario(cand)
        ladders, notes = find_ladders(base_by_scen, cand_by_scen)

        # Ladders below MIN_RUNGS (e.g. 2 rungs when MIN_RUNGS=3) are skipped.
        self.assertEqual(ladders, [])
        self.assertTrue(
            any("2 rung" in n and str(MIN_RUNGS) in n for n in notes),
            f"expected a skip note citing the rung count, got: {notes}")

    def test_three_rung_ladder_is_scored(self):
        sys.path.insert(0, os.path.join(REPO, "scripts"))
        from bd_rate import analyze
        scenario_targets = [("mincorp_16", 16), ("mincorp_24", 24), ("mincorp_32", 32)]
        clips = ["c1.wav"]
        mos_rows = [[2.60, 3.00, 3.40]]
        base = _bd_ladder(scenario_targets, clips, mos_rows, object_type="lc")
        cand = _bd_ladder(scenario_targets, clips, mos_rows, bitrate_scale=1.10, object_type="lc")

        out = analyze(base, cand)
        self.assertEqual(len(out["segments"]), 1)
        seg = out["segments"][0]
        self.assertAlmostEqual(seg["stats"]["mean"], 10.0, delta=1.0)


class TestRenderJobSummary(unittest.TestCase):
    def test_render_job_summary_abr(self):
        from render_job_summary import render_job_summary
        data = {
            "name": "amd64_abr_cand",
            "sha": "1234567890abcdef",
            "faac_git_sha": "fedcba9876543210",
            "lib_size": 150000,
            "lib_text_size": 100000,
            "lib_rodata_size": 30000,
            "lib_data_size": 20000,
            "lib_bss_size": 5000,
            "frontend_size": 50000,
            "matrix": {
                "48k_stereo_128k_c1.wav": {
                    "scenario": "48k_stereo_128k",
                    "filename": "c1.wav",
                    "mos": 4.25,
                    "bitrate": 127.5,
                    "expected_bitrate": 128.0,
                    "rate_control_mode": "abr",
                    "decode_error": None
                },
                "48k_stereo_64k_c1.wav": {
                    "scenario": "48k_stereo_64k",
                    "filename": "c1.wav",
                    "mos": 3.85,
                    "bitrate": 65.0,
                    "expected_bitrate": 64.0,
                    "rate_control_mode": "abr",
                    "decode_error": None
                }
            },
            "throughput": {"overall": 1234567},
            "throughput_metric": "cachegrind"
        }
        summary = render_job_summary(data)
        self.assertIn("<details><summary><b>📊 Benchmark Job Details: amd64_abr_cand</b></summary>", summary)
        self.assertIn("Benchmark Job Summary: amd64_abr_cand", summary)
        self.assertIn("12345678", summary)
        self.assertIn("</details>", summary)
        self.assertIn("ROM Footprint", summary)
        self.assertIn("ABR Mode", summary)
        self.assertIn("Overall Average MOS", summary)
        self.assertIn("4.050 / 5.000", summary)
        self.assertIn("48k_stereo_128k", summary)
        self.assertIn("1,234,567 I-refs", summary)
        self.assertIn("✅ Clean", summary)

    def test_render_job_summary_vbr_and_decode_errors(self):
        from render_job_summary import render_job_summary
        data = {
            "sha": "abcdef1234567890",
            "lib_size": 150000,
            "matrix": {
                "48k_stereo_128k_c1.wav": {
                    "scenario": "48k_stereo_128k",
                    "filename": "c1.wav",
                    "mos": 4.10,
                    "bitrate": 130.0,
                    "expected_bitrate": 128.0,
                    "rate_control_mode": "vbr",
                    "decode_error": "corrupt header"
                }
            }
        }
        summary = render_job_summary(data, name_override="amd64_vbr_cand")
        self.assertIn("Benchmark Job Summary: amd64_vbr_cand", summary)
        self.assertIn("VBR Mode", summary)
        self.assertIn("1 / 1", summary)
        self.assertIn("❌ 1 decode err", summary)

    def test_render_job_summary_unpaired_bitrate_samples(self):
        from render_job_summary import render_job_summary
        data = {
            "name": "unpaired_test",
            "matrix": {
                "s1_c1.wav": {
                    "scenario": "48k_stereo_128k",
                    "filename": "c1.wav",
                    "expected_bitrate": 128.0,
                    "bitrate": 128.0,
                    "rate_control_mode": "abr"
                },
                "s1_c2.wav": {
                    "scenario": "48k_stereo_128k",
                    "filename": "c2.wav",
                    "expected_bitrate": 128.0,
                    "bitrate": None,
                    "rate_control_mode": "abr"
                }
            }
        }
        summary = render_job_summary(data)
        self.assertIn("Mean Bitrate**: `128.00 kbps` (Target: `128.00 kbps`", summary)

    def test_render_job_summary_partial_run(self):
        from render_job_summary import render_job_summary
        data = {
            "name": "footprint_only_run",
            "lib_size": 150000,
            "matrix": {}
        }
        summary = render_job_summary(data)
        self.assertIn("Code Footprint", summary)
        self.assertIn("No encoding matrix executed in this run", summary)



class LagSearchWindowTests(unittest.TestCase):
    """The alignment lag is searched within the codec-delay window only."""

    def test_far_peak_does_not_win(self):
        from utils import best_lag
        n, sr = 3 * 48000, 48000
        corr = np.zeros(2 * n - 1)
        corr[(n - 1) + 95038] = 10.0   # a repeat of periodic music, two seconds off
        corr[(n - 1) - 960] = 9.0      # the real alignment
        self.assertEqual(best_lag(corr, n, sr), -960)

    def test_measure_delay_offset_finds_a_codec_sized_delay(self):
        from utils import measure_delay_offset
        import soundfile as sf
        rng = np.random.default_rng(1)
        ref = rng.standard_normal(48000 * 3).astype("float32") * 0.1
        dec = np.concatenate([np.zeros(960, dtype="float32"), ref[:-960]])
        with tempfile.TemporaryDirectory() as td:
            r, d = os.path.join(td, "r.wav"), os.path.join(td, "d.wav")
            sf.write(r, ref, 48000)
            sf.write(d, dec, 48000)
            # Negative: the decode starts later, as the scorer reads the lag.
            self.assertEqual(measure_delay_offset(r, d)[0], -960)


class ScoringDecoderResolutionTests(unittest.TestCase):
    """Auto scoring uses the supplied or local merged FAAD3 build."""

    def _fake_faad(self, td, banner):
        path = os.path.join(td, "faad")
        with open(path, "w") as f:
            f.write("#!/bin/sh\necho '%s'\n" % banner)
        os.chmod(path, 0o755)
        return path

    def test_auto_uses_the_runs_own_faad3(self):
        from codec_bench import decoders
        with tempfile.TemporaryDirectory() as td:
            faad3 = self._fake_faad(td, "FAAD 3.0 decoder")
            with patch.object(decoders, "default_faad3_path", return_value="/built/faad"):
                inst, dec_type, dec_bin = decoders.resolve_scoring_decoder("auto", faad3)
            self.assertTrue(inst.is_faad3)
            self.assertEqual((dec_type, dec_bin), ("faad", faad3))

    def test_auto_defaults_to_faad3_and_does_not_fall_back_to_legacy_faad2(self):
        from codec_bench import decoders
        with tempfile.TemporaryDirectory() as td:
            faad2 = self._fake_faad(td, "FAAD2 2.11.4")
            with patch.object(decoders, "default_faad3_path", return_value="/built/faad"):
                for provided in (None, faad2):
                    _, dec_type, dec_bin = decoders.resolve_scoring_decoder("auto", provided)
                    self.assertEqual((dec_type, dec_bin), ("faad", "/built/faad"))

    def test_explicit_decoder_is_used_as_given(self):
        from codec_bench import decoders
        with patch.object(decoders, "default_faad3_path", side_effect=AssertionError("not needed")):
            _, dec_type, dec_bin = decoders.resolve_scoring_decoder("ffmpeg", None)
        self.assertEqual((dec_type, dec_bin), ("ffmpeg", None))


def _box(kind, payload=b""):
    import struct
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


class GaplessTagTests(unittest.TestCase):
    def _mp4(self, elst, smpb, decoy=False):
        trak = _box(b"trak", _box(b"edts", _box(b"elst", b"\0" * 16)) if elst else _box(b"tkhd", b"\0" * 8))
        udta = _box(b"udta", _box(b"meta", _box(b"ilst", b"----iTunSMPB" if smpb else b"")))
        mdat = _box(b"mdat", b"iTunSMPB" if decoy else b"")
        return _box(b"ftyp", b"M4A ") + _box(b"moov", trak + udta) + mdat

    def _tags(self, data):
        from gapless import mp4_gapless_tags
        with tempfile.NamedTemporaryFile(suffix=".m4a") as f:
            f.write(data)
            f.flush()
            return mp4_gapless_tags(f.name)

    def test_reads_both_tags(self):
        self.assertEqual(self._tags(self._mp4(True, True)), {"elst": True, "itunsmpb": True})

    def test_a_stream_without_tags_reads_as_untagged(self):
        self.assertEqual(self._tags(self._mp4(False, False)), {"elst": False, "itunsmpb": False})

    def test_media_data_cannot_fake_a_tag(self):
        self.assertFalse(self._tags(self._mp4(False, False, decoy=True))["itunsmpb"])


class GaplessLagTests(unittest.TestCase):
    """The lag estimator finds a known shift in a bass-heavy, band-limited decode."""

    RATE = 48000

    def _pair(self, shift, seconds=3, bass_skew=0):
        rng = np.random.default_rng(7)
        n = self.RATE * seconds
        t = np.arange(n) / self.RATE
        body = rng.standard_normal(n)
        bass = 40 * np.sin(2 * np.pi * 55 * t) + 25 * np.sin(2 * np.pi * 82 * t)
        ref = body + bass
        # What a 16 kbps decode keeps: the broadband content low-passed, the bass line
        # displaced by the codec's low-frequency phase error.
        spec = np.fft.rfft(np.roll(body, -shift))
        spec[int(4000 * n / self.RATE):] = 0
        dec = np.fft.irfft(spec, n) + np.roll(bass, -shift - bass_skew) + 0.3 * rng.standard_normal(n)
        return ref, dec

    def test_finds_known_shifts(self):
        from gapless import phat_lag
        for shift in (0, 37, -89, 2112):
            ref, dec = self._pair(shift)
            self.assertEqual(phat_lag(ref, dec, self.RATE), shift, shift)

    def test_follows_the_content_not_the_bass_line(self):
        from gapless import phat_lag
        from utils import best_lag
        import scipy.signal
        ref, dec = self._pair(37, bass_skew=300)
        self.assertEqual(phat_lag(ref, dec, self.RATE), 37)
        corr = scipy.signal.correlate(ref / ref.std(), dec / dec.std(), mode="full")
        self.assertNotEqual(best_lag(corr, len(ref), self.RATE), 37)    # the control: plain correlation is fooled

    def test_does_not_depend_on_which_window_is_measured(self):
        from gapless import phat_lag
        ref, dec = self._pair(0, seconds=9)
        lags = [phat_lag(ref[o:o + 3 * self.RATE], dec[o:o + 3 * self.RATE], self.RATE)
                for o in (0, 3 * self.RATE, 6 * self.RATE)]
        self.assertTrue(all(abs(v) <= 2 for v in lags), lags)


class GaplessProbeTests(unittest.TestCase):
    """The delay is read from a synthetic probe, per channel, by magnitude, and reduced by median."""
    RATE = 48000

    def _probe(self):
        from gapless import make_probe
        return make_probe(self.RATE, 2, seconds=6).astype(np.float64)

    @staticmethod
    def _delay(x, n):
        return np.concatenate([np.zeros((n, x.shape[1])), x])[:len(x)] if n >= 0 else x[-n:]

    def test_a_silent_decode_is_a_failure_not_a_zero_lag(self):
        from gapless import probe_lag
        ref = self._probe()
        with self.assertRaises(RuntimeError):
            probe_lag(ref, np.zeros_like(ref), self.RATE)

    def test_the_probe_is_seeded_and_differs_per_channel(self):
        from gapless import make_probe
        a, b = make_probe(self.RATE, 2, seconds=4), make_probe(self.RATE, 2, seconds=4)
        self.assertTrue(np.array_equal(a, b))
        self.assertFalse(np.array_equal(a[:, 0], a[:, 1]))
        self.assertEqual(make_probe(16000, 1, seconds=2).shape, (32000, 1))

    def test_reads_known_shifts_on_every_channel(self):
        from gapless import probe_lag
        ref = self._probe()
        for shift in (0, 37, 1024, 1337, 4096, -700):
            lags = [lag for lag, _ in probe_lag(ref[:len(ref) - 5000], self._delay(ref, shift)[:len(ref) - 5000], self.RATE)]
            self.assertEqual(lags, [-shift, -shift], shift)

    def test_an_inverted_channel_still_reads_its_delay_with_its_sign(self):
        from gapless import probe_lag
        ref = self._probe()
        dec = self._delay(ref, 500)
        dec[:, 1] *= -1
        (l0, p0), (l1, p1) = probe_lag(ref, dec, self.RATE)
        self.assertEqual((l0, l1, p0, p1), (-500, -500, 1, -1))

    def test_one_odd_channel_does_not_move_the_configuration_delay(self):
        from gapless import config_lag
        self.assertEqual(config_lag([(0, 1), (0, 1), (0, 1), (621, 1), (0, 1), (0, 1)]), 0.0)    # a 5.1 LFE
        self.assertEqual(config_lag([(-11, 1), (12, 1)]), 0.5)                                    # core phase error
        self.assertEqual(config_lag([(-470, 1), (-470, 1)]), -470.0)                               # a real delay

    def test_the_profile_kind_tells_he_v1_from_v2(self):
        import gapless
        from unittest import mock
        for line, kind in (("  Profile:   AAC-LC", "LC"), ("  Profile:   HE-AAC v1 (AAC-LC + SBR)", "HE1"),
                           ("  Profile:   HE-AAC v2 (AAC-LC + SBR + PS)", "HE2"),
                           ("  Profile:   xHE-AAC (USAC)", "XHE")):
            with mock.patch.object(gapless.subprocess, "run", return_value=mock.Mock(stdout=line + "\n", stderr="")):
                self.assertEqual(gapless.profile_kind("x.m4a", "faad"), kind)
        for name, kind in (("Low Complexity", "LC"), ("HE-AAC v1", "HE1"), ("HE-AAC v2", "HE2"), ("USAC", "XHE"), ("xHE-AAC", "XHE"), (None, None), ("", None)):
            self.assertEqual(gapless.object_kind(name), kind)

    def test_the_probe_uses_the_given_encoder_not_the_stored_command(self):
        import gapless
        with self.assertRaisesRegex(RuntimeError, "encoder not found: /no/such/faac"):
            gapless.measure_config(["faac", "-b", "64", "in.wav"], 48000, 2, "faad", "LC", "/no/such/faac")

    def test_a_build_that_writes_no_tags_makes_no_claim_to_hold_it_to(self):
        import gapless, stat, tempfile
        with tempfile.TemporaryDirectory() as td:
            exe = os.path.join(td, "faac")
            with open(exe, "w") as f:
                f.write('#!/bin/sh\nwhile [ "$1" != "-o" ]; do shift; done\n: > "$2"\n')
            os.chmod(exe, os.stat(exe).st_mode | stat.S_IEXEC)
            res = gapless.measure_config(["faac", "-b", "64", "in.wav"], 16000, 1, "faad", None, exe)
        self.assertEqual((res["lag"], res["elst"], res["itunsmpb"]), (None, False, False))

    def test_a_decode_missing_the_probe_band_cannot_read_a_delay_by_accident(self):
        from gapless import probe_lag
        ref = self._probe()
        quiet = np.random.default_rng(3).standard_normal(ref.shape) * 1e-3
        self.assertNotEqual(sorted(l for l, _ in probe_lag(ref, quiet, self.RATE)), [0, 0])


class GaplessGateTests(unittest.TestCase):
    """Tagged streams must be exact, lost tags fail, and untagged history is left alone."""

    def _gate(self, base, cand):
        import compare_results
        suite = {"gates": [], "has_regression": False}
        compare_results.check_gapless(suite, {"gapless": base} if base is not None else {}, {"gapless": cand} if cand is not None else {})
        return suite["gates"][0]["status"], suite["gates"][0]["detail"]

    @staticmethod
    def _block(**cases):
        return {"streams": len(cases), "cases": {k: dict(dict(elst=False, itunsmpb=False, frame_error=0, lag=0), **v)
                                                 for k, v in cases.items()}, "failed": []}

    def test_historic_baseline_and_an_exact_tagged_candidate_pass(self):
        base = self._block(a=dict(lag=2048, frame_error=1000))     # untagged, wherever its muxer put it
        cand = self._block(a=dict(elst=True, itunsmpb=True))
        self.assertEqual(self._gate(base, cand)[0], "pass")

    def test_a_tagged_stream_that_is_not_exact_fails(self):
        cand = self._block(a=dict(elst=True, lag=960))
        status, detail = self._gate(self._block(a=dict(elst=True)), cand)
        self.assertEqual(status, "fail")
        self.assertIn("not sample-exact", detail)

    def test_the_lag_is_the_configurations_not_the_music(self):
        # The stream reads -470 on its own content, but its configuration's probe is aligned.
        cand = self._block(a=dict(elst=True, lag=-470, config="c"))
        cand["configs"] = {"c": {"lag": 0.5, "elst": True, "itunsmpb": True}}
        self.assertEqual(self._gate(None, cand)[0], "pass")

    def test_a_configuration_with_a_real_delay_fails_even_with_no_sampled_stream(self):
        cand = self._block(a=dict(elst=True, config="c"))
        cand["configs"] = {"c": {"lag": 0.0, "elst": True}, "unsampled": {"lag": 470.0, "elst": True, "itunsmpb": True}}
        status, detail = self._gate(None, cand)
        self.assertEqual(status, "fail")
        self.assertIn("tagged configuration(s) not sample-exact: unsampled", detail)

    def test_an_untagged_probe_is_not_judged_and_does_not_fail_the_run(self):
        cand = self._block(a=dict(lag=2048, config="c"))
        cand["configs"] = {"c": {"lag": None, "elst": False, "itunsmpb": False}}
        self.assertEqual(self._gate(self._block(a=dict(lag=2048)), cand)[0], "skip")

    def test_a_probe_that_could_not_be_measured_fails_instead_of_skipping(self):
        cand = self._block(a=dict(elst=True, config="c"))
        cand["configs"] = {}
        cand["failed"] = [{"config": "c", "error": "self-test: a 1337-sample shift read as +0"}]
        status, detail = self._gate(None, cand)
        self.assertEqual(status, "fail")
        self.assertIn("self-test", detail)

    def test_losing_the_baselines_tags_fails(self):
        status, detail = self._gate(self._block(a=dict(elst=True)), self._block(a=dict(lag=960)))
        self.assertEqual(status, "fail")
        self.assertIn("lost", detail)

    def test_neither_side_tagged_skips_instead_of_passing(self):
        self.assertEqual(self._gate(self._block(a=dict(lag=2048)), self._block(a=dict(lag=2048)))[0], "skip")

    def test_the_report_mentions_gapless_only_when_it_fails(self):
        from compare_results import gate_is_reported
        gate = lambda name, status: {"name": name, "status": status, "detail": ""}
        for status in ("pass", "skip"):
            self.assertFalse(gate_is_reported(gate("gapless", status)))
        for status in ("fail", "warn"):
            self.assertTrue(gate_is_reported(gate("gapless", status)))
        for status in ("pass", "skip", "fail"):       # every other gate reports as before
            self.assertTrue(gate_is_reported(gate("haze", status)))

    def test_missing_or_failed_phase(self):
        self.assertEqual(self._gate(None, None)[0], "skip")
        self.assertEqual(self._gate(None, {"error": "boom"})[0], "fail")
        self.assertEqual(self._gate(None, {"skipped": "no streams"})[0], "skip")


if __name__ == "__main__":
    unittest.main()
