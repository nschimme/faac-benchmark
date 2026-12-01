"""Filling in band scores on an existing results file leaves the other scores alone."""

import concurrent.futures
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phase3_stereo
from test_band_coherence import noise, write


class BandBackfill(unittest.TestCase):
    def run_phase3(self, tmp, entry):
        results = os.path.join(tmp, "results.json")
        wav = os.path.join(tmp, "clip.wav")
        write(wav, np.stack([noise(1), noise(2)], axis=1))
        with open(results, "w") as f:
            json.dump({"matrix": {"k": dict(entry, scenario="s", filename="clip.wav")}}, f)
        with mock.patch.object(phase3_stereo, "SCENARIOS", {"s": {"channels": 2, "corpus": tmp}}), \
             mock.patch.object(phase3_stereo, "corpus_dir", return_value=tmp), \
             mock.patch.object(phase3_stereo, "resolve_scoring_decoder", return_value=(None, None)), \
             mock.patch.object(phase3_stereo, "get_aac_path", return_value=wav), \
             mock.patch.object(phase3_stereo, "WorkerPool",
                               lambda max_workers, initializer: concurrent.futures.ThreadPoolExecutor(1)), \
             mock.patch.object(sys, "argv", ["phase3", results, tmp, tmp, "--skip-transient"]):
            phase3_stereo.main()
        self.assertFalse(os.path.exists(results + ".tmp"))
        with open(results) as f:
            return json.load(f)["matrix"]["k"]

    def test_an_existing_broadband_score_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = self.run_phase3(tmp, {"ic_err": 0.25})
        self.assertEqual(row["ic_err"], 0.25)
        self.assertEqual(row["ic_decoder"], "ffmpeg")
        self.assertEqual(len(row["ic_bands"]), 3)

    def test_a_missing_broadband_score_leaves_complete_bands_alone(self):
        bands = {"5000-8000": 0.1, "8000-12000": 0.2, "12000-16000": 0.3}
        with tempfile.TemporaryDirectory() as tmp:
            row = self.run_phase3(tmp, {"ic_bands": bands, "ic_decoder": "faad3"})
        self.assertIsNotNone(row["ic_err"])
        self.assertEqual((row["ic_bands"], row["ic_decoder"]), (bands, "faad3"))


if __name__ == "__main__":
    unittest.main()
