"""
 * FAAC Benchmark Suite - Unit Tests for Decoder Classes & Task Execution
"""

import os
import unittest
import tempfile
import codec_bench.decoders as dec
import utils

class TestDecoders(unittest.TestCase):
    def test_afconvert_decodes_surround_in_wave_order(self):
        d = dec.AFConvertDecoder("Apple AAC", "/usr/bin/afconvert")
        for channels, layout in ((3, "MPEG_3_0_A"), (4, "MPEG_4_0_A"), (5, "MPEG_5_0_A"), (6, "MPEG_5_1_A"), (8, "WAVE_7_1")):
            d._channels = staticmethod(lambda path: channels)
            self.assertEqual(d.get_decode_cmd("in.m4a", "out.wav")[-4:-2], ["-l", layout])
        d._channels = staticmethod(lambda path: 2)
        self.assertNotIn("-l", d.get_decode_cmd("in.m4a", "out.wav"))

    def test_ittiam_aac_decoder_command_and_factory(self):
        dec_ittiam = dec.IttiamAACDecoder("Ittiam AAC 0.1.14", "/usr/bin/xaacdec", tool_id="xaac_dec")
        self.assertFalse(dec_ittiam.requires_adts)
        cmd = dec_ittiam.get_decode_cmd("in.m4a", "out.wav")
        self.assertEqual(cmd, ["/usr/bin/xaacdec", "-ifile:in.m4a", "-ofile:out.wav"])

        d1 = dec.get_decoder_instance("ittiam", binary_path="/usr/bin/xaacdec")
        self.assertIsInstance(d1, dec.IttiamAACDecoder)
        self.assertEqual(d1.binary_path, "/usr/bin/xaacdec")

        d2 = dec.get_decoder_instance("xaacdec", binary_path="/usr/bin/xaacdec")
        self.assertIsInstance(d2, dec.IttiamAACDecoder)

    def test_faad3_strict_mode(self):
        faad3 = dec.FAADDecoder("FAAD3 3.0", "/usr/bin/faad3", tool_id="faad3", is_faad3=True)
        cmd = faad3.get_decode_cmd("in.aac", "out.wav")
        self.assertIn("--strict", cmd)

        faad2 = dec.FAADDecoder("FAAD2 2.11", "/usr/bin/faad", tool_id="faad2", is_faad3=False)
        cmd2 = faad2.get_decode_cmd("in.aac", "out.wav")
        self.assertNotIn("--strict", cmd2)

    def test_multi_version_faad_detection(self):
        class DummyArgs:
            faad_bin = ["/usr/bin/faad1", "/usr/bin/faad2"]
            faad_lib = None
            faad_bin_version = ["2.10.0", "2.11.1"]
            ffmpeg_bin = None
            afconvert_bin = None

        args = DummyArgs()
        decoders = dec.detect_decoders(args)
        faad_decs = [d for d in decoders if isinstance(d, dec.FAADDecoder)]
        self.assertEqual(len(faad_decs), 2)
        self.assertEqual(faad_decs[0].name, "FAAD 2.10.0")
        self.assertEqual(faad_decs[1].name, "FAAD 2.11.1")

    def test_corrupt_adts_bitstream(self):
        with tempfile.TemporaryDirectory() as td:
            in_aac = os.path.join(td, "in.aac")
            out_aac = os.path.join(td, "corrupt.aac")
            fake_adts = b"\xff\xf1\x50\x80\x01\x3f\xfc" + b"\x00" * 30
            with open(in_aac, "wb") as f:
                f.write(fake_adts * 10)

            ok = utils.corrupt_adts_bitstream(in_aac, out_aac, seed=42)
            self.assertTrue(ok)
            self.assertTrue(os.path.exists(out_aac))

    def test_process_decoder_task_channel_mismatch(self):
        try:
            from tests.helpers import write_wav
        except ImportError:
            from helpers import write_wav
        class DummyDecoder(dec.Decoder):
            def __init__(self, out_wav):
                super().__init__("DummyDecoder", "/usr/bin/true", "dummy_dec")
                self.out_wav = out_wav

            def get_decode_cmd(self, input_path, output_path):
                # Dummy command that copies the pre-created out_wav
                return ["cp", self.out_wav, output_path]

        with tempfile.TemporaryDirectory() as td:
            ref_wav = os.path.join(td, "ref.wav")
            dec_out = os.path.join(td, "dec_mono.wav")
            bitstream = os.path.join(td, "test.aac")

            write_wav(ref_wav, seconds=1, sr=48000, ch=2)
            write_wav(dec_out, seconds=1, sr=48000, ch=1)
            with open(bitstream, "wb") as f:
                f.write(b"dummy")

            res_item = {
                "row_key": "enc_row_1",
                "scenario": "48k_stereo_128k",
                "filename": "sample.wav",
                "aac_path": bitstream,
                "ref_path": ref_wav,
                "profile": "lc"
            }

            decoder = DummyDecoder(dec_out)
            res = dec.process_decoder_task(decoder, res_item, td)

            self.assertTrue(res["decode_valid"])
            self.assertIsNotNone(res["mos"])

    def _raw_writing_decoder(self, src_wav):
        """Like fdkdec: writes the trimmed output plus an untrimmed <stem>_raw.wav."""
        class RawWritingDecoder(dec.Decoder):
            def __init__(self):
                super().__init__("RawWritingDecoder", "/bin/sh", "raw_dec")

            def get_decode_cmd(self, input_path, output_path):
                raw = os.path.splitext(output_path)[0] + "_raw.wav"
                return ["sh", "-c", 'cp "$0" "$1" && cp "$0" "$2"', src_wav, output_path, raw]
        return RawWritingDecoder()

    def _decode_task_item(self, td):
        try:
            from tests.helpers import write_wav
        except ImportError:
            from helpers import write_wav
        ref_wav = os.path.join(td, "ref.wav")
        src_wav = os.path.join(td, "src.wav")
        bitstream = os.path.join(td, "test.aac")
        write_wav(ref_wav, seconds=1, sr=48000, ch=2)
        write_wav(src_wav, seconds=1, sr=48000, ch=2)
        with open(bitstream, "wb") as f:
            f.write(b"dummy")
        return src_wav, {"row_key": "enc_row_1", "scenario": "48k_stereo_128k",
                         "filename": "sample.wav", "aac_path": bitstream,
                         "ref_path": ref_wav, "profile": "lc"}

    def _leftovers(self, td):
        return sorted(f for f in os.listdir(td) if f.startswith("dec_"))

    def test_process_decoder_task_removes_raw_sibling(self):
        with tempfile.TemporaryDirectory() as td:
            src_wav, item = self._decode_task_item(td)
            res = dec.process_decoder_task(self._raw_writing_decoder(src_wav), item, td)
            self.assertTrue(res["decode_valid"])
            self.assertEqual(self._leftovers(td), [])

    def test_process_decoder_task_keep_decodes_keeps_both(self):
        with tempfile.TemporaryDirectory() as td:
            src_wav, item = self._decode_task_item(td)
            dec.process_decoder_task(self._raw_writing_decoder(src_wav), item, td, keep_decodes=True)
            left = self._leftovers(td)
            self.assertEqual(len(left), 2)
            self.assertTrue(any(f.endswith("_raw.wav") for f in left))

    def test_process_decoder_task_failed_decode_cleans_up(self):
        class FailingDecoder(dec.Decoder):
            def __init__(self):
                super().__init__("FailingDecoder", "/bin/sh", "fail_dec")

            def get_decode_cmd(self, input_path, output_path):
                raw = os.path.splitext(output_path)[0] + "_raw.wav"
                return ["sh", "-c", 'echo x > "$0"; echo x > "$1"; exit 1', output_path, raw]

        with tempfile.TemporaryDirectory() as td:
            _, item = self._decode_task_item(td)
            res = dec.process_decoder_task(FailingDecoder(), item, td)
            self.assertFalse(res["decode_valid"])
            self.assertEqual(self._leftovers(td), [])

    def test_time_decode_once_removes_raw_sibling(self):
        with tempfile.TemporaryDirectory() as td:
            src_wav, _ = self._decode_task_item(td)
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir)
            dec.time_decode_once(self._raw_writing_decoder(src_wav), os.path.join(td, "test.aac"), out_dir)
            self.assertEqual(os.listdir(out_dir), [])

    def test_decoder_robustness_task_error_exit_is_crash_free(self):
        class ErrorExitDecoder(dec.Decoder):
            def __init__(self):
                super().__init__("ErrExitDecoder", "/bin/sh", "err_exit_dec")

            def get_decode_cmd(self, input_path, output_path):
                return ["sh", "-c", "exit 1"]

        with tempfile.TemporaryDirectory() as td:
            in_aac = os.path.join(td, "in.aac")
            fake_adts = b"\xff\xf1\x50\x80\x01\x3f\xfc" + b"\x00" * 30
            with open(in_aac, "wb") as f:
                f.write(fake_adts * 10)

            res_item = {
                "row_key": "enc_row_1",
                "scenario": "48k_stereo_128k",
                "filename": "sample.wav",
                "aac_path": in_aac,
                "profile": "lc"
            }

            decoder = ErrorExitDecoder()
            res = dec.process_decoder_robustness_task(decoder, res_item, td)
            self.assertIsNotNone(res)
            self.assertFalse(res["passed"])
            self.assertTrue(res["error_exit"])
            self.assertFalse(res["crash"])
            self.assertTrue(res["crash_free"])

    def _robustness_result(self, shell_cmd):
        class ShellDecoder(dec.Decoder):
            def __init__(self):
                super().__init__("ShellDecoder", "/bin/sh", "shell_dec")

            def get_decode_cmd(self, input_path, output_path):
                return ["sh", "-c", shell_cmd]

        with tempfile.TemporaryDirectory() as td:
            in_aac = os.path.join(td, "in.aac")
            with open(in_aac, "wb") as f:
                f.write((b"\xff\xf1\x50\x80\x01\x3f\xfc" + b"\x00" * 30) * 10)
            res_item = {"row_key": "enc_row_1", "scenario": "48k_stereo_128k",
                        "filename": "sample.wav", "aac_path": in_aac, "profile": "lc"}
            return dec.process_decoder_robustness_task(ShellDecoder(), res_item, td)

    def test_decoder_robustness_task_rejection_message_is_not_a_crash(self):
        for cmd in ("echo 'invalid frame' >&2; exit 1", "echo 'invalid frame' >&2; exit 0"):
            res = self._robustness_result(cmd)
            self.assertFalse(res["crash"], cmd)
            self.assertTrue(res["crash_free"], cmd)

    def test_decoder_robustness_task_signal_is_a_crash(self):
        res = self._robustness_result("kill -SEGV $$")
        self.assertTrue(res["crash"])
        self.assertFalse(res["crash_free"])

if __name__ == "__main__":
    unittest.main()
