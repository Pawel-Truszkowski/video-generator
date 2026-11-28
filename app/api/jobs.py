from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import uuid

import aiosqlite
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError, field_validator
from sse_starlette.sse import EventSourceResponse

from app.auth.deps import get_owned_job, require_user
from app.config import settings
from app.db import get_db
from app.graph.nodes.validate import validate
from app.graph.pipeline import (
    get_event_queue,
    release_event_queue,
    run_generation,
    run_planning,
)
from app.services import cleanup, credits, job_state
from app.services.job_state import STALE_STATUSES

# Every route here requires a session by construction, so a future route added to
# this router cannot accidentally be left public. Ownership of a specific job is
# a separate check — see Depends(get_owned_job).
router = APIRouter(dependencies=[Depends(require_user)])

# Jobs with a live asyncio task, job_id -> user_id. Losing this on restart is
# correct rather than a bug: after a restart nothing is running. A dict, not a
# set, because the values also answer "how many of this user's jobs are running?"
# — see _assert_slot_free().
_running: dict[str, str] = {}


def is_job_running(job_id: str) -> bool:
    """Read-only view of `_running` for the retention sweep.

    The sweep must never delete files out from under a live task; it cannot
    import `_running` itself without a cycle, so main.py passes this in.
    """
    return job_id in _running

THUMB_EXTS = (".jpg", ".jpeg", ".png", ".webp")

# Editing the plan rewrites the scenes table, and clips are named by scene
# index — a reorder mid-generation would misattach an already rendered clip.
BLOCKED_EDIT_STATUSES = ("generating", "stitching", "done")

# Retrying one scene spends money, so this is an allowlist: a status added later
# is refused until someone decides it should not be. 'planned'/'uploaded' have no
# clips to retry (that is POST /generate), and 'done' would overwrite a finished
# film — both go through their own endpoints instead.
RETRYABLE_JOB_STATUSES = ("error", "interrupted")


def _assert_slot_free(user_id: str | None) -> None:
    """Refuse to start a task when this user already has too many running.

    Counted from `_running` rather than a `SELECT COUNT(*)` over the active
    statuses: the dict is read and written synchronously, so two concurrent
    requests cannot interleave between this check and the insert in _start().
    A DB query here would `await`, opening exactly that window.
    """
    count = sum(1 for u in _running.values() if u == user_id)
    if count >= settings.max_active_jobs_per_user:
        raise HTTPException(
            409,
            f"Limit {settings.max_active_jobs_per_user} aktywnych jobów na użytkownika "
            "przekroczony — poczekaj na zakończenie któregoś z nich",
        )


def _start(job_id: str, user_id: str | None, coro) -> None:
    """Run a pipeline coroutine in the background, once per job.

    Closes the rejected coroutine: an un-awaited one leaks and warns at GC time.
    """
    if job_id in _running:
        coro.close()
        raise HTTPException(409, "Ten job już się wykonuje")

    # The single gate every task passes through (plan / generate / resume /
    # retry), so a route added later is covered by the limit for free — the same
    # reason the duplicate-start check lives here rather than in each endpoint.
    try:
        _assert_slot_free(user_id)
    except HTTPException:
        coro.close()
        raise

    _running[job_id] = user_id

    async def _runner():
        try:
            await coro
        finally:
            _running.pop(job_id, None)

    asyncio.create_task(_runner())


def _assert_plan_editable(job: aiosqlite.Row, scenes: list[dict]) -> None:
    if job["status"] in BLOCKED_EDIT_STATUSES:
        raise HTTPException(409, f"Nie można edytować planu w statusie: {job['status']}")
    # Status alone is not enough: a job interrupted mid-generation sits in
    # 'interrupted', yet its finished clips are real and paid for.
    if any(s.get("status") == "done" for s in scenes):
        raise HTTPException(
            409, "Część scen jest już wygenerowana — edycja skasowałaby gotowe klipy"
        )


