import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from compare_codecs import auto_detect_saved_json_files


class AutoDetectDedupTest(unittest.TestCase):
    def test_same_file_via_different_spellings_is_listed_once(self):
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                open("r.json", "w").write("[]")
                self.assertEqual(auto_detect_saved_json_files("r.json"), ["r.json"])
            finally:
                os.chdir(old)


if __name__ == "__main__":
    unittest.main()
