#!/usr/bin/env python3
"""Render a multi-speaker conversation JSON into a single audio file plus a
ground-truth transcript whose timestamps come from the real synthesized durations.

    python3 scripts/build_conversation_audio.py \
        --transcript scripts/conversations/multi_speaker_test.json \
        --engine say \
        --out-dir workspace/conversations

Engines:
    say         macOS built-in voices. Free, offline, one distinct voice per speaker.
    elevenlabs  ElevenLabs API (needs ELEVENLABS_API_KEY). Realistic, costs credits.

Outputs (<slug>.*): .wav (16 kHz mono), .mp3, .transcript.json, .transcript.txt, .rttm
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path

SAMPLE_RATE = 16000


@dataclass
class RenderedSegment:
    index: int
    section: str
    speaker: str
    start: float
    end: float
    text: str

    @property
    def duration(self) -> float:
        return round(self.end - self.start, 3)


def require_binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        sys.exit(f"{name} not found on PATH")
    return path


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def to_pcm_wav(src: Path, dest: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
         "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(dest)],
        check=True,
    )


def make_silence(seconds: float, dest: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono", "-t", f"{seconds:.3f}",
         "-c:a", "pcm_s16le", str(dest)],
        check=True,
    )


def synth_say(text: str, voice: str, rate_wpm: int, work: Path, stem: str) -> Path:
    raw = work / f"{stem}.raw.wav"
    subprocess.run(
        ["say", "-v", voice, "-r", str(rate_wpm), "-o", str(raw), "--data-format=LEI16@22050", text],
        check=True,
    )
    wav = work / f"{stem}.wav"
    to_pcm_wav(raw, wav)
    raw.unlink()
    return wav


def synth_elevenlabs(text: str, voice: str, work: Path, stem: str) -> Path:
    import asyncio

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from aeco.tools.video.voiceover import text_to_speech

    mp3 = asyncio.run(text_to_speech(text, voice=voice, output_dir=work))
    wav = work / f"{stem}.wav"
    to_pcm_wav(Path(mp3), wav)
    Path(mp3).unlink()
    return wav


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def format_timestamp(seconds: float) -> str:
    minutes, secs = divmod(seconds, 60)
    return f"{int(minutes):02d}:{secs:06.3f}"


def build(transcript_path: Path, engine: str, out_dir: Path, rate_wpm: int, keep_parts: bool) -> None:
    require_binary("ffmpeg")
    require_binary("ffprobe")
    if engine == "say":
        require_binary("say")
    elif not os.environ.get("ELEVENLABS_API_KEY"):
        from dotenv import load_dotenv  # noqa: PLC0415

        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        if not os.environ.get("ELEVENLABS_API_KEY"):
            sys.exit("ELEVENLABS_API_KEY not set")

    spec = json.loads(transcript_path.read_text())
    speakers = spec["speakers"]
    slug = slugify(transcript_path.stem)

    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{slug}-", dir=out_dir)) if keep_parts \
        else Path(tempfile.mkdtemp(prefix=f"{slug}-"))

    pieces: list[Path] = []
    rendered: list[RenderedSegment] = []
    cursor = 0.0
    index = 0

    for section in spec["sections"]:
        gap_before = float(section.get("pause_before", 0.0))
        if gap_before > 0:
            gap_file = work / f"gap-{slugify(section['id'])}.wav"
            make_silence(gap_before, gap_file)
            pieces.append(gap_file)
            cursor += gap_before

        for segment in section["segments"]:
            speaker = segment["speaker"]
            profile = speakers[speaker]
            stem = f"{index:03d}-{slugify(speaker)}"
            if engine == "say":
                voice = profile["say_voice"]
                clip = synth_say(segment["text"], voice, rate_wpm, work, stem)
            else:
                clip = synth_elevenlabs(segment["text"], profile["elevenlabs_voice"], work, stem)

            spoken = probe_duration(clip)
            rendered.append(RenderedSegment(
                index=index,
                section=section["id"],
                speaker=speaker,
                start=round(cursor, 3),
                end=round(cursor + spoken, 3),
                text=segment["text"],
            ))
            pieces.append(clip)
            cursor += spoken
            index += 1

            pause_after = float(segment.get("pause_after", 0.0))
            if pause_after > 0:
                pause_file = work / f"{stem}-pause.wav"
                make_silence(pause_after, pause_file)
                pieces.append(pause_file)
                cursor += pause_after

    concat_list = work / "concat.txt"
    concat_list.write_text("".join(f"file '{p.resolve()}'\n" for p in pieces))

    wav_out = out_dir / f"{slug}.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", str(concat_list), "-c", "copy", str(wav_out)],
        check=True,
    )
    mp3_out = out_dir / f"{slug}.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_out),
         "-b:a", "96k", str(mp3_out)],
        check=True,
    )

    total = probe_duration(wav_out)
    write_transcripts(spec, rendered, out_dir, slug, engine, total)

    if not keep_parts:
        shutil.rmtree(work, ignore_errors=True)

    print(f"audio      {wav_out}  ({total:.1f}s)")
    print(f"audio      {mp3_out}")
    print(f"transcript {out_dir / f'{slug}.transcript.json'}")
    print(f"transcript {out_dir / f'{slug}.transcript.txt'}")
    print(f"diarization{'':1}{out_dir / f'{slug}.rttm'}")
    print(f"segments   {len(rendered)}  speakers {len(spec['speakers'])}  engine {engine}")


def write_transcripts(spec, rendered: list[RenderedSegment], out_dir: Path,
                      slug: str, engine: str, total: float) -> None:
    section_labels = {s["id"]: s["label"] for s in spec["sections"]}

    ground_truth = {
        "title": spec["title"],
        "engine": engine,
        "sample_rate": SAMPLE_RATE,
        "duration_sec": round(total, 3),
        "speakers": spec["speakers"],
        "segments": [asdict(s) | {"duration": s.duration} for s in rendered],
    }
    (out_dir / f"{slug}.transcript.json").write_text(
        json.dumps(ground_truth, indent=2, ensure_ascii=False) + "\n"
    )

    lines = [
        spec["title"],
        f"engine={engine}  duration={total:.1f}s  segments={len(rendered)}  speakers={len(spec['speakers'])}",
        "",
    ]
    current_section = None
    previous_end = 0.0
    for seg in rendered:
        if seg.section != current_section:
            gap = seg.start - previous_end
            if current_section is not None:
                lines.append(f"\n--- silence {gap:.1f}s ---\n")
            current_section = seg.section
            lines.append(f"[{section_labels[seg.section]}]")
        lines.append(
            f"[{format_timestamp(seg.start)} - {format_timestamp(seg.end)}] {seg.speaker}: {seg.text}"
        )
        previous_end = seg.end
    (out_dir / f"{slug}.transcript.txt").write_text("\n".join(lines) + "\n")

    rttm = [
        f"SPEAKER {slug} 1 {seg.start:.3f} {seg.duration:.3f} <NA> <NA> {seg.speaker} <NA> <NA>"
        for seg in rendered
    ]
    (out_dir / f"{slug}.rttm").write_text("\n".join(rttm) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--transcript", type=Path,
                        default=Path("scripts/conversations/multi_speaker_test.json"))
    parser.add_argument("--engine", choices=["say", "elevenlabs"], default="say")
    parser.add_argument("--out-dir", type=Path, default=Path("workspace/conversations"))
    parser.add_argument("--rate", type=int, default=175, help="words per minute, say engine only")
    parser.add_argument("--keep-parts", action="store_true", help="keep per-line wavs for debugging")
    args = parser.parse_args()

    build(args.transcript, args.engine, args.out_dir, args.rate, args.keep_parts)


if __name__ == "__main__":
    main()
