"""Filling in band scores on an existing results file leaves the other scores alone."""

import concurrent.futures
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phase3_stereo
from test_stereo_axis import source, write


class BandBackfill(unittest.TestCase):
    def run_phase3(self, tmp, entry):
        results = os.path.join(tmp, "results.json")
        wav = os.path.join(tmp, "clip.wav")
        write(wav, source(1))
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
        self.assertEqual(row["ic_icc"]["version"], 3)
        self.assertIn("ffmpeg", row["ic_icc"]["decoders"])
        self.assertEqual(len(row["ic_icc"]["decoders"]["ffmpeg"]["ps"]), 9)
        self.assertEqual(len(row["ic_icc"]["decoders"]["ffmpeg"]["level_db"]), 9)

    def test_a_complete_stereo_record_is_left_alone(self):
        full = {f"{lo}-{hi}": 0.1 for lo, hi in phase3_stereo.ICC_BANDS}
        record = {"version": 3, "decoders": {"faad3": {"ps": full, "raw": full, "level_db": full}}}
        with tempfile.TemporaryDirectory() as tmp:
            row = self.run_phase3(tmp, {"ic_icc": record})
        self.assertIsNotNone(row["ic_err"])
        self.assertEqual(row["ic_icc"], record)

    def test_a_record_from_an_older_metric_is_rescored(self):
        old_msc = {"ic_bands": {"5000-8000": 0.1, "8000-12000": 0.2, "12000-16000": 0.3}, "ic_decoder": "faad3"}
        three_band = {"ic_icc": {"version": 1, "decoders": {"faad3": {"ps": {"12000-16000": 0.1}, "raw": {}}}}}
        for old in (old_msc, three_band):
            with tempfile.TemporaryDirectory() as tmp:
                row = self.run_phase3(tmp, old)
            self.assertEqual(row["ic_icc"]["version"], 3)


if __name__ == "__main__":
    unittest.main()
