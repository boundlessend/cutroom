"""Transcribe a video with ElevenLabs Scribe.

Extracts mono 16kHz audio via ffmpeg, uploads to Scribe with verbatim +
diarize + audio events + word-level timestamps, writes the full response
to <edit_dir>/transcripts/<video_stem>.json.

Only reuse transcripts with a matching source fingerprint.

Usage:
    python helpers/transcribe.py <video_path>
    python helpers/transcribe.py <video_path> --edit-dir /custom/edit
    python helpers/transcribe.py <video_path> --language en
    python helpers/transcribe.py <video_path> --num-speakers 2
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import requests


SCRIBE_URL = "https://api.elevenlabs.io/v1/speech-to-text"


def load_api_key() -> str:
    """ELEVENLABS_API_KEY from the environment, else from .env in the current directory.
    The environment wins, so a stale .env never overrides the key you exported. A .env
    in the skill directory is not read: a plugin update replaces that directory."""
    v = os.environ.get("ELEVENLABS_API_KEY", "")
    if v:
        return v
    env_file = Path(".env")
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "ELEVENLABS_API_KEY":
                return v.strip().strip('"').strip("'")
    sys.exit("ELEVENLABS_API_KEY is neither in the environment nor in .env in the current directory")


def count_audio_tracks(video_path: Path) -> int:
    """How many audio streams the container holds."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(video_path)],
        capture_output=True, text=True,
    )
    return len([ln for ln in out.stdout.splitlines() if ln.strip()])


def peak_dbfs(wav_path: Path) -> float:
    """Peak level of a 16-bit PCM wav, in dBFS. -inf for digital silence."""
    peak = 0
    with wave.open(str(wav_path), "rb") as w:
        # A chunk at a time: batch mode runs several of these at once, and a two-hour
        # take is 230 MB of 16 kHz mono before the array copy doubles it.
        while frames := w.readframes(1 << 16):
            samples = array.array("h", frames)
            peak = max(peak, max(samples), -min(samples))
    return 20 * math.log10(peak / 32768) if peak > 0 else float("-inf")


def extract_audio(video_path: Path, dest: Path, audio_track: int = 0) -> None:
    cmd = [
        "ffmpeg", "-y", "-i", str(video_path),
        "-map", f"0:a:{audio_track}",
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(dest),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg could not extract audio track {audio_track + 1} of {video_path.name} "
            f"(exit {proc.returncode}): {proc.stderr.strip()[-800:]}"
        )


def call_scribe(
    audio_path: Path,
    api_key: str,
    language: str | None = None,
    num_speakers: int | None = None,
) -> dict:
    data: dict[str, str] = {
        "model_id": "scribe_v2",
        "diarize": "true",
        "tag_audio_events": "true",
        "timestamps_granularity": "word",
    }
    if language:
        data["language_code"] = language
    if num_speakers:
        data["num_speakers"] = str(num_speakers)

    # A timed-out POST may already be billable. Redirects can replay it too.
    try:
        with audio_path.open("rb") as audio:
            response = requests.post(
                SCRIBE_URL, headers={"xi-api-key": api_key},
                files={"file": (audio_path.name, audio, "audio/wav")},
                data=data, timeout=1800, allow_redirects=False,
            )
        if response.status_code != 200:
            raise RuntimeError(f"Scribe HTTP {response.status_code}. Check the job before resubmitting.")
        payload = response.json()
    except requests.RequestException as error:
        raise RuntimeError(
            f"Scribe {type(error).__name__}. Outcome unknown. Check the job before resubmitting."
        ) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("words"), list):
        raise RuntimeError("Invalid Scribe response. Check the job before resubmitting.")
    return payload


def transcript_path(edit_dir: Path, video: Path, audio_track: int = 0) -> Path:
    """Where a video's transcript lands.

    The track belongs in the name, or a rerun with --audio-track hands back the transcript of
    the track it is meant to replace. Track 0 keeps the plain name, so transcripts made before
    the flag existed stay valid. Batch mode tests its cache with this too — one function, so
    the two cannot drift apart.
    """
    suffix = "" if audio_track == 0 else f".track{audio_track}"
    return edit_dir / "transcripts" / f"{video.stem}{suffix}.json"


