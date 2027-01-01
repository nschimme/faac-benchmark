"""A corpus that could not be built completely must not count as built."""

import os
import sys
import tempfile
import unittest
from unittest import mock

from helpers import REPO, write_wav

sys.path.insert(0, REPO)

import setup_datasets as sd


class TestSetupFailure(unittest.TestCase):
    def test_resample_reports_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(sd.ffmpeg.Error):
                sd.resample(os.path.join(tmp, "absent.wav"), os.path.join(tmp, "out.wav"), 24000, 1)

    def test_a_partial_corpus_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            def build():
                os.makedirs(os.path.join(tmp, "c"))
                write_wav(os.path.join(tmp, "c", "first.wav"), sr=24000, ch=1)
                raise KeyboardInterrupt

            with mock.patch.multiple(sd, BASE_DATA_DIR=tmp, BUILD_ORDER=["c"], CORPUS_BUILDERS={"c": ([], build)}), \
                    mock.patch.object(sys, "argv", ["setup_datasets.py"]):
                with self.assertRaises(KeyboardInterrupt):
                    sd.main()
                self.assertFalse(sd.corpus_is_populated("c"))


if __name__ == "__main__":
    unittest.main()
