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
        ok, lines = evaluate_gate([row], [])
        self.assertTrue(ok)
        self.assertTrue(any(line.startswith("WARN: no PNS-free") for line in lines))

    def test_conformance_skips_only_the_streams_ffmpeg_gets_wrong(self):
        row = {"row_key": "faad3_x", "tool": "FAAD3 x", "scenario": "s", "filename": "f", "decode_valid": True,
               "encoder_row_key": "faac_x_nopns_hev2", "profile": "hev2", "conformance_snr_db": 30.0}
        self.assertTrue(evaluate_gate([row], [])[0])
        for key, profile in (("faac_x_nopns_he", "he"), ("fdkaac_x_hev2", "hev2")):
            self.assertFalse(evaluate_gate([dict(row, encoder_row_key=key, profile=profile)], [])[0])

    def test_a_faad3_without_xhe_aac_is_not_held_to_it(self):
        def row(name, profile, error=None):
            return {"row_key": "faad3_x", "tool": "FAAD3 x", "scenario": "s", "filename": name,
                    "profile": profile, "decode_valid": error is None, "decode_error": error}
        refused = "Decode failed: Failed to open FAAD decoder: Unsupported configuration"
        lc = row("a", "lc")
        ok, lines = evaluate_gate([lc, row("a", "usac", refused), row("b", "usac", refused)], [])
        self.assertTrue(ok)
        self.assertTrue(any("no xHE-AAC support, 2 streams" in line for line in lines))
        self.assertFalse(evaluate_gate([lc, row("a", "usac"), row("b", "usac", refused)], [])[0])
        self.assertFalse(evaluate_gate([lc, row("a", "usac", "Decode failed: crashed")], [])[0])
        self.assertFalse(evaluate_gate([row("a", "usac", refused)], [])[0])


if __name__ == "__main__":
    unittest.main()