def source_fingerprint(video: Path, audio_track: int) -> str:
    stat = video.stat()
    identity = [str(video.resolve()), stat.st_size, stat.st_mtime_ns, audio_track]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def read_transcript(path: Path, video: Path, audio_track: int = 0, *, require_source: bool = False) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError(f"Invalid transcript: {path.name}. Check the file before continuing.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("words"), list):
        raise ValueError(f"Missing transcript words: {path.name}")
    if "_cutroom_source" not in payload and not require_source:
        print(f"Warning: {path.name} has no source metadata. Verify the transcript manually.", file=sys.stderr)
    elif payload.get("_cutroom_source") != source_fingerprint(video, audio_track):
        raise ValueError(f"Unverified or mismatched transcript: {path.name}. Keep it and use a separate edit directory.")
    return payload


def cached_transcript(path: Path, video: Path, audio_track: int) -> bool:
    if not path.exists():
        return False
    read_transcript(path, video, audio_track, require_source=True)
    return True


def save_transcript(path: Path, payload: dict, fingerprint: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({**payload, "_cutroom_source": fingerprint}, ensure_ascii=False, indent=2)
    # Exclusive creation also works on media drives without hard links.
    with path.open("x", encoding="utf-8") as output:
        output.write(data)


def transcribe_one(
    video: Path,
    edit_dir: Path,
    api_key: str,
    language: str | None = None,
    num_speakers: int | None = None,
    verbose: bool = True,
    audio_track: int = 0,
) -> Path:
    """Transcribe a single video. Returns path to transcript JSON.

    Reuse a verified transcript without uploading audio.
    """
    transcripts_dir = edit_dir / "transcripts"
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    out_path = transcript_path(edit_dir, video, audio_track)

    if cached_transcript(out_path, video, audio_track):
        if verbose:
            print(f"cached: {out_path.name}")
        return out_path

    if verbose:
        print(f"  extracting audio from {video.name}", flush=True)

    fingerprint = source_fingerprint(video, audio_track)
    n_tracks = count_audio_tracks(video)
    if n_tracks > 1 and verbose:
        print(f"  note: {video.name} has {n_tracks} audio tracks, using track "
              f"{audio_track + 1} (--audio-track to change)", flush=True)

    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        audio = Path(tmp) / f"{video.stem}.wav"
        extract_audio(video, audio, audio_track)

        # Uploading silence costs the same as uploading speech and returns
        # nothing, so catch the wrong-track case before paying for it.
        peak = peak_dbfs(audio)
        if peak < -60.0:
            raise RuntimeError(
                f"track {audio_track + 1} of {video.name} is silent "
                f"(peak {peak:.1f} dBFS) - not uploading. "
                + (f"The file has {n_tracks} audio tracks; try --audio-track "
                   + " or ".join(str(i) for i in range(n_tracks) if i != audio_track) + "."
                   if n_tracks > 1 else "Check the source audio.")
            )

        if source_fingerprint(video, audio_track) != fingerprint:
            raise RuntimeError("Source changed during audio extraction. Upload cancelled.")
        if verbose:
            size_mb = audio.stat().st_size / (1024 * 1024)
            print(f"  uploading {video.stem}.wav ({size_mb:.1f} MB)", flush=True)
        payload = call_scribe(audio, api_key, language, num_speakers)

    save_transcript(out_path, payload, fingerprint)
    dt = time.time() - t0

    if verbose:
        kb = out_path.stat().st_size / 1024
        print(f"  saved: {out_path.name} ({kb:.1f} KB) in {dt:.1f}s")
        if isinstance(payload, dict) and "words" in payload:
            print(f"    words: {len(payload['words'])}")

    return out_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Transcribe a video with ElevenLabs Scribe")
    ap.add_argument("video", type=Path, help="Path to video file")
    ap.add_argument(
        "--edit-dir",
        type=Path,
        default=None,
        help="Edit output directory (default: <video_parent>/edit)",
    )
    ap.add_argument(
        "--language",
        type=str,
        default=None,
        help="Optional ISO language code (e.g., 'en'). Omit to auto-detect.",
    )
    ap.add_argument(
        "--num-speakers",
        type=int,
        default=None,
        help="Optional number of speakers when known. Improves diarization accuracy.",
    )
    ap.add_argument(
        "--audio-track",
        type=int,
        default=0,
        help="Zero-based audio track to transcribe. OBS writes the game on track 0 "
             "and the mic on track 1; without this ffmpeg applies its default audio "
             "stream selection, which picks the track with the most channels.",
    )
    args = ap.parse_args()

    video = args.video.resolve()
    if not video.exists():
        sys.exit(f"video not found: {video}")

    edit_dir = (args.edit_dir or (video.parent / "edit")).resolve()
    api_key = load_api_key()

    transcribe_one(
        video=video,
        edit_dir=edit_dir,
        api_key=api_key,
        language=args.language,
        num_speakers=args.num_speakers,
        audio_track=args.audio_track,
    )


if __name__ == "__main__":
    main()
