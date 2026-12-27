import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gate_check import evaluate_gate


class GateCheckTest(unittest.TestCase):
    def test_a_run_without_faad3_decodes_fails(self):
        ok, lines = evaluate_gate([], [])
        self.assertFalse(ok)
        self.assertTrue(any("no FAAD3 decode" in line for line in lines))

    def test_an_intact_decode_passes(self):
        row = {"row_key": "faad3_x", "tool": "FAAD3 x", "scenario": "s", "filename": "f", "decode_valid": True}
        self.assertTrue(evaluate_gate([row], [])[0])


if __name__ == "__main__":
    unittest.main()
