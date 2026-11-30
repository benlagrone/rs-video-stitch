"""Simple background worker that consumes render jobs."""
from __future__ import annotations

import datetime as dt
import time
import traceback
import uuid
from threading import Event, Thread
from sqlalchemy import select
from app.db import SessionLocal, init_db
from app.models import Artifact, Job
from app.renderer import render_project
from app.tiktok_highlight import render_highlight
from app.bible_workflow import (
    animate_bible_scene,
    generate_bible_title_card,
    prepare_bible_project,
    repair_and_animate_bible_scene,
    regenerate_bible_scene_stills,
)
from app.footage_copy import FootageCopyError, prepare_footage_copy, render_options_for_footage
from app.gpu_admission import GpuAdmissionError
from app.grok_video_workflow import run_grok_video_job
from app.suite_workflow import run_suite_blockout, run_suite_scene_video
from app.storage import ROOT as STORAGE_ROOT, job_log_path, p_input, p_work, read_project_state

POLL_INTERVAL = 1.0
JOB_LEASE_SECONDS = 120
JOB_HEARTBEAT_SECONDS = 15
LEGACY_RECOVERY_MAX_AGE_SECONDS = 6 * 60 * 60


def _timestamp() -> str:
    return dt.datetime.utcnow().isoformat(timespec="seconds")


def _open_log(job_id: str):
    path = job_log_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    log_file = path.open("a", encoding="utf-8")

    def write(message: str) -> None:
        log_file.write(f"[{_timestamp()}] {message}\n")
        log_file.flush()

    return log_file, write


def _update_job(session, job: Job, **fields) -> None:
    for key, value in fields.items():
        setattr(job, key, value)
    session.add(job)
    session.commit()


def _sleep(stop_event: Event | None, seconds: float) -> bool:
    if stop_event is None:
        time.sleep(seconds)
        return False
    return stop_event.wait(seconds)


def _lease_expiry(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.utcnow()) + dt.timedelta(seconds=JOB_LEASE_SECONDS)


def recover_orphaned_jobs(session, worker_id: str, now: dt.datetime | None = None) -> list[str]:
    """Return only jobs whose prior worker has stopped heartbeating to the queue."""
    now = now or dt.datetime.utcnow()
    recovered = session.execute(
        select(Job).where(
            Job.status == "RUNNING",
            Job.lease_expires_at.is_not(None),
            Job.lease_expires_at < now,
        )
    ).scalars().all()
    for job in recovered:
        _update_job(
            session,
            job,
            status="QUEUED",
            stage="RECOVERING",
            progress=0.0,
            error=None,
            worker_id=None,
            lease_expires_at=None,
        )
        log_file, log = _open_log(job.id)
        log(f"Recovered orphaned job after worker lease expired; requeued by {worker_id}")
        log_file.close()
    return [job.id for job in recovered]


def recover_unleased_jobs_on_startup(
    session,
    worker_id: str,
    now: dt.datetime | None = None,
) -> list[str]:
    """Recover only recent jobs left by pre-lease workers during an upgrade."""
    now = now or dt.datetime.utcnow()
    cutoff = now - dt.timedelta(seconds=LEGACY_RECOVERY_MAX_AGE_SECONDS)
    recovered = session.execute(
        select(Job).where(
            Job.status == "RUNNING",
            Job.lease_expires_at.is_(None),
            Job.updated_at >= cutoff,
        )
    ).scalars().all()
    for job in recovered:
        _update_job(
            session,
            job,
            status="QUEUED",
            stage="RECOVERING",
            progress=0.0,
            error=None,
            worker_id=None,
        )
        log_file, log = _open_log(job.id)
        log(f"Recovered unleased job during worker startup; requeued by {worker_id}")
        log_file.close()
    return [job.id for job in recovered]


def _heartbeat(job_id: str, worker_id: str, stop_event: Event) -> None:
    while not stop_event.wait(JOB_HEARTBEAT_SECONDS):
        with SessionLocal() as session:
            job = session.get(Job, job_id)
            if job is None or job.status != "RUNNING" or job.worker_id != worker_id:
                return
            _update_job(session, job, lease_expires_at=_lease_expiry())


