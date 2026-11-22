from __future__ import annotations

import asyncio
import subprocess

from app.config import settings


def _escape_drawtext(text: str) -> str:
    """Make `text` safe to drop inside drawtext=text='...' in a filtergraph.

    FFmpeg unescapes a filtergraph in two passes and the quotes only survive the
    first, so a bare `:` still reaches the option parser and ends the drawtext
    argument early. Quoting alone and backslashes alone both fail; only the two
    together work (checked on ffmpeg 7.1).

    Apostrophes are dropped rather than escaped — closing the quote, emitting an
    escaped one and reopening is more machinery than a mock caption deserves.
    """
    return (
        text.replace("\\", "\\\\")   # first, so later backslashes are not doubled again
            .replace("'", "")
            .replace(":", "\\:")
            .replace("%", "\\%")   # drawtext expands %{...} sequences
    )


class MockProvider:
    """Generates a short test clip with FFmpeg (color bars + text) instead of calling fal.ai."""

    async def generate_clip(
        self,
        image_path: str,
        prompt: str,
        duration_s: int,
        aspect_ratio: str,
        model: str,
        out_path: str,
        end_image_path: str | None = None,
    ) -> str:
        # Use the input image as background, overlay with prompt text
        short_prompt = _escape_drawtext(prompt[:60])
        w, h = settings.output_width, settings.output_height
        fit = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={settings.output_fps}"
        )
        caption = (
            f"drawtext=text='{short_prompt}':fontsize=24:fontcolor=white:"
            f"x=(w-text_w)/2:y=h-60:box=1:boxcolor=black@0.6:boxborderw=8"
        )

        if end_image_path is None:
            inputs = ["-loop", "1", "-t", str(duration_s), "-i", image_path]
            graph = f"[0:v]{fit},{caption}[v]"
        else:
            # Start image fading into the end image, so a free mock run shows
            # that the end frame reached the provider -- and that the last frame
            # a chained next scene extracts really is that image. The fade ends
            # 1s before the clip does, leaving the end image on screen intact.
            fade = max(duration_s - 2, 1)
            inputs = [
                "-loop", "1", "-t", str(duration_s), "-i", image_path,
                "-loop", "1", "-t", str(duration_s), "-i", end_image_path,
            ]
            graph = (
                f"[0:v]{fit}[a];[1:v]{fit}[b];"
                f"[a][b]xfade=transition=fade:duration={fade}:offset=1,"
                f"trim=duration={duration_s},{caption}[v]"
            )

        cmd = [
            "ffmpeg", "-y", *inputs,
            "-filter_complex", graph, "-map", "[v]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-an", out_path,
        ]

        # Simulate some processing time
        await asyncio.sleep(2)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg mock clip failed: {stderr.decode()}")

        return out_path
