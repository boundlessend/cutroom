"""Local transcription fixtures. No provider or credentials required."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "helpers"))
import transcribe
import transcribe_batch
import transcribe_local


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.video = self.root / "take.mov"
        self.video.write_bytes(b"synthetic")
        self.edit = self.root / "edit"

    def test_paid_request_is_not_replayed_or_logged(self):
        for status in (None, 307, 429, 503):
            with self.subTest(status=status), patch.object(transcribe.requests, "post") as post:
                if status is None:
                    post.side_effect = transcribe.requests.ReadTimeout("private detail")
                else:
                    post.return_value.status_code = status
                    post.return_value.text = "private detail"
                with self.assertRaises(RuntimeError) as caught:
                    transcribe.call_scribe(self.video, "")
                self.assertNotIn("private detail", str(caught.exception))
                post.assert_called_once()
                self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_batch_checks_all_names_before_upload(self):
        (self.root / "take.mp4").touch()
        with patch.object(sys, "argv", ["batch", str(self.root)]), patch.object(transcribe_batch, "load_api_key") as key:
            with self.assertRaisesRegex(ValueError, "collision"):
                transcribe_batch.main()
            key.assert_not_called()

    def test_local_and_paid_share_verified_cache(self):
        with patch.object(transcribe_local, "count_audio_tracks", return_value=1), \
                patch.object(transcribe_local, "extract_audio"), patch.object(transcribe_local, "peak_dbfs", return_value=-5), \
                patch.object(transcribe_local, "run_whisper", return_value={"segments": [], "text": ""}):
            saved = transcribe_local.transcribe_local_one(self.video, self.edit, "en", 0)
        original = saved.read_bytes()
        with patch.object(transcribe, "call_scribe") as send:
            self.assertEqual(saved, transcribe.transcribe_one(self.video, self.edit, ""))
            with self.assertRaises(ValueError):
                transcribe.read_transcript(saved, self.video, 1)
            other = self.root / "take.mp4"
            other.write_bytes(b"synthetic")
            with self.assertRaises(ValueError):
                transcribe.transcribe_one(other, self.edit, "")
            self.video.write_bytes(b"new")
            with self.assertRaises(ValueError):
                transcribe.transcribe_one(self.video, self.edit, "")
            send.assert_not_called()
        self.assertEqual(saved.read_bytes(), original)

    def test_legacy_is_readable_but_never_automatically_reused(self):
        path = transcribe.transcript_path(self.edit, self.video)
        path.parent.mkdir(parents=True)
        path.write_text('{"words":[]}')
        with contextlib.redirect_stderr(io.StringIO()) as warning:
            self.assertEqual(transcribe.read_transcript(path, self.video)["words"], [])
        self.assertIn("no source metadata", warning.getvalue())
        with self.assertRaises(ValueError):
            transcribe.cached_transcript(path, self.video, 0)
        with self.assertRaises(FileExistsError):
            transcribe.save_transcript(path, {"words": []}, "other")
        self.assertEqual(path.read_text(), '{"words":[]}')