def _assert_valid_duration(duration_s: int) -> None:
    """Scene length is the only dimension of price, so it is an allowlist.

    Until 0.7.0 this was unchecked and merely produced an odd plan. Now it is
    what gets reserved: a negative duration would price the job below zero and
    the reservation would *credit* the account instead of debiting it.
    """
    if duration_s not in settings.allowed_durations:
        allowed = ", ".join(str(d) for d in settings.allowed_durations)
        raise HTTPException(400, f"Nieprawidłowa długość sceny: {duration_s}s (dozwolone: {allowed})")


def _assert_valid_image_indexes(scenes: list[dict], image_count: int) -> None:
    """Every scene must point at an uploaded image.

    Checked on the request, not in generate_clips: an out-of-range index would
    otherwise surface from a background task as a bare 'error' status.
    """
    for s in scenes:
        if s["image_index"] < 0 or s["image_index"] >= image_count:
            raise HTTPException(400, f"Nieprawidłowy indeks zdjęcia: {s['image_index']}")


def _assert_valid_end_frames(
    scenes: list[dict], image_count: int, model: str, first_idx: int = 0
) -> None:
    """A scene's end frame must be an uploaded image, on a model that takes one.

    Refused rather than dropped for a model without support (decision in
    roadmap 5.4): silently rendering without the end frame is exactly the
    "random red dress" this feature exists to fix, and the user would pay for it.
    """
    for i, s in enumerate(scenes, start=first_idx):
        end = s.get("end_image_index")
        if end is None:
            continue
        if not settings.supports_end_frame(model):
            raise HTTPException(
                400,
                f"Model {model} nie obsługuje klatki końcowej (scena {i + 1}). "
                "Usuń klatkę końcową albo wybierz inny model.",
            )
        if end < 0 or end >= image_count:
            raise HTTPException(400, f"Nieprawidłowy indeks klatki końcowej: {end}")


@router.get("/models")
async def list_models():
    """What the UI may offer per model. Derived from config, never copied into
    app.js — a second copy of the price table drifted in 0.6.0."""
    return {
        "models": {
            m: {
                "end_frame": settings.supports_end_frame(m),
                # What the user pays, not fal.ai's USD/s: credits are the only
                # price the UI shows.
                "credits_per_s": credits.credit_rate(m),
            }
            for m in settings.model_costs
        }
    }


def _assert_valid_model(model: str) -> None:
    """Refuse a model with no price. See job_state.cost_per_second()."""
    if model not in settings.model_costs:
        known = ", ".join(sorted(settings.model_costs))
        raise HTTPException(400, f"Nieznany model: {model} (dostępne: {known})")


def _unrendered_scenes(job_id: str, scenes: list[dict]) -> list[dict]:
    """Scenes the provider still has to be paid for.

    A resume must skip clips already on disk, or the user pays twice for the same
    seconds on every "Wznow". The answer comes from the same function
    generate_clips uses to skip scenes (job_state.is_rendered), so pricing and
    generation cannot disagree.
    """
    return [s for i, s in enumerate(scenes) if not job_state.is_rendered(job_id, i, s)]


async def _charge(job: aiosqlite.Row, scenes: list[dict], description: str) -> None:
    """Reserve credits for `scenes`, or refuse with a 402.

    Called from the handler, before _start() — not inside it, even though that is
    the one gate every task passes: _start is synchronous by design (see the
    comment on _assert_slot_free) and a DB write needs `await`. There is no race
    regardless, since try_charge checks funds and debits in one SQL statement.
    """
    amount = credits.credits_for(job["model"], scenes)
    if amount <= 0:
        return

    try:
        await credits.charge(job["user_id"], amount, job["id"], description)
    except credits.InsufficientCredits as e:
        # 402 Payment Required, not 409: this is missing funds rather than a
        # state conflict, and the frontend tells them apart to offer "Doladuj".
        raise HTTPException(
            402,
            f"Za mało kredytów: potrzeba {e.needed}, masz {e.available}. Doładuj konto.",
        )


