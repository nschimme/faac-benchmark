"""The report's headline follows the gates, not timing noise."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class TestHeadline(unittest.TestCase):
    def headline(self, metric, samples=(1.0, 1.0), decoder_diff=None):
        """Headline of a run whose only scenario timed 20% slower."""
        with tempfile.TemporaryDirectory() as tmp:
            for side, time, sample in (('base', 1.0, samples[0]), ('cand', 1.2, samples[1])):
                data = {'lib_size': 1000, 'throughput_metric': metric, 'throughput_samples': {'clip': [sample] * 5},
                        'matrix': {'x': {'scenario': '48k_stereo_64k', 'filename': 'x.wav', 'aac': 'x.m4a',
                                         'md5': 'same', 'mos': 4.0, 'time': time, 'size': 1000,
                                         'bitrate': 64.0, 'object_type': 'LC'}}}
                if side == 'cand' and decoder_diff:
                    data['decoder_diff'] = decoder_diff
                (Path(tmp) / f'run_{side}.json').write_text(json.dumps(data))
            out = Path(tmp) / 'summary.md'
            subprocess.run([sys.executable, str(REPO / 'compare_results.py'), tmp, '--skip-graphs',
                            '--output', str(Path(tmp) / 'r.md'), '--summary-output', str(out)], capture_output=True)
            return out.read_text().splitlines()[0]

    def test_counted_instructions_overrule_timings(self):
        self.assertNotIn('Performance', self.headline('cachegrind'))
        self.assertIn('Performance', self.headline('timing'))

    def test_more_instructions_are_reported(self):
        self.assertIn('Performance', self.headline('cachegrind', (1.0, 1.03)))

    def test_changed_decoder_output_is_not_a_regression(self):
        case = {'file': 'x.m4a', 'base_frames': 3, 'cand_frames': 3, 'mos_base': 4.0, 'mos_cand': 4.0}
        block = {'streams': 1, 'unchanged': 0, 'changed': [case], 'failed': []}
        self.assertIn('Decoder Output Changed', self.headline('cachegrind', decoder_diff=block))


if __name__ == '__main__':
    unittest.main()