def loop(stop_event: Event | None = None) -> None:
    init_db()
    worker_id = f"worker-{uuid.uuid4().hex}"
    with SessionLocal() as session:
        recover_unleased_jobs_on_startup(session, worker_id)
    while True:
        if stop_event and stop_event.is_set():
            break
        with SessionLocal() as session:
            recover_orphaned_jobs(session, worker_id)
            job = (
                session.execute(
                    select(Job).where(Job.status == "QUEUED").order_by(Job.created_at)
                )
                .scalars()
                .first()
            )
            if job is None:
                if _sleep(stop_event, POLL_INTERVAL):
                    break
                continue

            job_id = job.id
            _update_job(
                session,
                job,
                status="RUNNING",
                stage="VALIDATE",
                progress=0.02,
                worker_id=worker_id,
                lease_expires_at=_lease_expiry(),
            )
            payload = job.payload or {}
            options = payload.get("renderOptions", {})
            output_name = payload.get("outputName", "video.mp4")

            log_file, log = _open_log(job_id)
            log(f"Starting job for project {job.project_id}")
            heartbeat_stop = Event()
            heartbeat = Thread(target=_heartbeat, args=(job_id, worker_id, heartbeat_stop), daemon=True)
            heartbeat.start()

            def progress(stage: str, value: float) -> None:
                _update_job(session, job, stage=stage, progress=min(1.0, value))

            try:
                is_bible_video = payload.get("workflow") == "bible-video"
                is_scene_animation = payload.get("workflow") == "scene-animation"
                is_scene_animation_repair = payload.get("workflow") == "scene-animation-repair"
                is_scene_stills = payload.get("workflow") == "bible-scene-stills"
                is_bible_title_card = payload.get("workflow") == "bible-title-card"
                is_grok_video = payload.get("workflow") == "grok-video"
                is_phronesis_video = payload.get("workflow") == "phronesis-video"
                is_suite_blockout = payload.get("workflow") == "suite-3d-render"
                is_suite_scene_video = payload.get("workflow") == "suite-scene-video"
                is_footage_copy = payload.get("workflow") == "footage-copy"
                if payload.get("workflow") == "tiktok-highlight":
                    final_path = render_highlight(
                        job.project_id, dict(payload.get("plan") or {}), progress=progress, log=log,
                    )
                elif is_scene_animation_repair:
                    final_path = repair_and_animate_bible_scene(
                        job.project_id,
                        int(payload.get("sceneIndex") or 0),
                        str(payload.get("prompt") or ""),
                        str(payload.get("cameraBehavior") or "locked"),
                        dict(payload.get("motionPlan") or {}),
                        progress=progress,
                        log=log,
                    )
                elif is_scene_animation:
                    final_path = animate_bible_scene(
                        job.project_id,
                        int(payload.get("sceneIndex") or 0),
                        str(payload.get("prompt") or ""),
                        str(payload.get("cameraBehavior") or "locked"),
                        dict(payload.get("motionPlan") or {}),
                        progress=progress,
                        log=log,
                    )
                elif is_scene_stills:
                    final_path = regenerate_bible_scene_stills(
                        job.project_id,
                        [int(index) for index in (payload.get("sceneIndexes") or [])] or None,
                        progress=progress,
                        log=log,
                    )
                elif is_grok_video or is_phronesis_video:
                    final_path = run_grok_video_job(
                        job.project_id,
                        payload,
                        progress=progress,
                        log=log,
                    )
                elif is_suite_blockout:
                    final_path = run_suite_blockout(
                        job.project_id,
                        int(payload.get("sceneIndex") or 0),
                        progress=progress,
                        log=log,
                    )
                elif is_suite_scene_video:
                    final_path = run_suite_scene_video(
                        job.project_id,
                        int(payload.get("sceneIndex") or 0),
                        str(payload.get("destination") or "phronesis"),
                        progress=progress,
                        log=log,
                    )
                elif is_footage_copy:
                    prepare_footage_copy(job.project_id, progress=progress, log=log)
                    final_path = p_work(job.project_id) / "footage-copy.json"
                elif is_bible_title_card:
                    regenerate_image = bool(payload.get("regenerateImage", True))
                    render_video = bool(payload.get("renderVideo", False))
                    title_card_path = p_input(job.project_id) / "leader" / "bible-title-card.png"
                    if regenerate_image:
                        title_card_path = generate_bible_title_card(
                            job.project_id,
                            str(payload.get("visualStyle") or "") or None,
                            progress=lambda stage, value: progress(stage, value * (0.3 if render_video else 0.95)),
                            log=log,
                        )
                    if render_video:
                        if not title_card_path.exists():
                            raise FileNotFoundError("Generate and approve a Bible title card before rebuilding the video")
                        final_path = render_project(
                            job.project_id,
                            STORAGE_ROOT,
                            options,
                            output_name,
                            log=log,
                            progress=lambda stage, value: progress(stage, (0.3 if regenerate_image else 0.02) + value * (0.69 if regenerate_image else 0.97)),
                        )
                    else:
                        final_path = title_card_path
                else:
                    if is_bible_video:
                        prepare_bible_project(
                            job.project_id,
                            payload,
                            progress=progress,
                            log=log,
                        )
                    state = read_project_state(job.project_id) or {}
                    footage_copy = state.get("footageCopy") if isinstance(state.get("footageCopy"), dict) else {}
                    if footage_copy.get("status") == "ready":
                        try:
                            prepared = prepare_footage_copy(
                                job.project_id,
                                progress=lambda stage, value: progress(stage, value * 0.25),
                                log=log,
                            )
                        except (FootageCopyError, GpuAdmissionError) as exc:
                            # Source footage remains renderable when the optional AI copy pass is unavailable.
                            _log(log, f"Skipped optional footage copy: {exc}")
                            prepared = {"active": False, "generated": False}
                    else:
                        _log(log, "No saved footage copy; rendering the saved footage timeline")
                        prepared = {"active": False, "generated": False}
                    if prepared.get("active"):
                        options = render_options_for_footage(options, read_project_state(job.project_id) or {})

                    def render_progress(stage: str, value: float) -> None:
                        if is_bible_video:
                            progress(stage, 0.5 + value * 0.49)
                        elif prepared.get("generated"):
                            progress(stage, 0.25 + value * 0.74)
                        else:
                            progress(stage, value)

                    final_path = render_project(
                        job.project_id,
                        STORAGE_ROOT,
                        options,
                        output_name,
                        log=log,
                        progress=render_progress,
                    )
                size = final_path.stat().st_size if final_path.exists() else 0
                if final_path.exists():
                    try:
                        rel_path = final_path.relative_to(STORAGE_ROOT)
                    except ValueError:
                        rel_path = final_path
                else:
                    rel_path = final_path
                artifact = Artifact(
                    project_id=job.project_id,
                    job_id=job.id,
                    path=str(rel_path),
                    kind=(
                        "motion" if is_scene_animation or is_scene_animation_repair
                        else "grok-video" if is_grok_video
                        else "phronesis-video" if is_phronesis_video
                        else "blockout" if is_suite_blockout
                        else "scene-video" if is_suite_scene_video
                        else "still-image" if is_scene_stills
                        else "title-card" if is_bible_title_card and not payload.get("renderVideo", False)
                        else "footage-copy" if is_footage_copy
                        else "video"
                    ),
                    size=size,
                )
                session.add(artifact)
                _update_job(session, job, status="SUCCEEDED", stage="FINALIZE", progress=1.0)
                log(f"Job completed: {final_path}")
            except Exception as exc:  # noqa: BLE001
                log("Job failed")
                log(traceback.format_exc())
                _update_job(
                    session,
                    job,
                    status="FAILED",
                    stage="ERROR",
                    progress=1.0,
                    error=str(exc)[:2000],
                )
            finally:
                heartbeat_stop.set()
                heartbeat.join(timeout=JOB_HEARTBEAT_SECONDS + 1)
                log_file.close()
        if _sleep(stop_event, 0.3):
            break


if __name__ == "__main__":
    loop()