def _assert_files_present(job: aiosqlite.Row) -> None:
    """Refuse anything that needs the job's source images back.

    Without this the retention sweep turns 'Wznow' on an old job into a delayed
    trap: _decide_stage() would answer 'generating', the task would start, and
    generate_clips would die on an empty image_paths — surfacing as a bare
    'error' status with no hint that the files are simply gone.
    """
    if job["workdirs_purged_at"]:
        raise HTTPException(
            409,
            "Pliki źródłowe tego joba zostały usunięte przy sprzątaniu "
            f"(po {settings.retention_days} dniach). Wgraj zdjęcia ponownie.",
        )


class SceneItem(BaseModel):
    image_index: int
    sub_prompt: str
    duration_s: int
    chain_from_prev: bool = False
    end_image_index: int | None = None

    @field_validator("duration_s")
    @classmethod
    def _known_duration(cls, v: int) -> int:
        # Same allowlist as _assert_valid_duration, enforced here because this
        # body arrives straight from the client and is priced as-is. A 422 from
        # pydantic is fine — errText() in app.js already surfaces its detail.
        if v not in settings.allowed_durations:
            allowed = ", ".join(str(d) for d in settings.allowed_durations)
            raise ValueError(f"Nieprawidłowa długość sceny: {v}s (dozwolone: {allowed})")
        return v


class SyncScenesRequest(BaseModel):
    # Upper bound on plan length: this endpoint replaces the whole scene list
    # with whatever the client sends, and every scene is a paid provider call.
    scenes: list[SceneItem] = Field(..., max_length=settings.max_scenes_per_job)


@router.post("/jobs/{job_id}/scenes/sync")
async def sync_scenes(
    job_id: str,
    body: SyncScenesRequest,
    job: aiosqlite.Row = Depends(get_owned_job),
):
    """Replace the entire scene list (add/remove/reorder scenes)."""
    state = await job_state.load_state(job_id)
    if state is None:
        raise HTTPException(404, "Job not found")

    _assert_plan_editable(job, state["scenes"])

    scenes = [s.model_dump() for s in body.scenes]

    _assert_valid_image_indexes(scenes, len(state["image_paths"]))
    _assert_valid_end_frames(scenes, len(state["image_paths"]), state["model"])

    await job_state.save_scenes(job_id, scenes)

    est_cost = job_state.recalc_cost(state["model"], scenes)
    await job_state.set_job_cost(job_id, est_cost)

    return {
        "est_cost_usd": est_cost,
        "credits_cost": credits.credits_for(state["model"], scenes),
        "scene_count": len(scenes),
    }


PLAN_MODES = ("auto", "manual")


def _assert_valid_manual_scenes(scenes: list[dict]) -> None:
    """What SceneItem cannot check per item: the plan as a whole."""
    if scenes[0]["chain_from_prev"]:
        raise HTTPException(400, "Pierwsza scena nie może być połączona z poprzednią")
    for i, scene in enumerate(scenes):
        if not scene["sub_prompt"].strip():
            raise HTTPException(400, f"Scena {i + 1} ma pusty opis")


