"""decode_audio_info names the decoder that produced the WAV, so a fallback is never silent."""

import os
import sys
import tempfile
import unittest
import wave
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import utils
from phase3_stereo import decode_audio_info, decode_audio


class FakeDecoder:
    requires_adts = False

    def __init__(self, tool_id, command):
        self.tool_id = tool_id
        self._command = command

    def get_decode_cmd(self, src, dst):
        return [part.format(src=src, dst=dst) for part in self._command]

    def get_run_env(self):
        return None


def write_wav(path, rate=48000, seconds=1):
    pcm = (np.sin(np.arange(rate * seconds) * 0.05) * 8000).astype("<i2")
    pcm = np.stack([pcm, pcm], axis=1)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())


class DecodeAudioInfo(unittest.TestCase):
    def test_a_working_decoder_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.wav")
            write_wav(src)
            decoder = FakeDecoder("fake_dec", ["ffmpeg", "-v", "error", "-y", "-i", "{src}", "{dst}"])
            out, ran = decode_audio_info(src, tmp, "deg", decoder=decoder)
            self.assertTrue(out and os.path.exists(out))
            self.assertEqual(ran, "fake_dec")

    def test_a_failing_decoder_falls_back_visibly(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.wav")
            write_wav(src)
            decoder = FakeDecoder("fake_dec", ["false"])
            out, ran = decode_audio_info(src, tmp, "deg", decoder=decoder)
            self.assertTrue(out and os.path.exists(out))
            self.assertEqual(ran, "fake_dec->ffmpeg")

    def test_no_decoder_and_the_reference_use_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.wav")
            write_wav(src)
            self.assertEqual(decode_audio_info(src, tmp, "deg")[1], "ffmpeg")
            decoder = FakeDecoder("fake_dec", ["false"])
            self.assertEqual(decode_audio_info(src, tmp, "ref", decoder=decoder)[1], "ffmpeg")

    def test_the_faad2_fallback_is_named(self):
        def faad(src, dst, rate, channels):
            write_wav(dst)
            return True

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(utils, "_wav_conv_ffmpeg", return_value=False), \
             mock.patch.object(utils, "_wav_conv_faad", side_effect=faad):
            src = os.path.join(tmp, "a.m4a")
            self.assertEqual(decode_audio_info(src, tmp, "deg")[1], "faad2")
            for tool in ("fake_dec", "ffmpeg_aac"):
                decoder = FakeDecoder(tool, ["false"])
                self.assertEqual(decode_audio_info(src, tmp, "deg", decoder=decoder)[1], f"{tool}->faad2")
                self.assertEqual(decode_audio_info(src, tmp, "ref", decoder=decoder)[1], "faad2")

    def test_decode_audio_still_returns_the_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "a.wav")
            write_wav(src)
            self.assertTrue(os.path.exists(decode_audio(src, tmp, "deg")))


if __name__ == "__main__":
    unittest.main()
