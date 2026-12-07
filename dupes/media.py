"""Read-only similarity analysis for pictures, video, and text-bearing PDFs."""

import json
import re
import shutil
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from itertools import combinations

from .scan import IMAGES, VIDEOS, opened


@dataclass
class Sample:
    file: object
    fingerprints: object
    details: dict


def fingerprint(image):
    from PIL import Image

    image = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(image.getdata())
    bits = [pixels[y * 9 + x] > pixels[y * 9 + x + 1] for y in range(8) for x in range(8)]
    return sum(1 << i for i, bit in enumerate(bits) if bit)


def image_sample(file):
    from PIL import Image, ImageOps, ImageStat

    with opened(file) as stream, Image.open(stream) as raw:
        image = ImageOps.exif_transpose(raw)
        # A flat image has little structure, so color is needed to disambiguate it.
        rgb = image.convert("RGB").resize((16, 16))
        color = tuple(ImageStat.Stat(rgb).mean)
        aspect = min(image.size) / max(image.size)
        return Sample(file, [(fingerprint(image), color, aspect)],
                      {"width": image.width, "height": image.height, "format": raw.format,
                       "frames": getattr(raw, "n_frames", 1)})


def pdf_sample(file):
    from pypdf import PdfReader

    with opened(file) as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDF")
        tokens = []
        marked = bool(reader.get_fields())
        for page in reader.pages:
            if page.get("/Annots"):
                marked = True
            contents = unicodedata.normalize("NFKC", page.extract_text() or "").casefold()
            tokens.extend(re.findall(r"\w+", contents))
        if len(tokens) < 20:
            raise ValueError("Too little extractable text for reliable PDF matching")
        shingles = set(zip(tokens, tokens[1:], tokens[2:], tokens[3:], tokens[4:]))
        return Sample(file, shingles, {"pages": len(reader.pages), "words": len(tokens),
                                      "annotations_or_forms": marked})


def video_tools():
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
        except ImportError as error:
            raise ValueError("Install the media extra or put FFmpeg on PATH") from error
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    return ffmpeg, shutil.which("ffprobe")


def video_sample(file, ffmpeg, ffprobe):
    from PIL import Image, ImageStat

    with opened(file):
        if ffprobe:
            output = subprocess.run([ffprobe, "-v", "error", "-protocol_whitelist", "file",
                                     "-show_format", "-show_streams",
                                     "-of", "json", file.path], capture_output=True, check=True,
                                    timeout=30)
            probe = json.loads(output.stdout)
            details = next((s for s in probe["streams"] if s["codec_type"] == "video"
                            and not s.get("disposition", {}).get("attached_pic")), None)
            if not details:
                raise ValueError("No video stream")
            duration = float(probe["format"]["duration"])
            width, height = details["width"], details["height"]
            codec = details["codec_name"]
            stream_index = str(details["index"])
            streams = [s.get("codec_name", "unknown") for s in probe["streams"]
                       if s.get("codec_type") in {"audio", "subtitle"}]
        else:
            probe = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-protocol_whitelist",
                                    "file", "-i", file.path], capture_output=True, timeout=30)
            description = probe.stderr.decode(errors="replace")
            time_match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", description)
            matches = re.finditer(r"Stream #0:(\d+)[^\n]+?Video: (\w+)[^\n]+?"
                                  r"\b(\d{2,})x(\d{2,})\b[^\n]*", description)
            video_match = next((m for m in matches if "attached pic" not in m[0]), None)
            if not time_match or not video_match:
                raise ValueError("Could not identify duration and a playable video stream")
            hours, minutes, seconds = map(float, time_match.groups())
            duration = hours * 3600 + minutes * 60 + seconds
            stream_index, codec, width, height = video_match.groups()
            width, height = int(width), int(height)
            streams = re.findall(r"\b(?:Audio|Subtitle): (\w+)", description)
        if not 0 < duration < float("inf") or not width or not height:
            raise ValueError("Video duration or dimensions unavailable")
        signatures = []
        for position in (0.12, 0.24, 0.38, 0.50, 0.62, 0.76, 0.88):
            cmd = [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                   "-ss", str(position * duration),
                   "-i", file.path, "-map", f"0:{stream_index}" if stream_index else "0:V:0",
                   "-frames:v", "1", "-vf", "scale=32:32", "-f", "rawvideo",
                   "-pix_fmt", "rgb24", "pipe:1"]
            frame = subprocess.run(cmd, capture_output=True, check=True, timeout=45).stdout
            if len(frame) != 32 * 32 * 3:
                raise ValueError("Could not sample a video frame")
            image = Image.frombytes("RGB", (32, 32), frame)
            signatures.append((fingerprint(image), tuple(ImageStat.Stat(image).mean), width / height))
    return Sample(file, signatures, {"seconds": round(duration, 3), "width": width,
                                     "height": height, "codec": codec,
                                     "audio_or_subtitle_codecs": streams})


