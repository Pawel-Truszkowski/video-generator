from __future__ import annotations

import asyncio
import os
from typing import Awaitable, Callable

from app.config import settings
from app.providers.base import ProviderError
from app.providers.mock_provider import MockProvider
from app.providers.fal_provider import FalProvider
from app.services.ffmpeg import extract_last_frame
from app.services.job_state import (
    clip_path_for,
    clips_dir,
    frames_dir,
    is_rendered,
    scene_prompt,
)

SceneDone = Callable[[int, str], Awaitable[None]]
SceneError = Callable[[int, str], Awaitable[None]]


def _timeout_for(scene: dict) -> float:
    return settings.clip_timeout_s


def _get_provider():
    if settings.mock_provider:
        return MockProvider()
    return FalProvider()


async def generate_clips(
    state: dict,
    on_scene_done: SceneDone | None = None,
    on_scene_error: SceneError | None = None,
    only: set[int] | None = None,
) -> dict:
    """Generate video clips for all scenes, with last-frame chaining.

    `only` (a retry) limits the run to the chains containing those scenes. Without
    it, every scene not on disk is attempted -- including other scenes in 'error',
    which a retry of one scene must not pay for again.

    Resumable: a scene whose clip is already on disk is skipped, so restarting a
    half-finished job does not pay fal.ai twice for the same seconds of video.

    The callbacks are parameters rather than entries in `state` so that `state`
    stays a serializable snapshot.
    """
    scenes = state["scenes"]
    image_paths = state["image_paths"]
    model = state["model"]
    aspect_ratio = state["aspect_ratio"]
    job_id = state["job_id"]
    # Only a manual plan's jobs.prompt is a style; an LLM plan's is the film
    # description the planner already turned into sub_prompts.
    style = state["prompt"] if state.get("plan_mode") == "manual" else ""

    provider = _get_provider()
    semaphore = asyncio.Semaphore(settings.semaphore_limit)

    clip_paths: list[str | None] = [None] * len(scenes)
    frames = frames_dir(job_id)
    os.makedirs(frames, exist_ok=True)
    os.makedirs(clips_dir(job_id), exist_ok=True)

    # Group scenes into chains: sequences where chain_from_prev=True
    chains: list[list[int]] = []
    for i, scene in enumerate(scenes):
        if not scene.get("chain_from_prev", False) or i == 0:
            chains.append([i])
        else:
            chains[-1].append(i)

    def already_rendered(idx: int) -> bool:
        """True when scene `idx` needs no provider call.

        Called before the semaphore is taken, so skipped scenes do not consume
        a concurrency slot. The rule itself lives in job_state.is_rendered():
        the API layer asks the same question to price a resume or a retry.
        """
        return is_rendered(job_id, idx, scenes[idx])

    async def generate_single(idx: int, input_image: str, end_image: str | None) -> str:
        scene = scenes[idx]
        out_path = clip_path_for(job_id, idx)

        if already_rendered(idx):
            print(f"[job {job_id}] scene {idx}: reusing existing clip")
            clip_paths[idx] = out_path
            return out_path

        async with semaphore:
            timeout = _timeout_for(scene)
            for attempt in range(settings.clip_max_retries + 1):
                try:
                    # Cancelling this cancels the await, not a thread already
                    # running inside it: FalProvider downloads via
                    # run_in_executor, so a timed-out download keeps going and
                    # leaves an orphan {out_path}.part behind (Faza 1.3 sweeps it).
                    clip_path = await asyncio.wait_for(
                        provider.generate_clip(
                            image_path=input_image,
                            prompt=scene_prompt(scene["sub_prompt"], style),
                            duration_s=scene["duration_s"],
                            aspect_ratio=aspect_ratio,
                            model=model,
                            out_path=out_path,
                            end_image_path=end_image,
                        ),
                        timeout=timeout,
                    )
                    clip_paths[idx] = clip_path
                    # Keep the dict in step with the DB for any caller reusing it.
                    scene["clip_path"] = clip_path
                    scene["status"] = "done"
                    if on_scene_done:
                        await on_scene_done(idx, clip_path)
                    return clip_path
                except Exception as e:
                    # TimeoutError stringifies to '', so naming it is the only
                    # way the message says anything at all.
                    if isinstance(e, asyncio.TimeoutError):
                        reason = f"przekroczono limit {timeout:g}s"
                    elif isinstance(e, ProviderError):
                        # Already user-facing; the class name would only be noise.
                        reason = str(e)
                    else:
                        reason = f"{type(e).__name__}: {e}"
                    # A rejected input fails identically every time, so the
                    # remaining attempts would only add minutes of waiting.
                    give_up = isinstance(e, ProviderError) and not e.retryable
                    if give_up or attempt == settings.clip_max_retries:
                        tries = "próbie" if attempt == 0 else "próbach"
                        msg = (
                            f"Scena {idx + 1} nie powiodła się po "
                            f"{attempt + 1} {tries}: {reason}"
                        )
                        scene["status"] = "error"
                        if on_scene_error:
                            await on_scene_error(idx, msg)
                        raise RuntimeError(msg)

    async def process_chain(chain_indices: list[int]):
        """Process a chain of scenes sequentially (for last-frame chaining)."""
        for i, idx in enumerate(chain_indices):
            scene = scenes[idx]
            if i == 0:
                input_image = image_paths[scene["image_index"]]
            else:
                # Extract last frame from previous clip — works for a skipped
                # scene too, its clip file is on disk either way.
                prev_clip = clip_paths[chain_indices[i - 1]]
                frame_path = os.path.join(frames, f"frame_{chain_indices[i-1]}.png")
                await extract_last_frame(prev_clip, frame_path)
                input_image = frame_path

            # The end frame is always an upload, never derived from a clip, so
            # unlike input_image it is the same on every retry and resume.
            end_index = scene.get("end_image_index")
            end_image = image_paths[end_index] if end_index is not None else None

            await generate_single(idx, input_image, end_image)

    if only is not None:
        # Whole chains, not single scenes: a scene in the middle needs the clips
        # before it (reused from disk) to extract its input frame.
        chains = [c for c in chains if only.intersection(c)]

    # Process chains in parallel, scenes within a chain sequentially.
    tasks = [process_chain(chain) for chain in chains]
    # return_exceptions: one failing chain must not cut short the others. Every
    # clip that does render is one the user will not pay for again on retry.
    await asyncio.gather(*tasks, return_exceptions=True)

    # Scenes that raised. Note this is not the same as "not done": a scene after
    # a failure in the same chain never ran at all and is still 'pending'.
    failed = [i for i, s in enumerate(scenes) if s.get("status") == "error"]

    if failed:
        print(f"[job {job_id}] {len(failed)}/{len(scenes)} scen nieudanych: {failed}")

    return {
        # Gaps are squeezed out, so this list only lines up with chain_flags when
        # every scene rendered — run_generation checks that before stitching.
        "clip_paths": [p for p in clip_paths if p is not None],
        "status": "error" if failed else "stitching",
        "failed_scenes": failed,
    }
