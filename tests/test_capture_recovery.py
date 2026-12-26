"""Simulate stalled native reads and verify the production reopen/mailbox path."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preview


class CaptureRecoveryTests(unittest.TestCase):
    def test_timeout_reopens_and_delivers_latest_sample(self):
        cap = preview.CaptureThread('synthetic', 2560, 1440, 60, 'p010')
        first, second = MagicMock(), MagicMock()
        first.__enter__.return_value.read.return_value = None
        frame = SimpleNamespace(arrival_seconds=100.5)
        def succeed():
            cap._running = False
            return frame
        second.__enter__.return_value.read.side_effect = succeed
        with patch('p010_capture.P010Capture', side_effect=[first,second]) as open_device, patch.object(
                preview.time, 'monotonic', side_effect=[0., 3.1, 100., 100.5]), patch.object(preview.time, 'sleep'):
            cap._run_p010()
        self.assertEqual(open_device.call_count, 2)
        first.__exit__.assert_called_once()
        second.__exit__.assert_called_once()
        self.assertEqual(cap.get_latest(), (frame, 100.5))
        self.assertEqual(cap.frames, 1)
        self.assertEqual(cap.last_error, '')
