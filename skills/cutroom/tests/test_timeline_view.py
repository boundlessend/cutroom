"""Synthetic tests for the filmstrip, waveform and mixed aspect ratios."""

import json
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[1] / "helpers"))
import timeline_view


class TimelineTests(unittest.TestCase):
    def test_last_frame_at_eof(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "tail.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:r=25:d=1",
                            "-vf", "drawbox=c=white:t=fill:enable='eq(n,24)'", "-c:v", "libx264", str(video)],
                           check=True, timeout=15)
            first, last = timeline_view.extract_frames(video, 0, 1, 2, Path(d))
            with Image.open(first) as a, Image.open(last) as b:
                self.assertLess(a.getpixel((1, 1))[0], 10)
                self.assertGreater(b.getpixel((1, 1))[0], 240)
            frames = timeline_view.extract_frames(video, 0.8, 1, 10, Path(d))
            self.assertEqual(len(frames), 10)
            for path in frames[-2:]:
                with Image.open(path) as tail:
                    self.assertGreater(tail.getpixel((1, 1))[0], 240)

    def test_waveform_keeps_tail_and_short_clips(self):
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "tail.wav"
            pcm = np.zeros(3200, dtype="<i2")
            pcm[2880:] = 16000
            with wave.open(str(audio), "wb") as stream:
                stream.setparams((1, 2, 16000, 0, "NONE", ""))
                stream.writeframes(pcm.tobytes())
            for count in (2000, 4000):
                envelope = timeline_view.compute_envelope(audio, 0, 0.2, 0, count)
                self.assertEqual(len(envelope), count)
                self.assertEqual(envelope[-1], 1)
                self.assertFalse(envelope[:count * 9 // 10].any())

    def test_mixed_orientation_sheet_keeps_wide_frame(self):
        with tempfile.TemporaryDirectory() as d:
            edl = Path(d) / "edl.json"
            out = Path(d) / "sheet.png"
            edl.write_text(json.dumps({"sources": {"v": "v", "h": "h"},
                                       "ranges": [{"source": k, "start": 0, "end": 1} for k in "vhv"]}))
            def frame(src, t, dest, height):
                return Image.new("RGB", (240 if src.name == "h" else 60, height), "red")
            with patch.object(timeline_view, "frame_at", side_effect=frame):
                timeline_view.render_edl_sheet(edl, out, max_width=800)
            with Image.open(out) as sheet:
                self.assertGreaterEqual(sheet.width, 724)
                self.assertEqual(sheet.getpixel((720, 200)), (255, 0, 0))
