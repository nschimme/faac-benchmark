"""The stereo axis scores the left/right image per band, in PS-ICC steps, apart from the broadband figure.

The synthetic ladders are the metric's known answers, the way control rungs are for MOS: a change
that is known to damage the image must raise the score monotonically, one that is not an image
change must not, and level and delay must not matter."""

import os
import sys
import tempfile
import unittest
import wave
from unittest import mock

import numpy as np
from scipy.signal import butter, sosfiltfilt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phase3_stereo as p
from phase3_stereo import (PS_ICC_GRID, UnsupportedWavFormat, band_icc_error, bands_pending, icc_scores,
                           icc_to_steps, read_audio_channels)

RATE = 44100
HF = "12000-16000"
BANDS = tuple(f"{lo}-{hi}" for lo, hi in p.ICC_BANDS)


def band_noise(rng, seconds=5):
    sos = butter(6, [150, 20500], btype="band", fs=RATE, output="sos")
    return sosfiltfilt(sos, rng.standard_normal(RATE * seconds))


def source(seed, side=0.3, mid=1.0):
    """Mid plus independent per-channel parts: an image with ICC near 1 (side=.3)."""
    rng = np.random.default_rng(seed)
    m = band_noise(rng) * mid
    return np.stack([m + side * band_noise(rng), m + side * band_noise(rng)], axis=1)


def anti_phase_source(seed):
    """Side stronger than mid, so the real ICC is negative and narrowing the image crosses zero."""
    rng = np.random.default_rng(seed)
    m, s = band_noise(rng) * 0.4, band_noise(rng)
    return np.stack([m + s, m - s], axis=1)


def write(path, pcm):
    pcm = np.clip(pcm * 3000, -32768, 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())


class Scorer:
    def __init__(self, tmp):
        self.tmp = tmp

    def __call__(self, ref, deg, kind="ps"):
        r, d = os.path.join(self.tmp, "ref.wav"), os.path.join(self.tmp, "deg.wav")
        write(r, ref)
        write(d, deg)
        res = band_icc_error(r, d)
        return None if res is None else res[kind]


def independent(src, a, seed):
    """Replace a fraction `a` of the energy with independent noise of the same level per channel."""
    rng = np.random.default_rng(seed)
    out = np.empty_like(src)
    for c in range(2):
        n = band_noise(rng)
        n *= np.std(src[:, c]) / np.std(n)
        out[:, c] = np.sqrt(1 - a) * src[:, c] + np.sqrt(a) * n
    return out


def width(src, g):
    m, s = (src[:, 0] + src[:, 1]) / 2, (src[:, 0] - src[:, 1]) / 2
    return np.stack([m + g * s, m - g * s], axis=1)


class Unit(unittest.TestCase):
    def test_grid_ends_and_known_levels(self):
        self.assertAlmostEqual(float(icc_to_steps(1.0)), 0.0)
        self.assertAlmostEqual(float(icc_to_steps(-1.0)), 7.0)
        self.assertAlmostEqual(float(icc_to_steps(0.0)), 5.0)
        for i, level in enumerate(PS_ICC_GRID):
            self.assertAlmostEqual(float(icc_to_steps(level)), i)

    def test_steps_are_monotone_and_finer_near_one(self):
        self.assertTrue(np.all(np.diff(icc_to_steps(np.linspace(1, -1, 201))) > 0))
        near_one = (icc_to_steps(0.95) - icc_to_steps(1.0)) / 0.05
        mid = (icc_to_steps(0.45) - icc_to_steps(0.5)) / 0.05
        self.assertGreater(near_one, 2 * mid)


