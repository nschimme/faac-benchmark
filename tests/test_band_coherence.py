"""band_coherence_error scores the left/right image per band, apart from the broadband figure."""

import os
import sys
import tempfile
import unittest
import wave

import numpy as np
from scipy.signal import butter, sosfiltfilt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from phase3_stereo import band_coherence_error, bands_pending

RATE = 44100
HF = "12000-16000"


def noise(seed, seconds=4):
    rng = np.random.default_rng(seed)
    sos = butter(6, [4000, 17000], btype="band", fs=RATE, output="sos")
    return sosfiltfilt(sos, rng.standard_normal(RATE * seconds))


def write(path, pcm):
    pcm = np.clip(pcm * 3000, -32768, 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())


def score(ref, deg, tmp):
    r, d = os.path.join(tmp, "ref.wav"), os.path.join(tmp, "deg.wav")
    write(r, ref)
    write(d, deg)
    return band_coherence_error(r, d)


def row(bands, decoder="faad3"):
    return {"ic_bands": bands, "ic_decoder": decoder}


def all_bands(**changed):
    return {**{"5000-8000": 0.1, "8000-12000": 0.2, HF: 0.3}, **changed}


class BandsPending(unittest.TestCase):
    def test_missing_or_incomplete_results_are_rescored(self):
        for entry in ({}, {"ic_bands": all_bands()}, row(all_bands(), None), row({}), row({HF: 0.1}),
                      row(all_bands(**{HF: float("nan")}))):
            self.assertTrue(bands_pending(entry), entry)

    def test_finite_and_unscorable_results_are_kept(self):
        for entry in (row(all_bands()), row(all_bands(**{HF: None})), row(None)):
            self.assertFalse(bands_pending(entry), entry)


class BandCoherence(unittest.TestCase):
    def setUp(self):
        base = noise(1)
        # A source that is nearly mono in every band.
        self.ref = np.stack([base + 0.1 * noise(2), base + 0.1 * noise(3)], axis=1)

    def test_identical_decode_scores_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            for value in score(self.ref, self.ref, tmp).values():
                self.assertAlmostEqual(value, 0.0, places=6)

    def test_independent_noise_in_place_of_a_coherent_band_scores_high(self):
        deg = np.stack([noise(11), noise(12)], axis=1)
        with tempfile.TemporaryDirectory() as tmp:
            result = score(self.ref, deg, tmp)
        self.assertGreater(result[HF], 0.5)

    def test_a_pure_delay_changes_nothing_material(self):
        delayed = np.roll(self.ref, 300, axis=0)
        delayed[:300] = 0
        with tempfile.TemporaryDirectory() as tmp:
            for value in score(self.ref, delayed, tmp).values():
                self.assertLess(value, 0.02)

    def test_a_mono_reference_has_no_image(self):
        mono = np.stack([self.ref[:, 0], self.ref[:, 0]], axis=1)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(score(mono, self.ref, tmp))

    def assert_finite(self, result):
        for value in result.values():
            self.assertTrue(np.isfinite(value), result)

    def test_a_silent_second_is_left_out(self):
        silent = self.ref.copy()
        silent[:RATE] = 0
        with tempfile.TemporaryDirectory() as tmp:
            result = score(silent, silent, tmp)
        self.assert_finite(result)
        self.assertAlmostEqual(result[HF], 0.0, places=6)

    def test_a_silent_reference_channel_is_left_out(self):
        silent = self.ref.copy()
        silent[:RATE, 1] = 0
        with tempfile.TemporaryDirectory() as tmp:
            result = score(silent, self.ref, tmp)
        self.assert_finite(result)
        self.assertLess(result[HF], 0.02)

    def test_a_silent_decode_scores_as_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = score(self.ref, np.zeros_like(self.ref), tmp)
        self.assert_finite(result)
        for value in result.values():
            self.assertGreaterEqual(value, 0.5)

    def test_a_dropout_in_the_decode_is_not_skipped(self):
        dropped = self.ref.copy()
        dropped[RATE:2 * RATE] = 0
        with tempfile.TemporaryDirectory() as tmp:
            result = score(self.ref, dropped, tmp)
        self.assert_finite(result)
        # One of four windows at an error of at least 0.5.
        self.assertGreater(result[HF], 0.12)

    def test_same_streams_score_the_same(self):
        deg = np.stack([noise(11), noise(12)], axis=1)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(score(self.ref, deg, tmp), score(self.ref, deg, tmp))


if __name__ == "__main__":
    unittest.main()
