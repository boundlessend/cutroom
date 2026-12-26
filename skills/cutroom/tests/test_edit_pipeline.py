"""Regression checks for EDL production, segmentation and delivery."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

HELPERS = Path(__file__).parents[1] / "helpers"
sys.path.insert(0, str(HELPERS))
import grade
import parts
import render
import tighten
import verify_render


def cli(module, *args, check=True):
    return subprocess.run(
        [sys.executable, "-B", module.__file__, *args],
        capture_output=True, text=True, timeout=30, check=check,
    )


class EditPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.source = Path(tmp.name) / "take.mp4"
        # Black except for the frame immediately before a cut at 1s.
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x90:r=25:d=3",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3",
            "-f", "lavfi", "-i", "sine=frequency=300:duration=3",
            "-map", "0:v", "-map", "1:a", "-map", "2:a",
            "-vf", "drawbox=c=white:t=fill:enable='eq(n,24)'",
            "-c:v", "libx264", "-c:a", "aac", cls.source,
        ], check=True, timeout=15)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.edl = self.root / "edl.json"
        self.data = {"sources": {"a": str(self.source)}, "ranges": [{"source": "a", "start": 0, "end": 1}]}
        self.edl.write_text(json.dumps(self.data))
        self.output = self.root / "out.mp4"
        self.tr = self.root / "transcripts" / "take.track1.json"
        self.tr.parent.mkdir()
        self.tr.write_text(json.dumps({"words": [
            {"text": "first", "start": 0.1, "end": 0.4, "type": "word"},
            {"text": "second", "start": 0.5, "end": 0.9, "type": "word"},
            {"text": "last", "start": 1.1, "end": 2.98, "type": "word"},
        ]}))

    def test_collisions_fail_before_any_writes(self):
        # Disposable links exercise the case where two different names denote one input.
        linked = self.root / "alias.mp4"
        copy = self.root / "copy.mp4"
        copy.write_bytes(self.source.read_bytes())
        linked.hardlink_to(copy)
        self.data["sources"]["a"] = str(copy)
        self.edl.write_text(json.dumps(self.data))
        for output in (copy, linked, self.edl):
            with self.subTest(output=output), patch.object(sys, "argv", ["render", str(self.edl), "-o", str(output)]), \
                    patch.object(render, "extract_all_segments") as extract, patch.object(render, "ffmpeg"):
                with self.assertRaises(SystemExit):
                    render.main()
                extract.assert_not_called()
        for suffix in (".base.mov", ".base.concat.txt", ".composite.mov", ".srt"):
            asset = self.output.with_suffix(suffix)
            asset.write_text("asset")
            self.data["ass"] = str(asset)
            self.data["audio_track"] = 1
            self.edl.write_text(json.dumps(self.data))
            with self.subTest(asset=asset):
                result = cli(render, self.edl, "-o", self.output, "--build-subtitles", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("overwrite", result.stderr)
                self.assertEqual(asset.read_text(), "asset")
                self.assertFalse((self.root / "clips_graded").exists())

    def test_cache_paths_and_aliases_are_protected(self):
        segment, = render.extract_all_segments(self.data, self.root, preview=False, canvas=(144, 80))
        original = segment.read_bytes()
        alias = self.root / "linked.mov"
        alias.hardlink_to(segment)
        self.output.with_suffix(".base.mov").symlink_to(segment)
        for output in (segment, alias, self.output, self.root / "clips_draft" / "new.mov",
                       self.root / "clips_preview" / "new.part.mov"):
            with self.subTest(output=output):
                result = cli(render, self.edl, "-o", output, "--size", "144x80", "--no-loudnorm", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("overwrite", result.stderr)
                self.assertEqual(segment.read_bytes(), original)

    def test_case_aliases(self):
        alternate = self.source.with_name("TAKE.MP4")
        if alternate.exists() and alternate.samefile(self.source):
            with self.assertRaisesRegex(SystemExit, "overwrite"):
                render.check_output_paths(self.root, [self.source], [alternate])
        with self.assertRaisesRegex(SystemExit, "overwrite"):
            render.check_output_paths(self.root, [], [self.root / "CLIPS_GRADED" / "new.mov"])

    def test_selected_track_padding_and_new_subtitle_folder(self):
        cli(tighten, self.source, "--transcript", self.tr, "--audio-track", "1", "-o", self.edl)
        edl = json.loads(self.edl.read_text())
        self.assertEqual(edl["audio_track"], 1)
        self.assertEqual(edl["ranges"][-1]["end"], 3)
        output = self.root / "new" / "clip.mp4"
        cli(render, self.edl, "--size", "160x90", "--build-subtitles", "-o", output)
        self.assertIn("SECOND", output.with_suffix(".srt").read_text())
        self.assertGreater(render.loudness(output)[1], -50)
        self.assertAlmostEqual(verify_render.video_duration(output), 3, places=3)

    def test_reject_mid_word_removal(self):
        for span in ("0.6-0.8", "0.5-0.8", "0.6-0.9"):
            result = cli(tighten, self.source, "--transcript", self.tr, "--audio-track", "1",
                         "--remove", span, "-o", self.edl, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("inside", result.stderr)
        cli(tighten, self.source, "--transcript", self.tr, "--audio-track", "1",
            "--remove", "0.5-0.9", "-o", self.edl)
        self.assertNotIn("second", self.edl.read_text())

    def test_short_extract_is_not_cached(self):
        self.data["ranges"][0].update(start=1.9, end=3.14)
        self.edl.write_text(json.dumps(self.data))
        result = cli(render, self.edl, "--size", "160x90", "--no-loudnorm", "-o", self.output, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("frames", result.stderr)
        self.assertFalse(list((self.root / "clips_graded").glob("*.mov")))

    def test_silence_survives_default_render_and_check(self):
        cli(render, self.edl, "--size", "160x90", "-o", self.output)
        self.assertEqual(render.loudness(self.output)[1], float("-inf"))
        self.assertNotIn("CHECK", cli(verify_render, self.output, self.edl).stdout)

    def test_minimum_and_subtitle_free_part(self):
        self.data["ranges"].append({"source": "a", "start": 1, "end": 2})
        self.data["subtitles"] = "titles.srt"
        (self.root / "titles.srt").write_text("1\n00:00:00,100 --> 00:00:00,500\nHello\n")
        self.edl.write_text(json.dumps(self.data))
        cli(parts, self.edl, "--min", "1", "--max", "1")
        self.assertIn("Hello", (self.root / "edl_part1.srt").read_text())
        second = self.root / "edl_part2.json"
        self.assertNotIn("subtitles", json.loads(second.read_text()))
        cli(render, second, "--size", "160x90", "--no-loudnorm", "-o", self.output)

    def test_invalid_bounds(self):
        for lo, hi in (("2", "1"), ("nan", "2"), ("1", "inf"), ("-1", "2"), ("0", "0")):
            with self.subTest(lo=lo, hi=hi):
                result = cli(parts, self.edl, "--min", lo, "--max", hi, check=False)
                self.assertEqual(result.returncode, 2)

    def test_parts_use_whole_frames(self):
        rate = "24000/1001"
        self.data.update(audio_track=1)
        self.data["ranges"][0]["end"] = 90
        self.edl.write_text(json.dumps(self.data))
        self.tr.write_text(json.dumps({"words": [{"start": 59, "end": 59.7}, {"start": 60.3, "end": 61}]}))
        cli(parts, self.edl, "--max", "60", "--fps", rate)
        durations = [parts.edl_duration(json.loads(path.read_text()), rate)
                     for path in self.root.glob("edl_part*.json")]
        self.assertEqual(len(durations), 2)
        self.assertLessEqual(max(durations), 60)
        self.assertAlmostEqual(sum(durations), parts.edl_duration(self.data, rate))

    def test_split_before_gap_midpoint_and_around_overlay(self):
        rate = "24000/1001"
        self.data.update(audio_track=1)
        self.data["ranges"][0]["end"] = 100
        self.tr.write_text(json.dumps({"words": [{"start": 59, "end": 59.7}, {"start": 61, "end": 62}]}))
        for overlays, expected_frames in (([], 1438), ([{"start_in_output": 60, "duration": 1}], 1434)):
            self.data["overlays"] = overlays
            self.edl.write_text(json.dumps(self.data))
            cli(parts, self.edl, "--max", "60", "--fps", rate)
            first = json.loads((self.root / "edl_part1.json").read_text())
            self.assertAlmostEqual(parts.edl_duration(first, rate), expected_frames * 1001 / 24000)

    def test_seam_neighbors(self):
        sheet = self.root / "seam.png"
        self.assertEqual(verify_render.seams_and_edges(self.source, [1.0], 25, sheet), [0])
        with Image.open(sheet) as image:
            self.assertGreater(image.getpixel((60, 33))[0], 230)
            self.assertLess(image.getpixel((180, 33))[0], 20)

    def test_no_recognized_speech(self):
        with patch.object(verify_render, "run_whisper", return_value={"segments": []}):
            report = verify_render.word_diff(self.source, "en", ["hello", "world"], [])
            self.assertIn("CHECK", report[-1])
            self.assertIn("2", report[-1])
            self.assertEqual(len(verify_render.word_diff(self.source, "en", [], [])), 1)

    def test_grade_cache_and_luminance(self):
        self.assertAlmostEqual(grade._sample_frame_stats(self.source, 1, 1)["y_mean"], 16 / 255)
        self.data["grade"] = "auto"
        with patch.object(render, "auto_grade_for_clip", wraps=grade.auto_grade_for_clip) as analyze:
            for start in (0, 0, 0.2):
                self.data["ranges"][0]["start"] = start
                render.extract_all_segments(self.data, self.root, preview=False, canvas=(160, 90))
            self.assertEqual(analyze.call_count, 2)

    def test_transcript_read_once_per_render(self):
        self.data.update(audio_track=1)
        self.data["ranges"] *= 100
        out = self.root / "captions.srt"
        with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
            render.build_master_srt(self.data, self.root, out, "25")
            self.assertEqual(sum(call.args[0] == self.tr for call in read.call_args_list), 1)
        self.assertEqual(out.read_text().count("SECOND"), 100)


if __name__ == "__main__":
    unittest.main()
