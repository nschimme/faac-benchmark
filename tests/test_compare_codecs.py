"""
 * FAAC Benchmark Suite - Unit Tests for compare_decoders.py
"""

import os
import sys
import unittest
import tempfile
import json
import shutil
import subprocess
from argparse import Namespace
from unittest.mock import patch
from subprocess import CompletedProcess

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.append(SCRIPT_DIR)

import utils
import compare_codecs as cd
from config import SCENARIOS, GATE_CLIPS
from tests.helpers import scenario_at

class TestCompareDecoders(unittest.TestCase):
    def test_saved_results_are_only_searched_for_without_encoders(self):
        args = Namespace(saved_jsons=[], results_json="comparison_results.json")
        self.assertEqual(cd.saved_result_paths(args), [])
        args.saved_jsons = ["prior.json"]
        self.assertEqual(cd.saved_result_paths(args), ["prior.json"])
        args.saved_jsons = []
        with patch.object(cd, "auto_detect_saved_json_files", return_value=["old.json"]):
            self.assertEqual(cd.saved_result_paths(args), [])
            self.assertEqual(cd.saved_result_paths(args, run_encoders=False), ["old.json"])

    def test_gate_filter_uses_speech_clips_and_falls_back(self):
        speech = scenario_at(16000, 1, 20)
        clips = [*GATE_CLIPS[speech][:2], "other.wav"]
        self.assertEqual(cd.gate_filter(speech, clips), clips[:2])
        self.assertEqual(cd.gate_filter(speech, ["other.wav"]), ["other.wav"])

    def test_filter_encoders_matches_tool_profile_and_row_key(self):
        from codec_bench.encoders import Encoder
        e1 = Encoder("FAAC x1", "/bin/true", tool_id="faac_x1", profile="lc")
        e2 = Encoder("FAAC x1", "/bin/true", tool_id="faac_x1", profile="usac")
        e3 = Encoder("FDK xHE", "/bin/true", tool_id="fdkenc", profile="usac")
        e4 = Encoder("Ittiam", "/bin/true", tool_id="xaac_enc", profile="he")
        all_encs = [e1, e2, e3, e4]
        self.assertEqual(cd.filter_encoders(all_encs, None), all_encs)
        self.assertEqual(cd.filter_encoders(all_encs, "faac*:usac,fdkenc*:usac"), [e2, e3])
        self.assertEqual(cd.filter_encoders(all_encs, "xaac_enc_he"), [e4])
        self.assertEqual(cd.filter_encoders(all_encs, "nonexistent:*"), [])

    def test_every_xhe_encoder_is_scored_with_fdk(self):
        from codec_bench.encoders import ExhaleEncoder, FDKEncEncoder, IttiamAACEncoder
        cfg = {"mode": "audio", "rate": 48000, "channels": 2, "bitrate": 64}
        with tempfile.TemporaryDirectory() as td:
            def fake_measure(cmd, env=None):
                for arg in cmd:
                    if td in arg and arg.endswith(".m4a"):
                        with open(arg.removeprefix("-ofile:"), "wb") as f:
                            f.write(b"dummy")
                return CompletedProcess(cmd, 0, b"", b""), 0.1, 1024
            for encoder, fdk in ((IttiamAACEncoder("Ittiam", "/bin/true", profile="usac"), True),
                                 (ExhaleEncoder("exhale", "/bin/true"), True),
                                 (FDKEncEncoder("FDK", "/bin/true", profile="usac"), True),
                                 (IttiamAACEncoder("Ittiam", "/bin/true", profile="he"), False)):
                with patch.object(cd, "measure_peak_ram", side_effect=fake_measure), \
                     patch.object(cd, "get_audio_info", return_value=(48000, 2)), \
                     patch.object(cd, "get_audio_es_bytes", return_value=8000), \
                     patch.object(cd, "input_signature", return_value="sig"), \
                     patch.object(cd, "wav_conv", return_value=True), \
                     patch.object(utils, "wav_conv", return_value=True), \
                     patch.object(utils, "_wav_conv_ffmpeg", return_value=True), \
                     patch.object(utils, "decode_validate", return_value=(True, "")) as ffmpeg_val, \
                     patch.object(utils, "fdk_decode", return_value=(True, "")) as fdk_dec:
                    res = cd.process_encoder_task(encoder, "48k_stereo_64k", cfg, "in.wav", td, td,
                                                  skip_mos=True, skip_stereo=True, skip_transient=True)
                self.assertTrue(res["decode_valid"], res["decode_error"])
                self.assertEqual((fdk_dec.called, ffmpeg_val.called), (fdk, not fdk))
                self.assertEqual((res["scoring_decoder"], res["decoder_id"]),
                                 ("fdk", "fdk_aac_dec") if fdk else ("ffmpeg", "ffmpeg_aac"))

    def test_xhe_scores_of_another_decoder_are_not_reused(self):
        from codec_bench.encoders import ExhaleEncoder
        exhale, name = ExhaleEncoder("exhale", "/bin/true"), "48k_stereo_64k"
        rows = [cd.migrate_row({"row_key": "exhale_standard", "tool": "exhale", "profile": "standard", "scenario": name,
                                "decode_valid": True, "mos": 4.0, "decoder_id": "ffmpeg_aac", "scoring_decoder": d})
                for d in ("apple", "fdk")]
        self.assertEqual([r["decoder_id"] for r in rows], ["apple", "fdk_aac_dec"])
        self.assertEqual(cd.reusable_encoder_results(rows, [exhale], [name], {name: [exhale]}), rows[1:])

    def test_the_conformance_reference_of_xhe_is_fdk(self):
        from codec_bench import decoders
        def fdk(_, wav):
            with open(wav, "wb") as f:
                f.write(b"fdk")
            return True, ""
        with tempfile.TemporaryDirectory() as td, \
             patch.object(decoders, "fdk_decode", side_effect=fdk), \
             patch.object(decoders, "safe_run", side_effect=AssertionError("ran ffmpeg")):
            aac = os.path.join(td, "a.m4a")
            open(aac, "wb").close()
            with open(decoders.get_conformance_ref_wav(aac, td, "usac"), "rb") as f:
                self.assertEqual(f.read(), b"fdk")

    def test_get_audio_es_bytes_reads_mp4_sample_sizes(self):
        import struct
        def box(btype, body):
            return struct.pack(">I4s", 8 + len(body), btype) + body
        # Uniform sample_size = 100, count = 4 -> 400 bytes
        stsz_uniform = box(b"stsz", struct.pack(">III", 0, 100, 4))
        mp4_uniform = box(b"moov", box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", stsz_uniform))))) + box(b"mdat", b"\x00" * 420)
        # Per-sample table: [10, 20, 30] -> 60 bytes
        stsz_table = box(b"stsz", struct.pack(">III3I", 0, 0, 3, 10, 20, 30))
        mp4_table = box(b"moov", box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", stsz_table))))) + box(b"mdat", b"\x00" * 80)
        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "u.m4a")
            p2 = os.path.join(td, "t.m4a")
            with open(p1, "wb") as f:
                f.write(mp4_uniform)
            with open(p2, "wb") as f:
                f.write(mp4_table)
            with patch.object(utils, "safe_run", side_effect=AssertionError("ran ffprobe")):
                self.assertEqual(utils.get_audio_es_bytes(p1), 400)
                self.assertEqual(utils.get_audio_es_bytes(p2), 60)

    def test_get_audio_es_bytes_probes_what_is_not_an_mp4(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "a.aac")
            with open(path, "wb") as f:
                f.write(b"\xff\xf1" * 50)
            probe = CompletedProcess([], 0, '{"packets": [{"size": "30"}, {"size": "12"}]}', "")
            with patch.object(utils, "safe_run", return_value=probe):
                self.assertEqual(utils.get_audio_es_bytes(path), 42)
            with patch.object(utils, "safe_run", side_effect=RuntimeError("ffprobe failed")):
                self.assertIsNone(utils.get_audio_es_bytes(path))

    def test_speech_preflight_checks_every_selected_scenario(self):
        names = [name for name, cfg in SCENARIOS.items() if cfg["mode"] == "speech"]
        self.assertGreaterEqual(len(names), 2)
        results = [CompletedProcess([], 0, "", "")]
        results.extend(CompletedProcess([], 1, f"bad score {i}", "")
                       for i in range(1, len(names)))
        with patch.object(cd, "corpus_dir", side_effect=lambda cfg, _: cfg["corpus"]), \
             patch.object(cd.os.path, "isdir", return_value=True), \
             patch.object(cd.os, "listdir", return_value=["sample.wav"]), \
             patch.object(cd.subprocess, "run", side_effect=results) as run:
            with self.assertRaisesRegex(RuntimeError, f"{names[1]}: bad score 1") as err:
                cd.check_speech_metric(names, "unused")
        self.assertEqual(run.call_count, len(names))
        self.assertIn(f"{names[-1]}: bad score {len(names) - 1}", str(err.exception))

    def test_compute_snr_identical(self):
        with tempfile.TemporaryDirectory() as td:
            wav1 = os.path.join(td, "w1.wav")
            wav2 = os.path.join(td, "w2.wav")

            # Create dummy 1s mono 48kHz WAV
            import soundfile as sf
            import numpy as np
            data = np.random.uniform(-0.5, 0.5, 48000).astype(np.float32)
            sf.write(wav1, data, 48000)
            sf.write(wav2, data, 48000)

            snr = utils.compute_snr(wav1, wav2)
            self.assertEqual(snr, float("inf"))

    def test_compute_snr_counts_the_audio_a_decoder_left_out(self):
        import soundfile as sf
        import numpy as np
        data = np.random.uniform(-0.5, 0.5, 48000).astype(np.float32)
        data[:4800] = 0.0
        with tempfile.TemporaryDirectory() as td:
            ref, cut = os.path.join(td, "ref.wav"), os.path.join(td, "cut.wav")
            sf.write(ref, data, 48000)
            for kept, low, high in ((64, -1.0, 1.0), (24000, 1.0, 6.0), (47000, 100.0, float("inf"))):
                sf.write(cut, data[:kept], 48000)
                snr = utils.compute_snr(ref, cut)
                self.assertTrue(low <= snr <= high, (kept, snr))

    def test_compute_snr_aligns_periodic_multichannel(self):
        # Pure tones whose period divides the delay's neighbourhood make the
        # mono-downmix correlation peak at several lags; the tallest is the
        # one nearest zero (triangular window), not the true 962.
        import soundfile as sf
        import numpy as np
        sr, delay = 44100, 962
        t = np.arange(sr * 4) / sr
        ref = np.stack([0.5 * np.sin(2 * np.pi * f * t)
                        for f in (441, 882, 1323, 441, 882, 1323)], axis=1).astype(np.float32)
        cand = np.concatenate([np.zeros((delay, 6), np.float32), ref])[:len(ref)]
        with tempfile.TemporaryDirectory() as td:
            wav1, wav2 = os.path.join(td, "r.wav"), os.path.join(td, "c.wav")
            sf.write(wav1, ref, sr)
            sf.write(wav2, cand, sr)
            self.assertGreater(utils.compute_snr(wav1, wav2), 60.0)

    def test_decoder_detection(self):
        class DummyArgs:
            faad_bin = [shutil.which("faad")] if shutil.which("faad") else None
            faad_lib = None
            faad_bin_version = None
            ffmpeg_bin = [utils.get_ffmpeg_path()] if utils.get_ffmpeg_path() else None
            afconvert_bin = None

        args = DummyArgs()
        decoders = cd.detect_decoders(args)
        self.assertGreater(len(decoders), 0)

    def test_multi_version_faad_detection(self):
        class DummyArgs:
            faad_bin = ["/usr/bin/faad1", "/usr/bin/faad2"]
            faad_lib = None
            faad_bin_version = ["2.10.0", "2.11.1"]
            ffmpeg_bin = None
            afconvert_bin = None

        args = DummyArgs()
        decoders = cd.detect_decoders(args)
        faad_decs = [d for d in decoders if isinstance(d, cd.FAADDecoder)]
        self.assertEqual(len(faad_decs), 2)
        self.assertEqual(faad_decs[0].name, "FAAD 2.10.0")
        self.assertEqual(faad_decs[1].name, "FAAD 2.11.1")

    def test_generate_decoder_leaderboard(self):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard.md")
            dec = cd.FAADDecoder("FAAD", "/bin/true", "faad")
            results = [{
                "tool": "FAAD",
                "row_key": "faad",
                "scenario": "48k_stereo_64k",
                "filename": "clip1.wav",
                "duration": 0.01,
                "audio_duration": 5.0,
                "snr_db": 25.5,
                "mos": 4.2,
                "decode_valid": True,
                "decode_error": ""
            }]

            cd.generate_decoder_leaderboard([dec], results, out_md, ["48k_stereo_64k"], skip_graphs=True)
            self.assertTrue(os.path.exists(out_md))
            with open(out_md) as f:
                text = f.read()
                self.assertIn("# 🔊 AAC Decoder Leaderboard", text)
                self.assertIn("FAAD", text)
                self.assertIn("25.5 dB", text)

    def test_corrupt_adts_bitstream(self):
        with tempfile.TemporaryDirectory() as td:
            in_aac = os.path.join(td, "in.aac")
            out_aac = os.path.join(td, "corrupt.aac")
            # Create synthetic ADTS header + payload
            fake_adts = b"\xff\xf1\x50\x80\x01\x3f\xfc" + b"\x00" * 30
            with open(in_aac, "wb") as f:
                f.write(fake_adts * 10)

            ok = utils.corrupt_adts_bitstream(in_aac, out_aac, seed=42)
            self.assertTrue(ok)
            self.assertTrue(os.path.exists(out_aac))

    def test_measure_delay_offset(self):
        with tempfile.TemporaryDirectory() as td:
            wav1 = os.path.join(td, "w1.wav")
            wav2 = os.path.join(td, "w2.wav")
            import soundfile as sf
            import numpy as np
            data = np.random.uniform(-0.5, 0.5, 48000).astype(np.float32)
            sf.write(wav1, data, 48000)
            sf.write(wav2, data, 48000)

            lag, ms = utils.measure_delay_offset(wav1, wav2)
            self.assertEqual(lag, 0)
            self.assertEqual(ms, 0.0)

    def test_compare_codecs_import(self):
        import compare_codecs
        self.assertTrue(hasattr(compare_codecs, "main"))

    def test_51_surround_leaderboard_rendering(self):
        from compare_codecs import generate_leaderboard, Encoder

        class DummyEncoder(Encoder):
            def __init__(self, name, profile):
                super().__init__(name, None, name.lower(), profile)
            def get_encode_cmd(self, i, o, b, c, s):
                return ["echo"]

        encoders = [DummyEncoder("Tool51", "lc")]
        results = [{
            "tool": "Tool51",
            "profile": "lc",
            "row_key": "tool51_lc",
            "scenario": "44k1_51_256k",
            "filename": "6_Channel_ID.wav",
            "duration": 1.0,
            "audio_duration": 10.0,
            "size": 1000,
            "actual_bitrate": 256.0,
            "target_bitrate": 256,
            "decode_valid": True,
            "decode_error": "",
            "mos": 4.1,
            "ic_err": 0.05,
            "attack_centroid_ms": [1.0]
        }]

        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "leaderboard_51.md")
            scenario_list = ["44k1_51_256k"]
            generate_leaderboard(encoders, results, out_md, scenario_list, skip_graphs=True)
            self.assertTrue(os.path.exists(out_md))
            with open(out_md) as f:
                text = f.read()
                self.assertIn("44.1 kHz 5.1 Surround", text)
                self.assertIn("Tool51", text)

    def test_mode_both_leaderboard_rendering(self):
        with tempfile.TemporaryDirectory() as td:
            out_md = os.path.join(td, "combined.md")
            dec = cd.FAADDecoder("FAAD", "/bin/true", "faad")
            enc = cd.FFmpegDecoder("FFmpeg AAC", "/bin/true", "ffmpeg_aac")
            results = [{
                "tool": "FAAD",
                "row_key": "faad",
                "scenario": "48k_stereo_64k",
                "filename": "clip1.wav",
                "duration": 0.01,
                "audio_duration": 5.0,
                "snr_db": 25.5,
                "mos": 4.2,
                "decode_valid": True,
                "decode_error": ""
            }]

            cd.generate_decoder_leaderboard([dec], results, out_md, ["48k_stereo_64k"], skip_graphs=True, encoders=[enc], encoder_results=[])
            self.assertTrue(os.path.exists(out_md))
            with open(out_md) as f:
                text = f.read()
                self.assertIn("## 🔊 Decoder Leaderboard", text)
                self.assertIn("FAAD", text)

