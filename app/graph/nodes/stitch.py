from __future__ import annotations

import os

from app.services.ffmpeg import stitch_clips
from app.services.job_state import clip_path_for, final_path, stitch_dir


async def stitch(state: dict) -> dict:
    """Stitch all clips into the final video.

    The clip list is rebuilt from the plan, one path per scene, never taken from
    what generate_clips touched in this run: a retry (`only=`) does not visit
    chains it skips, and stitching only the visited clips silently dropped every
    other scene from the film (0.9.1). run_generation stitches only when every
    scene is 'done', so each of these files exists.
    """
    chain_flags = state["chain_flags"]
    clip_paths = [clip_path_for(state["job_id"], i) for i in range(len(state["scenes"]))]
    job_id = state["job_id"]

    output_path = final_path(job_id)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    await stitch_clips(clip_paths, chain_flags, output_path, stitch_dir(job_id))

    return {"final_path": output_path, "status": "done"}