@router.post("/jobs")
async def create_job(
    images: list[UploadFile] = File(...),
    prompt: str = Form(""),
    model: str = Form("wan"),
    aspect_ratio: str = Form("16:9"),
    target_duration_s: int = Form(120),
    plan_mode: str = Form("auto"),
    scenes: str | None = Form(None),
    user: aiosqlite.Row = Depends(require_user),
):
    """Store the uploads and create the job.

    plan_mode='auto'   — the job waits in 'uploaded' for POST /plan (LLM planner);
                         `prompt` is the film description and is required.
    plan_mode='manual' — `scenes` (JSON list of SceneItem) is the plan; the job
                         comes back already 'planned' and never goes through
                         run_planning, whose save_scenes would replace it.
                         `prompt` is an optional style appended to every scene.
    """
    # Everything that can refuse the request runs before touching the disk: an
    # unpriceable model or a broken plan would otherwise leave uploads behind.
    _assert_valid_model(model)
    if plan_mode not in PLAN_MODES:
        raise HTTPException(400, f"Nieznany tryb planu: {plan_mode}")
    prompt = prompt.strip()

    manual_scenes: list[dict] | None = None
    if plan_mode == "manual":
        if not scenes:
            raise HTTPException(400, "Brak listy scen dla planu ręcznego")
        try:
            body = SyncScenesRequest.model_validate({"scenes": json.loads(scenes)})
        except json.JSONDecodeError:
            raise HTTPException(400, "Lista scen nie jest poprawnym JSON-em")
        except ValidationError as e:
            # Same 422 shape FastAPI gives a bad JSON body, so errText() in
            # app.js reads it without a special case.
            raise RequestValidationError(e.errors())
        manual_scenes = [sc.model_dump() for sc in body.scenes]
        if not manual_scenes:
            raise HTTPException(400, "Plan musi mieć co najmniej jedną scenę")
        _assert_valid_image_indexes(manual_scenes, len(images))
        _assert_valid_end_frames(manual_scenes, len(images), model)
        _assert_valid_manual_scenes(manual_scenes)
    elif not prompt:
        raise HTTPException(400, "Opis filmu jest wymagany dla plannera AI")

    job_id = uuid.uuid4().hex[:12]
    upload_dir = job_state.uploads_dir(job_id)
    os.makedirs(upload_dir, exist_ok=True)

    image_paths = []
    for img in images:
        ext = os.path.splitext(img.filename or "img.jpg")[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(400, f"Unsupported image format: {ext}")
        file_path = os.path.join(upload_dir, f"{len(image_paths):03d}{ext}")
        content = await img.read()
        with open(file_path, "wb") as f:
            f.write(content)
        image_paths.append(file_path)

    if not image_paths:
        raise HTTPException(400, "No images provided")

    if manual_scenes is not None:
        # Here rather than in a background task: there is no planning step left
        # to host it. A refusal leaves the uploads without a row, which is
        # exactly what the orphan sweep in services/cleanup.py collects.
        result = await validate({"image_paths": image_paths})
        if result.get("status") == "error":
            raise HTTPException(400, result["error"])
        target_duration_s = sum(sc["duration_s"] for sc in manual_scenes)

    db = await get_db()
    await db.execute(
        "INSERT INTO jobs (id, status, prompt, model, aspect_ratio, target_duration_s, "
        "user_id, plan_mode, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
        (job_id, "uploaded", prompt, model, aspect_ratio, target_duration_s,
         user["id"], plan_mode),
    )
    await db.commit()

    if manual_scenes is None:
        return {"job_id": job_id, "status": "uploaded"}

    # Scenes before status: a crash in between leaves 'uploaded' + scenes, which
    # _decide_stage already reads as 'planned'. The reverse order would leave a
    # 'planned' job with no plan.
    await job_state.save_scenes(job_id, manual_scenes)
    await job_state.set_job_cost(job_id, job_state.recalc_cost(model, manual_scenes))
    await _set_status(job_id, "planned")

    return {
        "job_id": job_id,
        "status": "planned",
        "credits_cost": credits.credits_for(model, manual_scenes),
        "scenes": manual_scenes,
    }


@router.get("/jobs")
async def list_jobs(
    user: aiosqlite.Row = Depends(require_user),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Read-only list for the 'Moje filmy' screen."""
    db = await get_db()
    rows = await db.execute(
        "SELECT j.id, j.status, j.prompt, j.plan_mode, j.model, j.est_cost_usd, j.created_at, j.error, "
        "       j.workdirs_purged_at, "
        "       COUNT(s.id) AS scene_count, "
        "       COALESCE(SUM(s.duration_s), 0) AS total_duration_s "
        "  FROM jobs j "
        "  LEFT JOIN scenes s ON s.job_id = j.id "
        " WHERE j.user_id = ? "
        " GROUP BY j.id "
        " ORDER BY j.created_at DESC, j.id DESC "
        " LIMIT ? OFFSET ?",
        (user["id"], limit, offset),
    )

    jobs = []
    for row in await rows.fetchall():
        job = dict(row)
        job["thumb_url"] = f"/jobs/{row['id']}/thumbnail"
        # Lets the UI hide "Wznow" instead of offering a button that only 409s.
        job["files_purged"] = bool(row["workdirs_purged_at"])
        # stat per row (cheap at limit<=200) so the UI never renders a download
        # button for a job whose mp4 has been cleaned off disk.
        final_path = os.path.join(settings.data_dir, "final", f"{row['id']}.mp4")
        job["video_url"] = (
            f"/media/{row['id']}/final.mp4"
            if row["status"] == "done" and os.path.exists(final_path)
            else None
        )
        jobs.append(job)

    return {"jobs": jobs}


@router.post("/jobs/{job_id}/plan")
async def plan_job(job_id: str, job: aiosqlite.Row = Depends(get_owned_job)):
    if job["status"] not in ("uploaded", "error", "interrupted"):
        raise HTTPException(400, f"Job is already in status: {job['status']}")
    # run_planning ends in save_scenes (DELETE + INSERT): on a manual job that
    # would replace the user's plan with one the LLM made up.
    if job["plan_mode"] == "manual":
        raise HTTPException(409, "Ten film ma ręczny plan — edytuj sceny zamiast planować")

    _assert_files_present(job)

    state = await job_state.load_state(job_id)
    if state is None:
        raise HTTPException(404, "Job not found")
    if not state["image_paths"]:
        raise HTTPException(400, "Brak zdjęć dla tego joba")

    _start(job_id, job["user_id"], run_planning(job_id, state))

    return {"status": "planning"}


@router.post("/jobs/{job_id}/generate")
async def generate_job(job_id: str, job: aiosqlite.Row = Depends(get_owned_job)):
    if job["status"] != "planned":
        raise HTTPException(400, f"Job must be in 'planned' status, got: {job['status']}")

    _assert_files_present(job)

    state = await job_state.load_state(job_id)
    if state is None or not state["scenes"]:
        raise HTTPException(400, "Brak planu dla tego joba")

    # Charge before the start, so a refusal leaves the job exactly as it was.
    await _charge(job, _unrendered_scenes(job_id, state["scenes"]), "Generacja filmu")

    _start(job_id, job["user_id"], run_generation(job_id, state))

    return {"status": "generating"}


@router.post("/jobs/{job_id}/scenes/{idx}/update")
async def update_scene(
    job_id: str,
    idx: int,
    sub_prompt: str = Form(...),
    duration_s: int = Form(...),
    image_index: int = Form(...),
    # Omitted by the client to clear it: an empty form field is not a None.
    end_image_index: int | None = Form(None),
    job: aiosqlite.Row = Depends(get_owned_job),
):
    """Allow user to edit a scene's sub_prompt, duration, source or end image."""
    state = await job_state.load_state(job_id)
    if state is None or not state["scenes"]:
        raise HTTPException(400, "Brak planu dla tego joba")

    _assert_plan_editable(job, state["scenes"])
    _assert_valid_duration(duration_s)

    if idx < 0 or idx >= len(state["scenes"]):
        raise HTTPException(400, "Invalid scene index")

    # Rejected here rather than in generate_clips: an out-of-range index would
    # otherwise reach image_paths[...] inside a background task, surfacing to the
    # user as a bare "error" status instead of a 400 on the request that caused it.
    if image_index < 0 or image_index >= len(state["image_paths"]):
        raise HTTPException(400, f"Nieprawidłowy indeks zdjęcia: {image_index}")

    state["scenes"][idx]["sub_prompt"] = sub_prompt
    state["scenes"][idx]["duration_s"] = duration_s
    state["scenes"][idx]["image_index"] = image_index
    state["scenes"][idx]["end_image_index"] = end_image_index
    _assert_valid_end_frames(
        [state["scenes"][idx]], len(state["image_paths"]), state["model"], first_idx=idx
    )

    # Targeted UPDATE, not save_scenes: rewriting the whole list would reset
    # every scene's status/clip_path for a one-field edit.
    await job_state.update_scene_fields(
        job_id, idx, sub_prompt, duration_s, image_index, end_image_index
    )

    est_cost = job_state.recalc_cost(state["model"], state["scenes"])
    await job_state.set_job_cost(job_id, est_cost)

    # credits_cost rides on every plan-changing response so the editor shows the
    # number computed HERE. Until 0.6.0 app.js kept its own price table and showed
    # the wrong model's rate after a resume — harmless while it was an estimate,
    # not while it is the amount about to leave the account.
    return {
        "est_cost_usd": est_cost,
        "credits_cost": credits.credits_for(state["model"], state["scenes"]),
    }


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, job: aiosqlite.Row = Depends(get_owned_job)):
    db = await get_db()
    scenes_rows = await db.execute(
        "SELECT * FROM scenes WHERE job_id=? ORDER BY idx", (job_id,)
    )
    scenes = [dict(s) for s in await scenes_rows.fetchall()]

    return {
        "id": job["id"],
        # The plan editor rebuilds its image picker from this after a restart.
        "image_count": len(job_state.image_paths_for(job["id"])),
        "status": job["status"],
        "prompt": job["prompt"],
        "plan_mode": job["plan_mode"],
        "model": job["model"],
        "aspect_ratio": job["aspect_ratio"],
        "target_duration_s": job["target_duration_s"],
        "est_cost_usd": job["est_cost_usd"],
        "credits_cost": credits.credits_for(job["model"], scenes),
        # What finishing this job would cost now: scenes whose clip is on disk
        # are already paid for. This, not the full plan cost, is what "Wznow"
        # turns on.
        "credits_pending": credits.credits_for(
            job["model"], _unrendered_scenes(job_id, scenes)
        ),
        "created_at": job["created_at"],
        "error": job["error"],
        "files_purged": bool(job["workdirs_purged_at"]),
        "scenes": scenes,
    }


async def remove_job(job_id: str, status: str) -> int:
    """Delete a job's rows, then every file it owns, final film included.

    Shared by DELETE /jobs/{id} and DELETE /admin/jobs/{id}, so the busy check
    and the ordering below exist once. Callers resolve the job first; this does
    no ownership check of its own.

    Order matters: rows first, files second. Both orders have a failure mode if
    the process dies mid-way, but they are not equally bad — leftover files are
    invisible and get collected by cleanup's orphan sweep, whereas a leftover row
    is visible in "Moje filmy" and hands the user buttons that can only fail.
    """
    if job_id in _running or status in STALE_STATUSES:
        raise HTTPException(409, "Nie można usunąć joba w trakcie pracy")

    db = await get_db()
    await db.execute("DELETE FROM scenes WHERE job_id = ?", (job_id,))
    await db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    await db.commit()

    return cleanup.purge_all(job_id)


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str, job: aiosqlite.Row = Depends(get_owned_job)):
    """Remove one of the caller's own jobs.

    Ownership comes from get_owned_job, so someone else's id is a 404, not a 403.
    """
    removed = await remove_job(job_id, job["status"])
    return {"deleted": job_id, "removed_paths": removed}