class TestConformanceDecodes(unittest.TestCase):
    @staticmethod
    def names(path):
        return sorted(n for n in os.listdir(path) if not n.startswith("."))

    def test_decodes_of_encodes_outside_the_report_are_left_out(self):
        encodes = [{"row_key": "faac_lc", "scenario": "48k_stereo_64k", "filename": "a.wav"}]
        rows = [{"encoder_row_key": key, "scenario": scenario, "filename": name} for key, scenario, name in (
            ("faac_lc", "48k_stereo_64k", "a.wav"), ("faac_he", "48k_stereo_64k", "a.wav"),
            ("faac_lc", "48k_stereo_96k", "a.wav"), ("faac_lc", "48k_stereo_64k", "b.wav"))]
        self.assertEqual(cd.rows_in_report(rows, encodes), rows[:1])
        self.assertEqual(cd.rows_in_report(rows, []), rows)

    def test_a_profile_a_decoder_was_not_written_for_is_not_its_failure(self):
        from codec_bench import decoders as dec
        decoders = [dec.HelixAACDecoder("Helix", "/bin/true"), dec.FDKDecoder("FDK", "/bin/true")]
        rows = [{"tool": d.name, "profile": p} for d in decoders for p in ("lc", "usac")]
        self.assertEqual(cd.supported_decoder_rows(rows, decoders), [rows[0], rows[2], rows[3]])

    def test_they_are_deleted_once_every_decoder_has_used_them(self):
        with tempfile.TemporaryDirectory() as td:
            seen = []
            for batch, decoder in cd.decoder_batches(["a", "b", "c"], ["x", "y"], td, size=2):
                seen.append(("".join(batch), decoder, self.names(td)))
                for name in batch:
                    for ext in (".wav", ".json"):
                        open(os.path.join(td, name + ext), "w").close()
            self.assertEqual(seen, [("ab", "x", []), ("ab", "y", ["a.json", "a.wav", "b.json", "b.wav"]),
                                    ("c", "x", ["a.json", "b.json"]),
                                    ("c", "y", ["a.json", "b.json", "c.json", "c.wav"])])
            self.assertEqual(self.names(td), ["a.json", "b.json", "c.json"])

    def test_only_the_folders_of_dead_runs_are_removed(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        with tempfile.TemporaryDirectory() as td:
            for name in (f"conformance_{dead.pid}_x", f"conformance_{os.getpid()}_x", "conformance_old", "ref_cache"):
                os.mkdir(os.path.join(td, name))
            cd.remove_abandoned_conformance_dirs(td)
            self.assertEqual(self.names(td), sorted([f"conformance_{os.getpid()}_x", "conformance_old", "ref_cache"]))


class TestStaleInputRows(unittest.TestCase):
    """Saved results must not supply rows for a clip replaced under the same name."""

    def setUp(self):
        from tests.helpers import write_wav
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.scenario = "48k_stereo_128k"
        self.cfg = SCENARIOS[self.scenario]
        d = utils.corpus_dir(self.cfg, self._td.name)
        os.makedirs(d)
        self.clip = os.path.join(d, "velvet.16b48k.wav")
        write_wav(self.clip, seconds=1)
        self.write_wav = write_wav

    def row(self, name="velvet.16b48k.wav", sig="current"):
        row = {"scenario": self.scenario, "filename": name, "row_key": "enc"}
        if sig == "current":
            row["input_sig"] = utils.input_signature(self.clip)
        elif sig is not None:
            row["input_sig"] = sig
        return row

    def test_matching_signature_is_kept(self):
        kept, stale = cd.drop_stale_input_rows([self.row()], self._td.name, replaced=set())
        self.assertEqual(len(kept), 1)
        self.assertEqual(stale, set())

    def test_changed_clip_is_dropped_and_reported(self):
        rows = [self.row()]
        self.write_wav(self.clip, seconds=2)
        kept, stale = cd.drop_stale_input_rows(rows, self._td.name, replaced=set())
        self.assertEqual(kept, [])
        self.assertEqual(stale, {(self.scenario, "velvet.16b48k.wav")})

    def test_legacy_rows_cannot_be_verified_and_are_kept(self):
        kept, stale = cd.drop_stale_input_rows([self.row(sig=None)], self._td.name, replaced=set())
        self.assertEqual(len(kept), 1)
        self.assertEqual(stale, set())

    def test_rows_under_a_superseded_clip_name_are_always_dropped(self):
        # even with a matching signature, and even for a legacy row without one:
        # the recording is scored under its new name now
        rows = [self.row(), self.row(sig=None), self.row(name="other.wav", sig=None)]
        kept, stale = cd.drop_stale_input_rows(rows, self._td.name, replaced={"velvet.16b48k.wav"})
        self.assertEqual([r["filename"] for r in kept], ["other.wav"])
        self.assertEqual(stale, {(self.scenario, "velvet.16b48k.wav")})

    def test_missing_clip_cannot_be_checked_and_is_kept(self):
        kept, stale = cd.drop_stale_input_rows([self.row(name="gone.wav", sig="1:abc")],
                                               self._td.name, replaced=set())
        self.assertEqual(len(kept), 1)
        self.assertEqual(stale, set())

    def test_decoder_rows_follow_their_clip(self):
        rows = [{"scenario": self.scenario, "filename": "velvet.16b48k.wav"},
                {"scenario": self.scenario, "filename": "other.wav"},
                {"scenario": "other_scenario", "filename": "velvet.16b48k.wav"}]
        kept = cd.drop_stale_clip_rows(rows, {(self.scenario, "velvet.16b48k.wav")}, replaced=set())
        self.assertEqual([(r["scenario"], r["filename"]) for r in kept],
                         [(self.scenario, "other.wav"), ("other_scenario", "velvet.16b48k.wav")])
        kept = cd.drop_stale_clip_rows(rows, set(), replaced={"velvet.16b48k.wav"})
        self.assertEqual([r["filename"] for r in kept], ["other.wav"])


if __name__ == "__main__":
    unittest.main()
