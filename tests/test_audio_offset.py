"""Check the real audio delay line with known stereo impulses and no sound device."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preview


class AudioOffsetTests(unittest.TestCase):
    def test_delay_is_bounded_and_native_resumes_immediately(self):
        audio = preview.AudioPassthrough()
        caps = {'max_output_channels': 2, 'max_input_channels': 2}
        with patch.object(preview.sd, 'query_devices', return_value=caps), patch.object(preview.sd, 'Stream') as stream:
            audio.start(0, 1, blocksize=256)
            self.addCleanup(audio.stop)
            callback = stream.call_args.kwargs['callback']
            ring = audio._ring
            for offset in (0., 1000./60, 1000./30, 40.+1000./30, -15.+1000./30, -15., 0.):
                audio.set_delay_ms(offset)
                signal = np.zeros((32768, 2), dtype=np.float32)
                response = np.zeros_like(signal)
                signal[256] = [1., -.5]
                for pos in range(0, len(signal), 256):
                    callback(signal[pos:pos+256], response[pos:pos+256], 256, None, None)
                delay_samples = max(0, int(offset * .001 * audio.SR))
                np.testing.assert_array_equal(response[256+delay_samples], signal[256])
                self.assertEqual(np.count_nonzero(response), 2)
                self.assertIs(audio._ring, ring)