class Ladders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.score = Scorer(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_identity_is_zero(self):
        src = source(1)
        for band, v in self.score(src, src).items():
            self.assertEqual(v, 0.0, band)

    def test_independent_noise_ladder_is_monotone_in_every_band(self):
        src = source(2)
        prev = {b: 0.0 for b in BANDS}
        for a in (0.25, 0.5, 0.75, 1.0):
            cur = self.score(src, independent(src, a, 10))
            for b in BANDS:
                self.assertGreater(cur[b], prev[b] + 1e-3, (a, b))
            prev = cur
        self.assertGreater(prev[HF], 1.0)

    def test_narrowing_and_widening_are_monotone_where_the_metric_is_meant_to_see_them(self):
        # Above 2 kHz only the coherence magnitude counts, which cannot tell a side channel that
        # dominates from one that does not, so the ladders there use a mid-dominated source. Below
        # 2 kHz the sign counts, and a side-dominated source must still be monotone.
        cases = ((source(3, side=0.5), HF), (anti_phase_source(4), "500-1000"), (source(34, side=0.5), "500-1000"))
        for src, band in cases:
            narrow = [self.score(src, width(src, g))[band] for g in (1.0, 0.75, 0.5, 0.25, 0.0)]
            self.assertEqual(narrow[0], 0.0)
            self.assertTrue(all(b > a + 1e-3 for a, b in zip(narrow, narrow[1:])), (band, narrow))
        src = source(5, side=0.5)
        for band in (HF, "500-1000"):
            wide = [self.score(src, width(src, g))[band] for g in (1.0, 1.5, 2.0)]
            self.assertTrue(all(b > a + 1e-3 for a, b in zip(wide, wide[1:])), (band, wide))

    def test_identical_noise_in_both_channels_is_not_an_image_change(self):
        src = source(6)
        reference = self.score(src, independent(src, 0.5, 11))[HF]
        rng = np.random.default_rng(12)
        n = band_noise(rng)
        n *= np.std(src) * 10 ** (-20 / 20) / np.std(n)
        discriminant = self.score(src, src + n[:, None])[HF]
        self.assertLess(discriminant, 0.1 * reference)

    def test_delay_and_equal_gain_do_not_matter(self):
        src = source(7)
        delayed = np.vstack([np.zeros((88, 2)), src])[: len(src)]
        early = src[3042:]
        for deg in (delayed, early, src * 2.0, src * 0.5):
            for band, v in self.score(src, deg).items():
                self.assertLess(v, 1e-3, band)

    def test_raw_and_step_scores_agree_in_direction(self):
        src = source(8)
        ps = self.score(src, independent(src, 0.5, 13), "ps")
        raw = self.score(src, independent(src, 0.5, 13), "raw")
        for b in BANDS:
            self.assertGreater(ps[b], 0)
            self.assertGreater(raw[b], 0)

    def test_mono_reference_is_unscorable(self):
        m = band_noise(np.random.default_rng(9))
        self.assertIsNone(self.score(np.stack([m, m], axis=1), np.stack([m, m * 0.5], axis=1)))


class SourceFloor(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.score = Scorer(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_band_far_under_the_signal_is_not_scored(self):
        rng = np.random.default_rng(14)
        sos = butter(6, [200, 3000], btype="band", fs=RATE, output="sos")
        low = sosfiltfilt(sos, rng.standard_normal(RATE * 5))
        high = band_noise(rng) * 1e-4  # ~80 dB under the low band
        src = np.stack([low + high, low + high * 0.9], axis=1)
        res = self.score(src, independent(src, 1.0, 15))
        self.assertIsNone(res[HF])

    def test_a_decode_that_empties_the_image_still_scores_the_worst_case(self):
        src = source(16)
        deg = src.copy()
        deg[:, 1] = 0.0  # right channel silent: ICC undefined in the decode
        res = self.score(src, deg)
        for lo_hi, b in zip(p.ICC_BANDS, BANDS):
            # the far end from a coherent source: 0..7 for the signed ICC, 0..5 for a magnitude
            floor_, ceiling = (5.0, 7.0) if lo_hi[0] < p.ICC_MAGNITUDE_FROM_HZ else (3.5, 5.0)
            self.assertGreater(res[b], floor_, b)
            self.assertLessEqual(res[b], ceiling + 1e-9, b)


class OneBandAtATime(unittest.TestCase):
    """Damage inside one band moves that band and leaves the others where they were."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.score = Scorer(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def decorrelate(src, lo, hi, seed):
        from scipy.signal import istft, stft
        rng = np.random.default_rng(seed)
        f, _, z = stft(src.T, fs=RATE, nperseg=2048)
        m = (f >= lo) & (f < hi)
        for c in range(2):
            level = np.sqrt((np.abs(z[c][m]) ** 2).mean(axis=0, keepdims=True))
            noise_ = (rng.standard_normal(z[c][m].shape) + 1j * rng.standard_normal(z[c][m].shape)) / np.sqrt(2)
            z[c][m] = noise_ * level
        return istft(z, fs=RATE, nperseg=2048)[1].T[: len(src)]

    def test_each_band_is_moved_by_its_own_damage_and_by_little_else(self):
        src = source(30)
        for target in BANDS[:-1]:  # 16-20 kHz holds too little of this source to calibrate
            lo, hi = (int(x) for x in target.split("-"))
            res = self.score(src, self.decorrelate(src, lo, hi, 31))
            self.assertGreater(res[target], 1.0, target)
            for other in BANDS:
                if other != target:
                    self.assertLess(res[other], 0.1 * res[target], (target, other))

    def test_a_lowpass_empties_bands_without_touching_their_image_score_rule(self):
        from scipy.signal import butter as _b, sosfiltfilt as _f
        src = source(32)
        deg = _f(_b(8, 7000, btype="low", fs=RATE, output="sos"), src, axis=0)
        write(os.path.join(self._tmp.name, "r.wav"), src)
        write(os.path.join(self._tmp.name, "d.wav"), deg)
        res = band_icc_error(os.path.join(self._tmp.name, "r.wav"), os.path.join(self._tmp.name, "d.wav"))
        level = res["level_db"]
        self.assertGreater(level["1000-2000"], -1.0)
        self.assertLess(level["12000-16000"], -20.0)
        self.assertLess(level["16000-20000"], -20.0)

    def test_the_level_of_an_identical_decode_is_zero(self):
        src = source(33)
        write(os.path.join(self._tmp.name, "r.wav"), src)
        res = band_icc_error(os.path.join(self._tmp.name, "r.wav"), os.path.join(self._tmp.name, "r.wav"))
        for band, v in res["level_db"].items():
            if v is not None:
                self.assertAlmostEqual(v, 0.0, places=6, msg=band)


class Timing(unittest.TestCase):
    """Above 2 kHz an inter-channel delay is not an image change; below it, it is."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.score = Scorer(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def delay_right(src, seconds):
        n = int(round(seconds * RATE))
        out = src.copy()
        out[:, 1] = np.concatenate([np.zeros(n), src[:-n, 1]]) if n else src[:, 1]
        return out

    def test_a_delay_registers_below_1500_hz_and_not_from_2000(self):
        src = source(40, side=0.2)
        for seconds, limit in ((0.0001, 0.05), (0.0003, 0.05), (0.001, 0.25)):
            res = self.score(src, self.delay_right(src, seconds))
            for band in ("200-500", "500-1000"):
                self.assertGreater(res[band], 0.05, (seconds, band))
            for band in BANDS[3:]:  # 2 kHz and up
                # 1 ms is 5% of a Welch segment, so a very coherent source reads a little (~0.2
                # steps) even there; the response is the same in every band, which is the
                # estimator and not the image.
                self.assertLess(res[band], limit, (seconds, band))
        res = self.score(src, self.delay_right(src, 0.0003))
        self.assertGreater(max(res["200-500"], res["500-1000"]), 0.3)

    def test_intensity_stereo_removing_a_small_delay_is_not_a_loss_of_image(self):
        # The source has a coherent image whose channels differ by two samples (about 45
        # microseconds); the decode carries the same level in phase, as intensity stereo writes
        # it. A band-summed real ICC reads that as a large loss of coherence at high frequency;
        # the per-bin magnitude does not.
        base = source(41, side=0.1)
        ref = self.delay_right(base, 2 / RATE)
        deg = np.stack([base[:, 0], base[:, 0]], axis=1)
        res = self.score(ref, deg)
        for band in BANDS[3:]:
            self.assertLess(res[band], 0.3, band)


class Reader(unittest.TestCase):
    def test_other_formats_raise_and_a_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.wav")
            with wave.open(path, "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(3)
                w.setframerate(RATE)
                w.writeframes(b"\x00" * 600)
            with self.assertRaises(UnsupportedWavFormat):
                read_audio_channels(path)
            import soundfile as sf
            fpath = os.path.join(tmp, "f.wav")
            sf.write(fpath, np.zeros((100, 2), dtype="float32"), RATE, subtype="FLOAT")
            with self.assertRaises(UnsupportedWavFormat):
                read_audio_channels(fpath)
            self.assertEqual(read_audio_channels(os.path.join(tmp, "missing.wav")).shape[0], 0)


class Record(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ref = os.path.join(self._tmp.name, "ref.wav")
        self.deg = os.path.join(self._tmp.name, "deg.wav")
        src = source(20)
        write(self.ref, src)
        write(self.deg, independent(src, 0.5, 21))

    def tearDown(self):
        self._tmp.cleanup()

    def record(self, decoder_name, ffmpeg=("ffmpeg",)):
        with mock.patch.object(p, "decode_audio_info", return_value=(self.deg, ffmpeg[0])):
            return icc_scores(self.ref, self.deg, decoder_name, "x.m4a", self._tmp.name, 2)

    def test_scoring_decoder_and_ffmpeg_are_both_recorded(self):
        rec = self.record("faad3")
        self.assertEqual(set(rec["decoders"]), {"faad3", "ffmpeg"})
        self.assertEqual(rec["version"], 3)

    def test_an_ffmpeg_scorer_is_not_decoded_twice(self):
        with mock.patch.object(p, "decode_audio_info", side_effect=AssertionError):
            rec = icc_scores(self.ref, self.deg, "ffmpeg", "x.m4a", self._tmp.name, 2)
        self.assertEqual(set(rec["decoders"]), {"ffmpeg"})

    def test_xhe_is_not_decoded_with_ffmpeg(self):
        with mock.patch.object(p, "decode_audio_info", side_effect=AssertionError):
            rec = icc_scores(self.ref, self.deg, "faad3", "x.m4a", self._tmp.name, 2, ffmpeg=False)
        self.assertEqual(set(rec["decoders"]), {"faad3"})

    def test_a_fallback_keeps_its_name_and_still_counts_as_ffmpeg(self):
        with mock.patch.object(p, "decode_audio_info", side_effect=AssertionError):
            rec = icc_scores(self.ref, self.deg, "faad3->ffmpeg", "x.m4a", self._tmp.name, 2)
        self.assertEqual(set(rec["decoders"]), {"faad3->ffmpeg", "ffmpeg"})

    def test_a_non_ffmpeg_second_backend_keeps_its_own_name(self):
        rec = self.record("faad3", ffmpeg=("faad2",))
        self.assertEqual(set(rec["decoders"]), {"faad3", "faad2"})


def entry(bands=None, **kw):
    full = {b: 0.1 for b in BANDS}
    res = {"ps": {**full, **(bands or {})}, "raw": dict(full), "level_db": {b: 0.0 for b in BANDS}}
    return {"ic_icc": {"version": 3, "decoders": {"faad3": res}, **kw}}


class BandsPending(unittest.TestCase):
    def test_missing_old_or_broken_records_are_rescored(self):
        old_schema = entry()
        old_schema["ic_icc"]["version"] = 2
        short = entry()
        del short["ic_icc"]["decoders"]["faad3"]["ps"]["16000-20000"]
        no_level = entry()
        del no_level["ic_icc"]["decoders"]["faad3"]["level_db"]
        for e in ({}, {"ic_bands": {HF: 0.1}}, old_schema, short, no_level,
                  {"ic_icc": {"version": 3, "decoders": {}}}, entry({HF: float("nan")})):
            self.assertTrue(bands_pending(e), e)

    def test_finite_and_unscorable_records_are_kept(self):
        for e in (entry(), entry({HF: None}), {"ic_icc": None}):
            self.assertFalse(bands_pending(e), e)


if __name__ == "__main__":
    unittest.main()