def pixel_score(a, b):
    bits = 1 - bin(a[0] ^ b[0]).count("1") / 64
    color = 1 - sum(abs(x - y) for x, y in zip(a[1], b[1])) / (3 * 255)
    aspect = min(a[2], b[2]) / max(a[2], b[2])
    return 0.70 * bits + 0.20 * color + 0.10 * aspect


def score(a, b, kind, duration_tolerance):
    if kind == "pdf":
        return len(a.fingerprints & b.fingerprints) / len(a.fingerprints | b.fingerprints)
    if kind == "video":
        duration = max(a.details["seconds"], b.details["seconds"])
        if duration and abs(a.details["seconds"] - b.details["seconds"]) / duration > duration_tolerance:
            return 0
        scores = sorted(pixel_score(x, y) for x, y in zip(a.fingerprints, b.fingerprints))
        return scores[1]  # At least six of seven frame pairs must clear the threshold.
    return pixel_score(a.fingerprints[0], b.fingerprints[0])


def search(files, kind, threshold, duration_tolerance, warnings):
    if kind == "pdf":
        try:
            import pypdf  # noqa: F401
        except ImportError as error:
            raise ValueError("Install PDF support with pip install '.[media]'") from error
        extensions, sample = {"pdf"}, pdf_sample
    else:
        try:
            import PIL  # noqa: F401
        except ImportError as error:
            raise ValueError("Install image and video support with pip install '.[media]'") from error
        if kind == "image":
            extensions, sample = IMAGES, image_sample
        else:
            extensions = VIDEOS
            ffmpeg, ffprobe = video_tools()

            def sample(file):
                return video_sample(file, ffmpeg, ffprobe)

    samples = []
    for file in sorted(files, key=lambda f: f.path):
        if file.path.rsplit(".", 1)[-1].lower() not in extensions:
            continue
        try:
            samples.append(sample(file))
        except Exception as error:
            # Media decoders surface format-specific exceptions for damaged files.
            warnings.append(f"{file.path!r}: {error or type(error).__name__}")
    pairs = []
    for a, b in combinations(samples, 2):
        if (a.file.device, a.file.inode) == (b.file.device, b.file.inode):
            continue
        similarity = score(a, b, kind, duration_tolerance)
        if similarity > 0 and similarity >= threshold:
            pairs.append((similarity, a, b))
    pairs.sort(key=lambda p: (-p[0], p[1].file.path, p[2].file.path))
    return pairs, len(samples)


def display(pairs, interactive):
    from .actions import require_terminal

    if interactive:
        require_terminal()
    for number, (similarity, a, b) in enumerate(pairs, 1):
        print(f"\nPair {number}/{len(pairs)} · similarity {similarity:.1%}")
        for i, sample in enumerate((a, b), 1):
            print(f"  [{i}] {sample.file.path!r}  {json.dumps(sample.details)}")
        if interactive:
            while True:
                answer = input("Enter for next pair, 1 or 2 to preview, q to quit: ").strip()
                if answer == "q":
                    return
                if not answer:
                    break
                if answer in {"1", "2"}:
                    file = (a, b)[int(answer) - 1].file
                    try:
                        with opened(file):
                            subprocess.run(["open" if sys.platform == "darwin" else "xdg-open",
                                            file.path], check=True)
                    except (OSError, subprocess.CalledProcessError) as error:
                        print(f"Could not open preview: {error}", file=sys.stderr)