@router.get("/jobs/{job_id}/thumbnail")
async def get_job_thumbnail(job: aiosqlite.Row = Depends(get_owned_job)):
    """First uploaded image, for the 'Moje filmy' list.

    Serves from data/uploads/ rather than data/frames/ because uploads exist for
    every job while frames only exist for chained ones. The directory is built
    from job["id"] (a DB value) and no filename ever comes from the client, so
    there is no traversal surface.
    """
    upload_dir = os.path.join(settings.data_dir, "uploads", job["id"])
    if not os.path.isdir(upload_dir):
        raise HTTPException(404, "Brak miniaturki")

    entries = sorted(f for f in os.listdir(upload_dir) if f.lower().endswith(THUMB_EXTS))
    if not entries:
        raise HTTPException(404, "Brak miniaturki")

    # Prefer the letterboxed JPEG written by graph/nodes/validate.py.
    processed = [f for f in entries if f.endswith("_processed.jpg")]
    path = os.path.join(upload_dir, processed[0] if processed else entries[0])

    return FileResponse(
        path,
        media_type=mimetypes.guess_type(path)[0] or "image/jpeg",
        # "private" stops a shared proxy serving one user's thumbnail to another.
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/jobs/{job_id}/images/{index}")
async def get_job_image(index: int, job: aiosqlite.Row = Depends(get_owned_job)):
    """One source image by scene `image_index`, for the rebuilt plan editor.

    Traversal-free like get_job_thumbnail: the directory comes from job["id"] and
    the file is picked positionally, so no client string reaches the filesystem.
    """
    paths = job_state.image_paths_for(job["id"])
    if index < 0 or index >= len(paths):
        raise HTTPException(404, "Brak zdjęcia")

    path = paths[index]
    return FileResponse(
        path,
        media_type=mimetypes.guess_type(path)[0] or "image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


def _assert_scene_retryable(job: aiosqlite.Row, scene: dict) -> None:
    """Refuse a retry that makes no sense, with a 409.

    `job["status"]` is the job's state ('uploaded' / 'planned' / 'generating' /
    'stitching' / 'interrupted' / 'error' / 'done'); `scene["status"]` is one of
    'pending' / 'done' / 'error'.
    """
    if job["status"] not in RETRYABLE_JOB_STATUSES:
        raise HTTPException(409, f"Nie można powtórzyć sceny w statusie joba: {job['status']}")
    if scene.get("status") != "error":
        raise HTTPException(409, f"Nie można powtórzyć sceny w statusie: {scene.get('status')}")


def _retry_targets(scenes: list[dict], idx: int) -> list[int]:
    """The scenes a retry of `idx` will render, in order.

    One list drives both what is charged and what generate_clips may run
    (`only=`), so the two cannot disagree: a scene rendered but not in the list
    would be free, a scene in the list but never rendered is refunded by
    settle_job anyway.

    `scenes[i]["chain_from_prev"]` is True when scene i continues scene i-1;
    `scenes[i]["status"]` is 'pending' / 'done' / 'error'.
    """
    targets = [idx]
    for j in range(idx + 1, len(scenes)):
        if not scenes[j].get("chain_from_prev"):
            break  # the next chain is not part of this retry
        # A 'done' clip further on is reused from disk (already_rendered), so
        # it is not rendered again and must not be billed again.
        if scenes[j].get("status") != "done":
            targets.append(j)
    return targets


@router.post("/jobs/{job_id}/scenes/{idx}/retry")
async def retry_scene(job_id: str, idx: int, job: aiosqlite.Row = Depends(get_owned_job)):
    """Regenerate one failed scene, then carry the job on to stitching.

    No dedicated generation path: clearing this row makes already_rendered()
    return False for this scene and True for every other, so the ordinary
    run_generation refills the gap. `only=` keeps it to this scene's chain: other
    scenes in 'error' are not rendered (nor charged) behind the user's back.
    Scenes after `idx` in the same chain never ran ('pending') and do run, so
    they are charged here too -- see _retry_targets.
    """
    state = await job_state.load_state(job_id)
    if state is None or not state["scenes"]:
        raise HTTPException(400, "Brak planu dla tego joba")
    if idx < 0 or idx >= len(state["scenes"]):
        raise HTTPException(400, "Invalid scene index")

    # Checked before the reset, not by letting _start() raise: refusing after
    # the wipe would leave the scene cleared with nothing running to refill it.
    # Same reason for the slot check — _start() repeats it, and that copy is the
    # authoritative one, but by then the clip file is already gone.
    if job_id in _running:
        raise HTTPException(409, "Ten job już się wykonuje")

    _assert_slot_free(job["user_id"])
    _assert_files_present(job)
    _assert_scene_retryable(job, state["scenes"][idx])

    # Same reason as the checks above: refusing after the wipe would leave the
    # scene cleared with nothing running to refill it.
    targets = _retry_targets(state["scenes"], idx)
    await _charge(job, [state["scenes"][i] for i in targets], f"Ponowienie sceny {idx + 1}")

    await job_state.reset_scene(job_id, idx)
    # The status reset alone would be enough for already_rendered(), but a
    # half-written file from a cancelled attempt must not outlive it.
    clip = job_state.clip_path_for(job_id, idx)
    for path in (clip, f"{clip}.part"):
        if os.path.exists(path):
            os.remove(path)

    state = await job_state.load_state(job_id)
    _start(job_id, job["user_id"], run_generation(job_id, state, only=set(targets)))

    return {"status": "generating", "idx": idx}


def _decide_stage(job: aiosqlite.Row, scenes: list[dict]) -> str:
    """Which pipeline stage a job should resume from.

    Returns one of:
      "planning"   — run validate + plan_scenes from scratch (no usable plan)
      "planned"    — a plan exists; the user reviews it and presses Generuj
      "generating" — resume generation (already-rendered scenes get skipped)
      "done"       — nothing to do, the final mp4 exists

    Only the first and third start a background task; the others just tell the
    frontend which screen to show.
    """
    if job["status"] == "done":
        return "done"

    if not scenes:
        return "planning"

    if job["status"] in ("uploaded", "planned"):
        return "planned"

    return "generating"


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: str, job: aiosqlite.Row = Depends(get_owned_job)):
    """Restart an interrupted job from its last completed step."""
    if job_id in _running:
        raise HTTPException(409, "Ten job już się wykonuje")

    _assert_files_present(job)

    state = await job_state.load_state(job_id)
    if state is None:
        raise HTTPException(404, "Job not found")

    stage = _decide_stage(job, state["scenes"])

    if stage == "planning" and job["plan_mode"] == "manual":
        # Only reachable if the process died between the INSERT and save_scenes
        # in create_job. Nothing to resume from, and the LLM must not fill in.
        raise HTTPException(409, "Plan tego filmu nie został zapisany — utwórz film ponownie")
    if stage == "planning":
        await _set_status(job_id, "uploaded")
        _start(job_id, job["user_id"], run_planning(job_id, state))
    elif stage == "generating":
        # Only scenes with no clip yet: reserving the full est_cost_usd would
        # bill a second time for everything rendered before the interruption.
        await _charge(job, _unrendered_scenes(job_id, state["scenes"]), "Wznowienie generacji")
        _start(job_id, job["user_id"], run_generation(job_id, state))
    # "planned"/"done" need no task — the frontend just opens the right screen.

    return {"stage": stage}


async def _set_status(job_id: str, status: str) -> None:
    db = await get_db()
    await db.execute("UPDATE jobs SET status=?, error=NULL WHERE id=?", (status, job_id))
    await db.commit()


@router.get("/jobs/{job_id}/events")
async def job_events(job_id: str, job: aiosqlite.Row = Depends(get_owned_job)):
    queue = get_event_queue(job_id)

    async def event_generator():
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30)
                    yield {"event": event["type"], "data": json.dumps(event)}
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": "{}"}
        finally:
            # A disconnecting client cancels this generator, so `finally` is the
            # only place guaranteed to run — code after the loop never would.
            release_event_queue(job_id, queue)

    return EventSourceResponse(event_generator())


@router.get("/media/{job_id}/final.mp4")
async def get_final_video(job: aiosqlite.Row = Depends(get_owned_job)):
    # Path built from job["id"], never the raw path param.
    path = os.path.join(settings.data_dir, "final", f"{job['id']}.mp4")
    if not os.path.exists(path):
        raise HTTPException(404, "Video not found")
    return FileResponse(path, media_type="video/mp4", filename=f"{job['id']}.mp4")
