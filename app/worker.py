"""Background worker: polls per-session rebuild_jobs, debounces, runs the
session's engine-specific build (OTP or MOTIS).

Per session, at most one rebuild runs at a time. The MAX_CONCURRENT_REBUILDS
config knob caps total simultaneous rebuilds across all sessions.

The worker also watches for the reload-trigger file written by
`POST /api/sessions/<sid>/promote` — when present, runs `docker compose up`
and `nginx -s reload` so per-session planner containers (otp-<sid> /
motis-<sid>) come online without the operator having to shell in.

#392 — the worker also executes network coverage runs: the coverage executor
(`app/network_coverage/executor.py`) is a thread with its own event loop,
started by `main()`, so a long build never delays a run and a run never
delays a build. At SIGTERM (a deploy recreates the worker) it releases its
runs, which the next worker resumes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import func, update

from . import (
    country_gate,
    disk_guard,
    engine_demand,
    engine_versions,
    feed_fetch,
    graph_snapshots,
    gtfs_change_times,
    gtfs_motis_clean,
    ingestion,
    memory_caps,
    motis_build,
    motis_config,
    motis_refused,
    motis_reuse,
    motis_timezones,
    netex_calendar,
    refresh_progress,
    sncf_change_times,
    station_builds,
    station_extract_upload,
    timetable_backup,
    zip_offsets,
)
from .db import SessionLocal
from .logging_config import install_redacting_formatter, quiet_http_client_loggers
from .models import RebuildJob
from .models import Session as SessionRow
from .models.sessions import SessionState
from .settings import settings

log = logging.getLogger("worker")
_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)
# Not httpx's INFO request lines: their URL can carry a feed credential (#339).
quiet_http_client_loggers()
# And no URL query value or token path in any other line, traceback included.
install_redacting_formatter(_LOG_FORMAT)


# Same path written by app/api/admin/sessions.py::promote_session.
_RELOAD_TRIGGER = Path("/data/generated/.reload-trigger")

# Absolute path so Bandit (S607) doesn't flag our subprocess.run calls.
# We copy the docker CLI binary here in docker/web/Dockerfile stage 2 — this
# is the *only* docker we'll ever invoke from inside the worker container.
# Hard-coding it (rather than `shutil.which`) also makes the security review
# trivial: every subprocess invocation passes through this constant.
_DOCKER = "/usr/local/bin/docker"

# Every build container is named `<prefix><job id>`, so the worker can find it:
# to kill it when an operator cancels the job, and to kill one a previous worker
# left running (a worker restart abandons its `docker run`, not the container).
_BUILD_CONTAINER_PREFIX = "viator-build-"
_CANCEL_POLL_SECONDS = 10.0


def _name_args(container_name: str | None) -> list[str]:
    return ["--name", container_name] if container_name else []


def _host_total_gb() -> int | None:
    """Best-effort host RAM in whole GB, read from /proc/meminfo.

    `MemTotal` reflects the *host's* physical memory even from inside a
    container (it's not cgroup-scoped), so it's a sound basis for warning
    when a requested build heap simply won't fit the box. Returns None if
    the file is unreadable (non-Linux dev box, locked-down sandbox).
    """
    try:
        with Path("/proc/meminfo").open(encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None
    return None


# Said once in the log of a pending job held back by a running refresh of its
# session (`_note_jobs_waiting_for_refresh`).
WAITING_FOR_REFRESH = "[viator] waiting for the session's refresh to end"

# ───────────────────── Max-memory rebuild (v0.1.38) ─────────────────────────
# Observability containers stopped during a max-memory rebuild and restarted
# afterward. Service names come from docker/docker-compose.yml. The core stack
# (postgres / web / worker / nginx) is never touched — the build itself needs
# the worker + DB, and the operator needs the UI. Serving OTP session
# containers (otp-<sid>) are added dynamically from the DB.
_OBSERVABILITY_SERVICES: tuple[str, ...] = (
    "grafana",
    "loki",
    "promtail",
    "prometheus",
    "cadvisor",
    "node-exporter",
    "tempo",
)

# The autoheal watchdog is stopped first and restarted with the rest. A session
# container that is unhealthy when the stop begins (MOTIS mid-crash-loop, OTP
# out of memory) is still in autoheal's "unhealthy" list when compose stops it,
# and autoheal's restart call then starts it again. That is the likeliest
# reason the 2026-10-01 max-memory build ran with every session still up.
_WATCHDOG_SERVICES: tuple[str, ...] = ("autoheal",)

# Records the services stopped for an in-flight max-memory rebuild so a worker
# that dies mid-build can restart them on next boot (the normal restart runs in
# run_build's `finally`; this is the crash-safety net).
_MAXMEM_MARKER = Path("/data/generated/.max-mem-stopped")


def _max_memory_stop_targets(serving_services: list[str]) -> list[str]:
    """Compose service names to stop for a max-memory rebuild: the autoheal
    watchdog (first, so it cannot restart what follows), every serving
    session's per-engine service, and the observability stack. Caller passes
    in the already-resolved service names (via `_serving_session_services`),
    so MOTIS sessions resolve as `motis-<sid>` and OTP as `otp-<sid>` —
    pre-Phase-1 this helper hard-coded the `otp-` prefix.
    Pure — unit-tested."""
    return [*_WATCHDOG_SERVICES, *serving_services, *_OBSERVABILITY_SERVICES]


def _compose(*args: str) -> subprocess.CompletedProcess[str]:
    """Run `docker compose -p viator <args>` from the compose dir."""
    return subprocess.run(  # noqa: S603
        [_DOCKER, "compose", "-p", "viator", *args],
        cwd="/srv/docker",
        capture_output=True,
        text=True,
        check=False,
    )


def _log_safe(values: list[str]) -> str:
    """Join service names with CR/LF stripped before logging.

    These names trace back to the DB (session ids) and the recovery marker
    file, so Sonar treats them as user-controlled; stripping line breaks
    defeats log-forging via a crafted value (python S5145)."""
    cleaned = [v.replace("\r\n", "").replace("\n", "").replace("\r", "") for v in values]
    return " ".join(cleaned)


def _stop_services(services: list[str]) -> None:
    if not services:
        return
    log.info("max-memory rebuild: stopping %d containers: %s", len(services), _log_safe(services))
    r = _compose("stop", *services)
    if r.returncode != 0:
        log.warning("max-memory stop exit=%s: %s", r.returncode, r.stderr.strip())
    # `compose stop` exiting 0 does not prove the containers stayed down (see
    # _WATCHDOG_SERVICES). Check, retry once, and say so loudly if it failed:
    # a max-memory build running next to the serving engines is the silent
    # failure this guards against.
    still_up = _running_services(services) or []
    if not still_up:
        return
    log.warning(
        "max-memory rebuild: %d containers still running after stop, retrying: %s",
        len(still_up),
        _log_safe(still_up),
    )
    _compose("stop", *still_up)
    still_up = _running_services(still_up) or []
    if still_up:
        log.error(
            "max-memory rebuild: %d containers could not be stopped; the build "
            "runs without their memory: %s",
            len(still_up),
            _log_safe(still_up),
        )


def _running_services(services: list[str]) -> list[str] | None:
    """Which of `services` have a running container, in the given order.
    None when compose cannot be asked: the check is best-effort."""
    r = _compose("ps", "--status", "running", "--services", *services)
    if r.returncode != 0:
        log.warning("max-memory: could not list running services (exit=%s)", r.returncode)
        return None
    running = set(r.stdout.split())
    return [s for s in services if s in running]


def _not_running(services: list[str]) -> list[str]:
    """`services` without a running container. Empty when compose cannot be
    asked, so a failed check never triggers a restart on a guess."""
    running = _running_services(services)
    if running is None:
        return []
    return [s for s in services if s not in running]


# Per-session serve services (`otp-<sid>`, `motis-<sid>`, see _service_name_for)
# mount only named volumes, so recreating them with `up -d` from the worker is
# safe: handle_reload_trigger does it routinely.
_SESSION_SERVICE_PREFIXES: tuple[str, ...] = ("otp-", "motis-")


def _start_services(services: list[str]) -> None:
    """Restart what a max-memory rebuild stopped.

    `start`, check, retry `start` once, and only then recreate with `up -d` —
    and only session services. Never `up -d` the observability stack from
    here: compose runs in the worker at /srv/docker, so a relative bind mount
    such as `./loki/loki-config.yaml` resolves to /srv/docker/loki/... on the
    HOST, which does not exist; the daemon creates an empty directory there
    and mounts it over the config file. On 2026-10-02 that left loki, tempo,
    prometheus, grafana and promtail crash-looping on "is a directory".
    Anything still down is logged with the command to run on the host."""
    # An engine started on demand is the demand loop's to start, once the
    # marker of this rebuild is gone: only the one in use comes back.
    services = _without_on_demand(services)
    if not services:
        return
    log.info("max-memory rebuild: restarting %d containers: %s", len(services), _log_safe(services))
    r = _compose("start", *services)
    if r.returncode != 0:
        log.warning("max-memory restart exit=%s: %s", r.returncode, r.stderr.strip())
    down = _not_running(services)
    if down:
        log.warning(
            "max-memory rebuild: %d containers not running after start, retrying: %s",
            len(down),
            _log_safe(down),
        )
        _compose("start", *down)
        down = _not_running(down)
    sessions = [s for s in down if s.startswith(_SESSION_SERVICE_PREFIXES)]
    if sessions:
        _compose("up", "-d", "--no-deps", *sessions)
        down = _not_running(down)
    if down:
        log.error(
            "max-memory rebuild: %d containers did not restart; from the compose "
            "directory on the host run: docker compose -p viator up -d %s",
            len(down),
            _log_safe(down),
        )


def _recover_max_memory_stopped() -> None:
    """Restart anything an interrupted max-memory rebuild left stopped.

    The happy path restarts in run_build's `finally`; this covers the worker
    being killed mid-build (after stopping containers, before the finally ran).
    Best-effort: a failure here must never keep the worker from booting."""
    try:
        if not _MAXMEM_MARKER.exists():
            return
        services = [s for s in _MAXMEM_MARKER.read_text(encoding="utf-8").split() if s]
        if services:
            log.warning(
                "recovering %d containers left stopped by an interrupted max-memory rebuild",
                len(services),
            )
            _start_services(services)
        _MAXMEM_MARKER.unlink(missing_ok=True)
    except Exception:
        log.exception("max-memory recovery failed at startup (non-fatal)")


def _mark_orphaned_rebuild_jobs() -> int:
    """v0.1.32 — terminate rebuild_jobs left mid-flight by a worker restart.

    Same shape as the v0.1.29.3 fix for network_coverage_runs. The worker
    runs `docker compose run otp-build` synchronously per job and updates
    rebuild_jobs.status as it progresses (pending → running → done|failed).
    If the worker container is killed mid-build (deploy, OOM, manual
    restart), the otp-build container also dies but the rebuild_jobs row
    stays in `running` forever — operators see ghost "still building"
    entries that never resolve, and the same session may try to queue
    another rebuild but get blocked by the one-rebuild-per-session lock.

    By the time the worker reaches its main loop, no `docker compose run`
    invocation from a prior worker process can still be alive (subprocess
    handles don't survive container restart), so anything in `running`
    status at startup is by definition orphaned. Mark them `failed` with
    a log line annotating the cleanup so post-hoc analysis is clear about
    what happened.

    Returns the number of rows marked. Caller is responsible for the
    surrounding error handling — we don't want a startup hiccup here to
    crash the worker.
    """
    from sqlalchemy import select

    with SessionLocal() as db:
        orphans = list(
            db.execute(select(RebuildJob).where(RebuildJob.status == "running")).scalars().all()
        )
        if not orphans:
            return 0
        now = datetime.now(UTC)
        for job in orphans:
            existing_log = job.log or ""
            note = (
                f"\n--- [v0.1.32] worker startup: marked failed (orphaned by "
                f"worker restart at {now.isoformat()}) ---\n"
            )
            job.log = existing_log + note
            job.status = "failed"
            job.finished_at = now
        db.commit()
        return len(orphans)


def main() -> None:
    log.info("worker starting; debounce + tick are live-read from platform_config")

    # v0.1.32 — clean up any rebuild_jobs left in `running` status by a
    # previous worker process that died mid-build. Wrapped in try/except
    # so a malformed row can't keep the worker from booting.
    try:
        n = _mark_orphaned_rebuild_jobs()
        if n:
            log.warning("marked %d orphaned rebuild_jobs as failed at startup", n)
    except Exception:
        log.exception("orphan rebuild_jobs cleanup failed at startup (non-fatal)")

    # A build container outlives the worker that started it. Its job was just
    # marked failed, so nothing would ever read its result — stop it before it
    # competes with the next build for memory.
    _kill_orphaned_build_containers()

    # v0.1.38 — restart any containers a max-memory rebuild left stopped if the
    # previous worker died mid-build before its `finally` could run.
    _recover_max_memory_stopped()

    # #392 — coverage runs execute here, beside the build loop.
    _start_coverage_executor()

    # Step 5 of the multimodal design — the engines started on demand.
    _start_engine_demand()

    # The station module's 22.20 — the places ÖBB's planner answered in the coverage runs, kept
    # and sent to the module as ÖBB's stop list (the runs already stored first).
    try:
        from .hafas_stop_list import start_in_worker

        start_in_worker()
    except Exception:
        log.exception("hafas stop list thread not started (non-fatal)")

    while True:
        try:
            tick()
            handle_reload_trigger()
        except Exception:
            log.exception("worker tick failed")
        # Tick interval is admin-editable in Admin -> Configuration -> Worker
        # timing (v0.1.11). config_service caches for 30 s so a save in the
        # UI takes up to ~30 s + the previous tick's interval to take effect.
        time.sleep(_tick_seconds())


def _start_coverage_executor() -> None:
    """Start the coverage executor thread and release its runs at SIGTERM.

    The handler releases the claims (bounded wait, see
    `CoverageExecutor.release`), then ends the process at once. Before #392
    SIGTERM did nothing to this process (PID 1 of its container, no handler)
    and Docker killed it 10 s later; ending now has the same effect, sooner:
    a build's `docker run` is abandoned as before and its container is
    killed by the next worker's startup. Without the release a run would
    resume anyway, once its heartbeat is stale (3 minutes)."""
    from .network_coverage.executor import CoverageExecutor

    executor = CoverageExecutor()
    executor.start()

    def _on_sigterm(signum: int, _frame: object) -> None:
        executor.release()
        logging.shutdown()
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, _on_sigterm)


def _tick_seconds() -> int:
    """Read WORKER_TICK_SECONDS from platform_config, fall back to 15 if the DB
    is unreachable (so the worker keeps ticking even during a Postgres blip)."""
    from . import config_service

    try:
        with SessionLocal() as db:
            return int(config_service.get(db, "WORKER_TICK_SECONDS"))
    except Exception:
        return 15


def _debounce_seconds() -> int:
    """Read REBUILD_DEBOUNCE_SECONDS from platform_config (admin-editable
    since v0.1.11). Falls back to settings.debounce_seconds (the .env
    legacy value) if the DB is unreachable."""
    from . import config_service

    try:
        with SessionLocal() as db:
            return int(config_service.get(db, "REBUILD_DEBOUNCE_SECONDS"))
    except Exception:
        return settings.debounce_seconds


def _note_jobs_waiting_for_refresh(db: Any) -> None:
    """One line in the log of each pending job held back by a running refresh
    of its session (`refresh_progress.running_for`), written once: the job
    list then says why a pending job does not start."""
    log_text = func.coalesce(RebuildJob.log, "")
    db.execute(
        update(RebuildJob)
        .where(
            RebuildJob.status == "pending",
            refresh_progress.running_for(RebuildJob.session_id),
            ~log_text.contains(WAITING_FOR_REFRESH, autoescape=True),
        )
        .values(log=log_text + f"{WAITING_FOR_REFRESH} ({datetime.now(UTC).isoformat()})\n")
    )
    db.commit()


def _next_pending_job(db: Any) -> RebuildJob | None:
    """The oldest pending job that may start now, or None: no refresh of its
    session is running (a refresh stores its files one at a time and queues a
    rebuild with the first: a build started then reads half the new files,
    and the next file queues a second job; `refresh_progress.running_for`),
    and its debounce has passed. A job held back by a refresh starts at the
    first tick after the refresh ends, with every file it stored."""
    _note_jobs_waiting_for_refresh(db)
    job: RebuildJob | None = (
        db.query(RebuildJob)
        .filter(RebuildJob.status == "pending")
        .filter(~refresh_progress.running_for(RebuildJob.session_id))
        .order_by(RebuildJob.created_at.asc())
        .first()
    )
    if job is None:
        return None
    if datetime.now(UTC) < job.created_at + timedelta(seconds=_debounce_seconds()):
        return None
    return job


def tick() -> None:
    with SessionLocal() as db:
        job = _next_pending_job(db)
        if job is None:
            return

        job_id = job.id
        sid = job.session_id
        # Max-memory when the job asked for it, or when its session asks for
        # it now (`ingestion.wants_max_memory`: set after the job was queued).
        row = db.get(SessionRow, sid) if sid is not None else None
        max_memory = bool(job.max_memory) or ingestion.wants_max_memory(
            getattr(row, "config", None)
        )
        # Conditional claim: an operator may have cancelled the job since the
        # SELECT above, and that must win over starting it; a refresh that
        # began in between holds it back too.
        claimed = db.execute(
            update(RebuildJob)
            .where(
                RebuildJob.id == job_id,
                RebuildJob.status == "pending",
                ~refresh_progress.running_for(RebuildJob.session_id),
            )
            .values(status="running", started_at=datetime.now(UTC), max_memory=max_memory)
            .returning(RebuildJob.id)
        ).scalar_one_or_none()
        db.commit()
        if claimed is None:
            return

    log.info("running rebuild job %s (session=%s max_memory=%s)", job_id, sid, max_memory)
    # P1 MOTIS — dispatch to the engine-appropriate builder. We resolve
    # engine in its own short txn so the row's session field is fresh
    # (operator may have edited it between job-enqueue and tick).
    engine = "otp"
    if sid is not None:
        with SessionLocal() as db:
            row = db.get(SessionRow, sid)
            if row is not None:
                engine = getattr(row, "engine", "otp") or "otp"
    container = _build_container_name(job_id)
    done = threading.Event()
    guard = _Guard()
    watcher = threading.Thread(
        target=_watch_for_cancel, args=(job_id, container, done, guard), daemon=True
    )
    watcher.start()
    try:
        output, success, graph_path = _run_engine_build(
            engine, job_id=job_id, session_id=sid, max_memory=max_memory, container=container
        )
    finally:
        done.set()
        watcher.join(timeout=_CANCEL_POLL_SECONDS + 5)

    with SessionLocal() as db:
        job = db.get(RebuildJob, job_id)
        if job is None:  # pragma: no cover  defensive
            return
        job.finished_at = datetime.now(UTC)
        job.status = _final_status(
            success=success, cancel_requested=job.cancel_requested_at is not None
        )
        if job.status == "cancelled" and output not in (
            _CANCELLED_WHILE_WAITING,
            _CANCELLED_WHILE_SENDING,
        ):
            output += "\n[viator] cancelled by an operator: build container stopped\n"
        if guard.reason is not None and not success:
            output += f"\n[viator] stopped by the worker: {guard.reason}\n"
        job.log = (job.log or "") + output[-32_000:]
        job.graph_path = graph_path

        # Auto-advance the session's state on a successful build so the
        # operator only has to click 'promote' to reach 'serving'.
        if success and sid is not None:
            s = db.get(SessionRow, sid)
            if s is not None and s.state in (
                SessionState.POPULATED.value,
                SessionState.CONFIGURED.value,
            ):
                s.state = SessionState.GRAPH_BUILT.value

        # v0.1.20 — record a graph_snapshots row so the admin UI can show
        # what was rebuilt, when, what's in it, and which build is current.
        # Without this row the rebuild table can only show timestamps + log
        # tail (the pre-v0.1.20 state of affairs). The schema's been ready
        # since spec §6.6 — this is just wiring it up.
        #
        # Best-effort: a snapshot write failure must never flip a successful
        # build to "failed", because the graph file on disk is real and
        # already wired into the symlink at this point. We log loudly so the
        # operator can still find the build via job log even if the snapshot
        # never materialised.
        #
        # v0.1.23 — `enumerate_session_inputs` walks the inbox directly and
        # captures every file OTP actually consumed (gtfs/, netex/, osm/),
        # not just the Upload-table subset. Refresh-from-URL doesn't write
        # Upload rows yet (separate v0.1.24+ work), so the v0.1.20 logic
        # surfaced an empty inputs list on NAP-imported sessions. The inbox
        # scan closes that gap by computing sha256 directly from disk; the
        # `Upload` table is still consulted (for manually-uploaded files
        # we record their upload_id and source: "uploaded") but no longer
        # the sole source of truth.
        if success and sid is not None and graph_path:
            try:
                inbox_root = settings.inbox_dir / sid
                inputs = graph_snapshots.enumerate_session_inputs(db, sid, inbox_root)
                graph_snapshots.record_snapshot(
                    db,
                    session_id=sid,
                    rebuild_job_id=job_id,
                    graph_path=Path(graph_path),
                    source_inputs=inputs,
                )
            except Exception:
                log.exception(
                    "snapshot recording failed for job %s — build itself "
                    "succeeded, graph is still on disk and symlinked",
                    job_id,
                )

        db.commit()


# The log of a job cancelled while it waited for the station module's build:
# no build container was ever started, so tick() adds no "container stopped".
_CANCELLED_WHILE_WAITING = (
    "[viator] cancelled by an operator while waiting for the station module build: "
    "no build container was started\n"
)


# The log of a job cancelled while it sent the session's stop extracts.
_CANCELLED_WHILE_SENDING = (
    "[viator] cancelled by an operator while sending the stop extracts to the station "
    "module: no build container was started\n"
)


def _run_engine_build(
    engine: str,
    *,
    job_id: uuid.UUID,
    session_id: str | None,
    max_memory: bool,
    container: str,
) -> tuple[str, bool, str]:
    """The build of one job. First, whatever the engine, the session's stop
    extracts the station module lacks are sent (MSMM 22.3, D-R15 A), within
    `station_extract_upload.BUILD_BUDGET_SECONDS`. Then a MOTIS graph is built
    after the station module's build has ended (MSMM decision 6): the wait
    comes after the upload, so that the build sees the new extracts, and
    whatever ends the upload or the wait the graph is built, unless the
    operator cancelled the job meanwhile. A country of the session without a
    station reference never stops it: the job's log gets a warning
    (`_note_country_warning`)."""
    if session_id is not None and _sending_cancelled(job_id, session_id):
        return _CANCELLED_WHILE_SENDING, False, ""
    if engine == "motis" and _waiting_cancelled(job_id):
        return _CANCELLED_WHILE_WAITING, False, ""
    _note_country_warning(job_id, session_id)
    refusal = _disk_refusal(engine, session_id)
    if refusal is not None:
        log.error("rebuild job %s not started: %s", job_id, refusal)
        return f"[viator] not started: {refusal}\n", False, ""
    if engine == "motis":
        return run_build_motis(
            session_id=session_id, max_memory=max_memory, container_name=container
        )
    return run_build(session_id=session_id, max_memory=max_memory, container_name=container)


def _disk_refusal(engine: str, session_id: str | None) -> str | None:
    """Why the build must not start for want of free disk (`disk_guard.start_refusal`)."""
    graph_dir = Path(str(settings.graph_dir))
    if session_id is None:
        session_root = graph_dir
    elif engine == "motis":
        session_root = graph_dir / "motis" / session_id
    else:
        session_root = graph_dir / session_id
    return disk_guard.start_refusal(graph_dir, session_root, settings.build_min_free_gb)


def _sending_cancelled(job_id: uuid.UUID, session_id: str) -> bool:
    """Send the session's stop extracts the module lacks; True when the
    operator cancelled the job meanwhile. The upload must never keep the
    graph from being built: a failure is logged, and the build goes on."""
    try:
        sent = _send_station_extracts(job_id, session_id)
    except Exception as exc:
        log.warning("station extracts not sent for job %s (%s)", job_id, type(exc).__name__)
        return False
    return sent.cancelled


def _waiting_cancelled(job_id: uuid.UUID) -> bool:
    """Wait for the module's station build (MOTIS); True when the operator
    cancelled the job meanwhile. The wait must never leave the job `running`
    nor keep the graph from being built: a failure is logged, and the build
    goes on."""
    try:
        waited = _wait_for_station_build(job_id)
    except Exception as exc:
        log.warning("station build wait failed for job %s (%s)", job_id, type(exc).__name__)
        return False
    return not waited.build_graph


def _note_country_warning(job_id: uuid.UUID, session_id: str | None) -> None:
    """The country gate of a graph build (`country_gate.unserved`), asked
    after the stop extracts were sent and the module's station build waited
    for: a declared country neither VIATOR's Trainline list nor the station
    module knows (or not checked, the module not answering) gets a warning
    line in the job's log at once, and the graph is built all the same (it
    routes such a country by coordinates). A failure of the check is logged
    and changes nothing."""
    if session_id is None:
        return
    try:
        with SessionLocal() as db:
            session = db.get(SessionRow, session_id)
            found = country_gate.unserved(db, session.config if session else None)
    except Exception as exc:
        log.warning("country gate not checked for %s (%s)", session_id, type(exc).__name__)
        return
    if not found.countries:
        return
    log.warning(
        "rebuild.country_unserved session=%s countries=%s checked=%s",
        session_id,
        ",".join(found.countries),
        str(found.checked).lower(),
    )
    _note_station_build(job_id, country_gate.build_warning(found))


def _send_station_extracts(job_id: uuid.UUID, session_id: str) -> station_extract_upload.PassResult:
    """Send the session's stop extracts the module lacks, before the graph
    build (and, for MOTIS, before the station build it waits for), and note
    the counts on the job. Without the module configured nothing is called
    and nothing is noted."""

    def should_stop() -> bool:
        try:
            return _cancel_requested(job_id)
        except Exception:
            return False

    result = station_extract_upload.send_session(
        session_id,
        budget=station_extract_upload.BUILD_BUDGET_SECONDS,
        should_stop=should_stop,
        # Only extracts already made: no extraction starts before a graph
        # build, so none can run into it (the refresh's pass makes them).
        cache_only=True,
    )
    line = station_extract_upload.log_line(result)
    if line:
        _note_station_build(job_id, line)
    return result


def _note_station_build(job_id: uuid.UUID, line: str) -> None:
    """Append one line of the station build wait to the job's log at once, so
    the Sessions page shows the wait while it lasts. Appended in SQL: the web
    app may append a cancel line to the same log meanwhile. Best-effort: a
    failed write never stops the wait nor the build."""
    try:
        with SessionLocal() as db:
            db.execute(
                update(RebuildJob)
                .where(RebuildJob.id == job_id)
                .values(log=func.coalesce(RebuildJob.log, "") + line)
            )
            db.commit()
    except Exception as exc:
        log.warning("station build line not recorded for job %s (%s)", job_id, type(exc).__name__)


def _wait_for_station_build(job_id: uuid.UUID) -> station_builds.WaitResult:
    """Ask the station module for a build and wait for its end (at most 30
    minutes), recording the wait on the job. Without the module configured,
    nothing is recorded and nothing waits."""

    def should_stop() -> bool:
        try:
            return _cancel_requested(job_id)
        except Exception:
            return False

    def on_waiting(build_id: int) -> None:
        _note_station_build(
            job_id, station_builds.log_line(station_builds.WAITING, build_id=build_id)
        )

    waited = station_builds.wait_before_graph(should_stop=should_stop, on_waiting=on_waiting)
    if waited.outcome != station_builds.OFF:
        _note_station_build(
            job_id,
            station_builds.log_line(waited.outcome, build_id=waited.build_id, reason=waited.reason),
        )
    return waited


def _final_status(*, success: bool, cancel_requested: bool) -> str:
    """A build that finished before the kill landed is still `done`: its graph
    is already promoted, so calling it cancelled would misreport what serves."""
    if success:
        return "done"
    return "cancelled" if cancel_requested else "failed"


def _build_container_name(job_id: uuid.UUID) -> str:
    return f"{_BUILD_CONTAINER_PREFIX}{job_id}"


def _cancel_requested(job_id: uuid.UUID) -> bool:
    with SessionLocal() as db:
        job = db.get(RebuildJob, job_id)
        return job is not None and job.cancel_requested_at is not None


def _kill_container(name: str) -> None:
    # Fails harmlessly between the MOTIS `config` and `import` containers,
    # when no container carries the name.
    subprocess.run(  # noqa: S603
        [_DOCKER, "kill", name], capture_output=True, text=True, check=False
    )


@dataclass
class _Guard:
    """What stopped a rebuild other than an operator: set once by the watcher,
    then written into the job's log by `tick()`."""

    started: float = field(default_factory=time.monotonic)
    reason: str | None = None


def _guard_stops(guard: _Guard, job_id: uuid.UUID, container: str) -> bool:
    """True once the rebuild must stop for the disk or its duration
    (`disk_guard.stop_reason`); its container is then killed on every poll."""
    if guard.reason is None:
        guard.reason = disk_guard.stop_reason(
            Path(str(settings.graph_dir)),
            settings.build_min_free_gb,
            time.monotonic() - guard.started,
            settings.build_max_hours,
        )
        if guard.reason is None:
            return False
        log.error("rebuild job %s stopped: %s", job_id, guard.reason)
    _kill_container(container)
    return True


def _watch_for_cancel(
    job_id: uuid.UUID, container: str, done: threading.Event, guard: _Guard | None = None
) -> None:
    """Runs beside a build. Once the job is cancelled, or `guard` says it must
    stop, kill its container on every poll: MOTIS runs `config` then `import`
    under the same name, and a container started after the first kill must not
    survive either."""
    seen = False
    while not done.wait(_CANCEL_POLL_SECONDS):
        try:
            if guard is not None and _guard_stops(guard, job_id, container):
                continue
            if not _cancel_requested(job_id):
                continue
            if not seen:
                log.warning("rebuild job %s cancelled: stopping %s", job_id, container)
                seen = True
            _kill_container(container)
        except Exception:
            log.exception("cancel check failed for rebuild job %s", job_id)


def _kill_orphaned_build_containers() -> None:
    ps = subprocess.run(  # noqa: S603
        [_DOCKER, "ps", "-q", "--filter", f"name=^{_BUILD_CONTAINER_PREFIX}"],
        capture_output=True,
        text=True,
        check=False,
    )
    ids = ps.stdout.split()
    if ps.returncode != 0 or not ids:
        return
    log.warning("stopping %d build container(s) left by a previous worker", len(ids))
    for cid in ids:
        _kill_container(cid)


def _list_serving_sessions() -> list[str]:
    """Return the IDs of every session currently in 'serving' state."""
    with SessionLocal() as db:
        rows = db.query(SessionRow).filter(SessionRow.state == SessionState.SERVING.value).all()
        return [r.id for r in rows]


def _service_name_for(session: SessionRow) -> str:
    """Per-session compose service name, engine-aware.

    Matches the per-engine templates emitted by `app/sessions_orchestrator.py`:
    OTP sessions render as `otp-<sid>`, MOTIS sessions as `motis-<sid>`.
    Pre-Phase-1, every serve container was OTP so the prefix was hard-coded
    everywhere that targeted serving sessions by name. Now the engine
    column drives the choice."""
    engine = getattr(session, "engine", "otp") or "otp"
    return f"{engine}-{session.id}"


def _serving_session_services() -> list[str]:
    """Per-session compose service names for every session currently in
    'serving' state, engine-aware. Used by the reload-trigger handler and
    the max-memory rebuild stop list — both of which previously assumed
    every serving session was OTP."""
    with SessionLocal() as db:
        rows = db.query(SessionRow).filter(SessionRow.state == SessionState.SERVING.value).all()
        return [_service_name_for(r) for r in rows]


# ── Engines started on demand (app/engine_demand.py) ────────────────
# The rule and the loop are in that module; these are the database reads and
# the docker calls it is given.


def _on_demand_engines() -> list[engine_demand.Engine]:
    """The serving sessions whose engine is started on demand, with their service."""
    with SessionLocal() as db:
        rows = db.query(SessionRow).filter(SessionRow.state == SessionState.SERVING.value).all()
        return [
            engine_demand.Engine(r.id, _service_name_for(r))
            for r in rows
            if engine_demand.wants_on_demand(r.config)
        ]


def _on_demand_services() -> set[str]:
    """Their services. Empty when the sessions cannot be read: every engine is
    then handled as one that runs all the time, as before this setting."""
    try:
        return {e.service for e in _on_demand_engines()}
    except Exception:
        log.exception("on-demand sessions could not be read; every engine handled as always on")
        return set()


def _without_on_demand(services: list[str]) -> list[str]:
    """`services` without the engines started on demand, order kept."""
    on_demand = _on_demand_services()
    return [s for s in services if s not in on_demand]


def _coverage_pinned_sessions() -> set[str]:
    """The sessions a running coverage run asks: their engines are kept up. A
    fan-out run (no session of its own) asks every session."""
    from .models import NetworkCoverageRun

    with SessionLocal() as db:
        rows = (
            db.query(NetworkCoverageRun.session_id)
            .filter(NetworkCoverageRun.status == "running")
            .all()
        )
    pinned = {sid for (sid,) in rows if sid}
    if any(sid is None for (sid,) in rows):
        pinned |= {e.session_id for e in _on_demand_engines()}
    return pinned


def _on_demand_max_running() -> int:
    from . import config_service

    with SessionLocal() as db:
        return int(config_service.get_all(db)["ENGINES_ON_DEMAND_MAX_RUNNING"])


def _start_on_demand(services: list[str]) -> None:
    """`up -d` and not `start`: an engine never used has no container yet."""
    r = _compose("up", "-d", "--no-deps", *services)
    if r.returncode != 0:
        log.warning(
            "engine demand: start of %s failed (exit %s): %s",
            _log_safe(services),
            r.returncode,
            r.stderr.strip(),
        )


def _stop_on_demand(services: list[str]) -> None:
    r = _compose("stop", *services)
    if r.returncode != 0:
        log.warning(
            "engine demand: stop of %s failed (exit %s): %s",
            _log_safe(services),
            r.returncode,
            r.stderr.strip(),
        )


def _engine_demand_loop() -> engine_demand.DemandLoop:
    return engine_demand.DemandLoop(
        engines=_on_demand_engines,
        pinned=_coverage_pinned_sessions,
        max_running=_on_demand_max_running,
        running=_running_services,
        start=_start_on_demand,
        stop=_stop_on_demand,
        # A max-memory rebuild holds every engine down until its marker is gone.
        paused=_MAXMEM_MARKER.exists,
        always_on=_serving_session_services,
    )


def _start_engine_demand() -> threading.Thread | None:
    """Start the thread that keeps the engines started on demand (non-fatal)."""
    try:
        thread = threading.Thread(
            target=_engine_demand_loop().serve_forever, name="engine-demand", daemon=True
        )
        thread.start()
    except Exception:
        log.exception("engine demand thread not started (non-fatal)")
        return None
    return thread


def _parse_otp_service_names(ps_output: str) -> set[str]:
    """Extract per-session OTP compose service names from `docker ps` output.

    Input is a `docker ps -a --format {{.Names}}` listing filtered to
    `name=^viator-otp-`. We turn each container name back into its
    compose service name so it can be compared against the set of
    services the orchestrator currently wants to be running.

    Container naming convention (compose project=`viator`, replica index
    appended by compose):

      viator-otp-<sid>-1                 → `otp-<sid>` (per-session serve)
      viator-otp-build-run-<random hex>  → ephemeral build container,
                                           skipped (always orphan-shaped
                                           but never something we should
                                           tear down — `docker compose
                                           run --rm` cleans these itself)

    Audit-2026-05 #25 surfaced the prior `docker ps` (running-only) form
    of this code missed Exited (143) orphans. Tested via
    tests/unit/test_worker_orphan_parse.py.
    """
    services: set[str] = set()
    for line in ps_output.splitlines():
        name = line.strip()
        if not name.startswith("viator-"):
            continue
        inner = name[len("viator-") :]
        # Defensive: only process per-session OTP containers. The
        # `name=^viator-otp-` docker filter upstream should already
        # exclude `viator-web-1`, `viator-postgres-1`, etc., but this
        # guard keeps the helper correct if a future caller drops or
        # changes the filter — tested in
        # test_unrelated_viator_containers_are_ignored.
        if not inner.startswith("otp-"):
            continue
        # Skip ephemeral `docker compose run --rm` build containers.
        # They match `viator-otp-*` but aren't compose services we
        # manage; trying to `compose rm` them produces noisy "no such
        # service" errors.
        if inner.startswith("otp-build-"):
            continue
        # `viator-<service>-<replica>`: replica is the numeric compose
        # index. Strip it to recover the service name.
        stem, _, last = inner.rpartition("-")
        if stem and last.isdigit():
            services.add(stem)
        else:
            # Unexpected name shape — keep the whole inner so the orphan
            # cleanup sees it (and the eventual `compose rm` will surface
            # the anomaly via a logged warning).
            services.add(inner)
    return services


# Audit-2026-05 #27 — non-compose OTP containers.
# Anything running our viator-otp image but NOT under the compose project
# (e.g. an operator's `docker run ghcr.io/top-phe/viator-otp:vX cat …` debug
# container that lingered for 45h on 2026-05-07 as `wizardly_pasteur`).
# We don't auto-remove (could be intentional) — just log a warning.
_OTP_IMAGE_PREFIX = "ghcr.io/top-phe/viator-otp"


def _find_non_compose_otp_containers(ps_output: str) -> list[tuple[str, str, str]]:
    """Parse `docker ps -a --format '{{.Names}}\\t{{.Image}}\\t{{.Status}}'`
    output and return rows for containers that:

      - run our OTP image (`ghcr.io/top-phe/viator-otp:*`)
      - are NOT under the compose project (name doesn't start with `viator-`)

    Returns a list of `(name, image, status)` tuples for the warning logger.
    Returns an empty list when input is empty / malformed / no matches —
    callers should treat that as the success case.

    Audit-2026-05 #27 — surfaced when `wizardly_pasteur` (image
    `ghcr.io/top-phe/viator-otp:v0.1.30`) lingered 45h after a manual
    `docker run … cat /opt/otp/entrypoint.sh` debug invocation. Tested
    in `tests/unit/test_worker_orphan_parse.py`.
    """
    found: list[tuple[str, str, str]] = []
    for line in ps_output.splitlines():
        parts = line.strip().split("\t")
        if len(parts) < 3:
            continue
        name, image, status = parts[0], parts[1], parts[2]
        if not name or not image:
            continue
        if not image.startswith(_OTP_IMAGE_PREFIX):
            continue
        if name.startswith("viator-"):
            # Compose-managed — handled by the existing orphan-cleanup
            # path in handle_reload_trigger() (audit #25).
            continue
        found.append((name, image, status))
    return found


def handle_reload_trigger() -> None:
    """If `/data/generated/.reload-trigger` exists, apply the current set of
    per-session compose + nginx fragments to the running stack.

    Steps:
      1. `docker compose -p viator up -d` — picks up any new `otp-<sid>`
         services from the regenerated `docker-compose.sessions.yml`.
      2. `docker exec viator-nginx-1 nginx -s reload` — picks up any new
         `location /otp/<sid>/ → otp-<sid>:8080` blocks.
      3. Delete the trigger file.

    Idempotent: running with no diffs is a no-op.
    """
    if not _RELOAD_TRIGGER.exists():
        return
    log.info("reload trigger seen at %s; applying compose + nginx reload", _RELOAD_TRIGGER)

    # Find which per-session services we need to bring up. Engine-aware:
    # OTP sessions resolve as `otp-<sid>`, MOTIS as `motis-<sid>` — matching
    # the per-engine templates in app/sessions_orchestrator.py. Targeting
    # specific service names keeps a broken include from triggering rebuilds
    # of long-running services (web, nginx, postgres) on every retry.
    serving_services = _serving_session_services()
    # An engine started on demand is brought up by the demand loop when it is
    # used, never here: a reload must not start every stopped engine at once.
    up_services = _without_on_demand(serving_services)
    if not up_services:
        log.info("reload trigger seen but no always-on session in serving state; no compose up")
    else:
        # docker compose up -d --no-deps <services>:
        # --no-deps prevents touching web/nginx/postgres even if the
        #   generated fragment somehow references them
        # explicit service names: only these services are created/updated
        # cwd=/srv/docker so docker compose finds docker-compose.yml + the
        #   generated/docker-compose.sessions.yml fragment via include.
        up_cmd = [
            "docker",
            "compose",
            "-p",
            "viator",
            "up",
            "-d",
            "--no-deps",
            *up_services,
        ]
        up = subprocess.run(  # noqa: S603
            up_cmd,
            cwd="/srv/docker",
            capture_output=True,
            text=True,
            check=False,
        )
        if up.returncode != 0:
            log.error(
                "compose up -d for %s failed (exit %s):\nstdout: %s\nstderr: %s",
                serving_services,
                up.returncode,
                up.stdout,
                up.stderr,
            )
            # Don't delete the trigger — we'll try again on the next tick.
            return

    # ── Orphan cleanup (v0.1.7, fixed audit-2026-05 #25) ─────────
    # When a session was deleted (or archived out of `serving`), its
    # `otp-<sid>` service is no longer in the regenerated compose
    # fragment. `docker compose up -d --no-deps` leaves the orphaned
    # container alive — it keeps running and consuming RAM despite
    # nginx no longer routing to it. Detect and remove them.
    #
    # Audit-2026-05 #25 — pre-this-fix this used `docker ps` (running
    # only). Containers SIGTERMed during a previous deploy and left in
    # `Exited (143)` state slipped through and accumulated indefinitely.
    # The 2026-05-07 incident triage confirmed this: two stopped OTP
    # containers from deleted sessions were lingering 21-25 hours after
    # the deploy that stopped them. Use `ps -a` so stopped containers
    # also count as orphans.
    #
    # Phase-1 (v0.1.43.04): this block stays OTP-only by design — the
    # `docker ps` filter below is `name=^viator-otp-`, and `motis-` services
    # would need their own pass. Filter the serving service names down to
    # the otp- prefix before computing what's "expected", so a MOTIS service
    # name doesn't accidentally inflate the OTP expected set and a removed
    # OTP session escapes orphan detection.
    expected_otp_services = {s for s in serving_services if s.startswith("otp-")}
    ps = subprocess.run(  # noqa: S603
        [_DOCKER, "ps", "-a", "--format", "{{.Names}}", "--filter", "name=^viator-otp-"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ps.returncode == 0:
        existing_otp_services = _parse_otp_service_names(ps.stdout)
        orphans = existing_otp_services - expected_otp_services
        for orphan in sorted(orphans):
            log.info("removing orphan compose service %s", orphan)
            rm = subprocess.run(  # noqa: S603
                [_DOCKER, "compose", "-p", "viator", "rm", "-f", "-s", "-v", orphan],
                cwd="/srv/docker",
                capture_output=True,
                text=True,
                check=False,
            )
            if rm.returncode != 0:
                log.warning(
                    "rm of orphan %s failed (exit %s); next tick will retry. stderr: %s",
                    orphan,
                    rm.returncode,
                    rm.stderr,
                )

    # ── Non-compose OTP containers (audit-2026-05 #27) ─────────────
    # Catch operator-spawned `docker run` containers using our OTP
    # image (e.g. `wizardly_pasteur` from a manual debug session).
    # These slip past audit #25's `name=^viator-otp-` filter. Don't
    # auto-remove (could be intentional debug); just log a clear
    # warning so the operator sees it during routine log review.
    ps_all = subprocess.run(  # noqa: S603
        [_DOCKER, "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ps_all.returncode == 0:
        non_compose = _find_non_compose_otp_containers(ps_all.stdout)
        for name, image, status in non_compose:
            log.warning(
                "non-compose OTP container detected: %s (image=%s status=%s) "
                "— not managed by sessions_orchestrator. If intentional "
                "(operator debug), ignore. Otherwise: docker rm -f %s",
                name,
                image,
                status,
                name,
            )

    # nginx -s reload (target the compose-labeled container).
    reload = subprocess.run(  # noqa: S603
        [_DOCKER, "exec", "viator-nginx-1", "nginx", "-s", "reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    if reload.returncode != 0:
        log.error(
            "nginx reload failed (exit %s):\nstdout: %s\nstderr: %s",
            reload.returncode,
            reload.stdout,
            reload.stderr,
        )
        return

    _RELOAD_TRIGGER.unlink(missing_ok=True)
    log.info("reload completed; trigger deleted")


def run_build(
    *, session_id: str | None, max_memory: bool = False, container_name: str | None = None
) -> tuple[str, bool, str]:
    """Invoke OTP build via the docker socket. Returns (log, success, graph_path).

    When `max_memory` is set, the worker first stops the serving sessions +
    observability stack to free the box, sizes the build heap to host RAM, runs
    the build, then restarts everything (in a `finally`, so a build failure
    still revives them). For the worst-case all-Europe build on a single VPS.
    """
    sid = session_id or "_phase1"
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    graph_target = Path(str(settings.graph_dir)) / sid / timestamp
    graph_target.mkdir(parents=True, exist_ok=True)

    # Resolve the operator's OSM-scope choice for this session and pass it
    # through to the build container. Default (transit-focused) wins for
    # legacy sessions whose config never set `osm_scope`. Validation is
    # defensive — bad strings raise here rather than at build time, so the
    # job's log shows a clear "unknown osm_scope" instead of a shell error
    # from the entrypoint.
    from . import (
        ingestion,
        osm_filter,
        osm_geo,
        otp_api_timeout,
        otp_heap,
        otp_timezone,
        router_config,
    )

    osm_scope = osm_filter.DEFAULT_SCOPE
    # v0.1.40 — geographic OSM scope: crop the street graph to these served
    # countries (orthogonal to osm_scope's tag filter). Empty ⇒ no crop
    # (legacy sessions build unchanged). See docs/osm-geographic-scope-design.md.
    osm_countries: list[str] = []
    # v0.1.21 — explicit transitModelTimeZone, required by OTP 2.9 when
    # the graph mixes agencies declaring different timezones (SNCF says
    # Europe/Paris, Eurostar says Europe/Brussels, etc). Default keeps
    # single-FR sessions working unchanged; UI lets operators override.
    otp_tz = otp_timezone.DEFAULT_TIMEZONE
    # v0.1.23 — per-session JVM heap. Default is the env-var-driven
    # `settings.otp_build_heap` (12g unless overridden in .env), so
    # legacy sessions keep building unchanged. Operators bumping a
    # session past the heap ceiling on a NAP-bulk-import (12+ providers,
    # France-wide) now do it via the UI dropdown instead of SSH-and-
    # restart-worker.
    otp_heap_value = settings.otp_build_heap
    # v0.1.24 — per-session OTP API processing timeout. Default 30s
    # (bumped from the pre-v0.1.24 hardcoded 10s); operator can dial up
    # to 60s/120s for cross-border/multi-NAP graphs that explore many
    # candidate paths before returning. Same read-from-config pattern.
    api_timeout = otp_api_timeout.DEFAULT_TIMEOUT
    providers: list[dict[str, Any]] = []
    # Map of credential_id → (auth_type, plaintext, param_name) for any
    # credentials referenced by GTFS-RT URLs in this session's providers.
    # Resolved here (with DB session in scope) so router_config.py stays pure.
    # Value tuple matches `app.router_config.ResolvedCredentials`'s schema —
    # auth_type is one of the AuthType literals; we cast at insert time.
    from .credentials import AuthType as _AuthType

    rt_credentials: dict[str, tuple[_AuthType, str, str | None]] = {}

    if session_id:
        with SessionLocal() as db:
            row = db.get(SessionRow, session_id)
            if row is not None and row.config:
                try:
                    osm_scope = osm_filter.validate_scope(row.config.get("osm_scope"))
                except ValueError as exc:
                    log.warning("session %s has bad osm_scope: %s — using default", sid, exc)
                try:
                    osm_countries = osm_geo.validate_countries(row.config.get("osm_countries"))
                except ValueError as exc:
                    log.warning(
                        "session %s has bad osm_countries: %s — skipping geo-crop", sid, exc
                    )
                try:
                    otp_tz = otp_timezone.validate_timezone(row.config.get("otp_timezone"))
                except ValueError as exc:
                    log.warning(
                        "session %s has bad otp_timezone: %s — using default %s",
                        sid,
                        exc,
                        otp_timezone.DEFAULT_TIMEZONE,
                    )
                try:
                    otp_heap_value = otp_heap.validate_heap(
                        row.config.get("otp_build_heap"),
                        default=settings.otp_build_heap,
                    )
                except ValueError as exc:
                    log.warning(
                        "session %s has bad otp_build_heap: %s — using default %s",
                        sid,
                        exc,
                        settings.otp_build_heap,
                    )
                try:
                    api_timeout = otp_api_timeout.validate_timeout(
                        row.config.get("otp_api_timeout")
                    )
                except ValueError as exc:
                    log.warning(
                        "session %s has bad otp_api_timeout: %s — using default %s",
                        sid,
                        exc,
                        otp_api_timeout.DEFAULT_TIMEOUT,
                    )
                try:
                    providers = ingestion.normalize_providers(row.config)
                except ValueError as exc:
                    log.warning(
                        "session %s has bad provider config: %s — using empty list", sid, exc
                    )

                # Materialise credentials for GTFS-RT URLs (v0.1.10). We
                # only resolve `gtfs_rt_credential_id` here because OTP
                # is the only consumer of this map; timetable/mct/stations
                # credentials apply at refresh time (handled by
                # `_refresh_one_task` in app/api/admin/sessions.py).
                from . import credentials as crypto_module
                from .models import UserCredential

                # Set comprehension produces set[Any | None] under --strict;
                # we narrow to set[str] explicitly so the loop variable is str
                # (and the dict key type matches `rt_credentials`'s annotation).
                referenced_ids: set[str] = {
                    p["gtfs_rt_credential_id"]
                    for p in providers
                    if isinstance(p.get("gtfs_rt_credential_id"), str)
                    and p["gtfs_rt_credential_id"]
                }
                for cid in referenced_ids:
                    try:
                        cred = db.get(UserCredential, uuid.UUID(cid))
                    except (ValueError, TypeError):
                        log.warning(
                            "session %s references malformed credential id %r — skipping",
                            sid,
                            cid,
                        )
                        continue
                    if cred is None:
                        log.warning(
                            "session %s references credential %s — not found, "
                            "GTFS-RT for the affected provider will be unauthenticated",
                            sid,
                            cid,
                        )
                        continue
                    try:
                        plaintext = crypto_module.decrypt(
                            cred.ciphertext, cred.nonce, settings.jwt_secret
                        )
                    except crypto_module.CredentialDecryptError as exc:
                        log.error(
                            "session %s credential %r cannot be decrypted: %s — "
                            "GTFS-RT for the affected provider will be unauthenticated",
                            sid,
                            cred.name,
                            exc,
                        )
                        continue
                    # cred.auth_type is `str` in the ORM but the value is
                    # constrained by the DB CHECK + app-side validate to one
                    # of the AuthType literals. The cast is the cheapest way
                    # to satisfy --strict mypy without runtime overhead.
                    from typing import cast as _cast

                    rt_credentials[cid] = (
                        _cast("_AuthType", cred.auth_type),
                        plaintext,
                        cred.param_name,
                    )

    # Generate per-session router-config.json. The entrypoint copies it
    # into BUILD_DIR (overriding the baked image default) before launching
    # OTP, so each provider's GTFS-RT URLs become real-time updaters at
    # graph load time.
    if session_id:
        try:
            session_inbox = ingestion.session_inbox(session_id)
            session_inbox.mkdir(parents=True, exist_ok=True)
            (session_inbox / "router-config.json").write_text(
                router_config.render_router_config(
                    providers,
                    credentials=rt_credentials or None,
                    api_timeout=api_timeout,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            log.warning("session %s router-config.json write failed: %s", sid, exc)

    # v0.1.40 — geographic OSM crop polygon. When the session selects
    # `osm_countries`, write the merged country MultiPolygon to the inbox; the
    # otp-build entrypoint runs `osmium extract --polygon` on it before the tag
    # filter, so the street graph covers only the served countries. Written
    # only when countries are set (else the entrypoint skips the crop). The
    # inbox is mounted read-only into otp-build, so it lands here in the worker.
    if session_id and osm_countries:
        try:
            session_inbox = ingestion.session_inbox(session_id)
            session_inbox.mkdir(parents=True, exist_ok=True)
            (session_inbox / "osm-crop.geojson").write_text(
                json.dumps(osm_geo.crop_geojson(osm_countries)),
                encoding="utf-8",
            )
        except Exception as exc:
            log.warning("session %s osm-crop.geojson write failed: %s — no geo-crop", sid, exc)
    elif session_id:
        # No countries selected → ensure a stale crop file from a previous
        # build doesn't silently keep cropping. Remove it if present.
        stale = ingestion.session_inbox(session_id) / "osm-crop.geojson"
        stale.unlink(missing_ok=True)

    # v0.1.38 — max-memory rebuild: free the box and size the heap to host RAM
    # before deriving the cap. The operator accepted stopping the journey-
    # planner sessions for this build; the `finally` at the end restarts them
    # (+ observability) so a build failure still revives the stack.
    host_gb = _host_total_gb()
    stopped_services: list[str] = []
    if max_memory:
        auto = (
            otp_heap.auto_build_heap(host_gb, headroom_gb=settings.otp_build_mem_headroom_gb)
            if host_gb is not None
            else None
        )
        if auto is not None:
            log.info(
                "max-memory rebuild: host=%dGB → auto build heap %s (was %s)",
                host_gb,
                auto,
                otp_heap_value,
            )
            otp_heap_value = auto
        else:
            log.warning(
                "max-memory rebuild requested but host RAM is unknown or too "
                "small to auto-size — keeping configured heap %s",
                otp_heap_value,
            )
        stopped_services = _max_memory_stop_targets(_serving_session_services())
        try:
            _MAXMEM_MARKER.parent.mkdir(parents=True, exist_ok=True)
            _MAXMEM_MARKER.write_text("\n".join(stopped_services), encoding="utf-8")
        except OSError as exc:
            log.warning("max-memory marker write failed (%s) — crash recovery off", exc)
        _stop_services(stopped_services)

    # Derive the build container's cgroup cap from the (possibly auto-sized)
    # heap so a per-session heap bump can't silently exceed a stale
    # OTP_BUILD_MEM_LIMIT and get OOM-killed (signal 9 `Killed`) mid-OSM-parse —
    # the JVM never even reaches its own -Xmx. Injected via the subprocess
    # environment so docker-compose's `mem_limit: ${OTP_BUILD_MEM_LIMIT:-12g}`
    # interpolation picks it up (a process env var beats the project's .env).
    mem_limit_value = otp_heap.mem_limit_for_heap(
        otp_heap_value, headroom_gb=settings.otp_build_mem_headroom_gb
    )
    needed_gb = otp_heap.heap_to_gb(mem_limit_value)
    if host_gb is not None and needed_gb > host_gb:
        log.warning(
            "session %s build needs ~%dGB (heap=%s + native headroom) but host "
            "has only %dGB RAM — build will likely OOM-kill. Lower the session "
            "heap, crop the OSM to the corridor, or use max-memory rebuild.",
            sid,
            needed_gb,
            otp_heap_value,
            host_gb,
        )
    build_env = {**os.environ, "OTP_BUILD_MEM_LIMIT": mem_limit_value}

    cmd = [
        _DOCKER,
        "compose",
        "-p",
        "viator",  # must match `name:` in docker/docker-compose.yml
        "run",
        "--rm",
        *_name_args(container_name),
        "-e",
        # v0.1.23 — heap now resolved from session config (with the env-var
        # default as fallback), not always from settings. Lets operators
        # size memory per session via the Configure form.
        f"OTP_HEAP={otp_heap_value}",
        "-e",
        f"OTP_INBOX_DIR=/var/otp/inbox/{sid}",
        "-e",
        f"OTP_OSM_SCOPE={osm_scope}",
        # v0.1.40 — geographic crop scope (CSV of ISO codes). The entrypoint
        # geo-crops via osm-crop.geojson (written above) when this is non-empty;
        # it's also part of the streetGraph cache key so toggling countries
        # invalidates the cache.
        "-e",
        f"OTP_OSM_COUNTRIES={','.join(osm_countries)}",
        # v0.1.21 — required by OTP 2.9 when the graph mixes agency tzs.
        "-e",
        f"OTP_TIMEZONE={otp_tz}",
        "otp-build",
    ]
    # `cmd` is built from constants + the configured session_id slug only;
    # nothing user-supplied. Bandit S603 does not apply.
    # cwd=/srv/docker so `docker compose` finds docker-compose.yml + the
    # generated/ include directory (mounted from the host's /opt/viator/docker/).
    log.info(
        "session %s build: heap=%s mem_limit=%s (derived)",
        sid,
        otp_heap_value,
        mem_limit_value,
    )
    succeeded = False
    try:
        proc = subprocess.run(  # noqa: S603
            cmd,
            cwd="/srv/docker",
            capture_output=True,
            text=True,
            check=False,
            env=build_env,
        )
        output = (
            f"[viator] build resources: OTP_HEAP={otp_heap_value} "
            f"OTP_BUILD_MEM_LIMIT={mem_limit_value} (cgroup cap derived from heap)\n"
            + proc.stdout
            + _STDERR_SEP
            + proc.stderr
        )

        if proc.returncode != 0:
            # Issue #374: the cap has no swap behind it any more, so a build
            # that outgrows it is OOM-killed at once — say so in the log
            # instead of leaving a bare non-zero exit (the JVM prints
            # nothing when the kernel kills it).
            return (
                output
                + f"\n[viator] otp build failed: {_describe_exit(proc.returncode)}"
                + f" (memory cap {mem_limit_value}, no swap)\n",
                False,
                "",
            )

        built = Path(str(settings.graph_dir)) / "graph.obj"
        if not built.exists():
            return output + "\nERROR: graph.obj not found after build", False, ""

        shutil.move(str(built), str(graph_target / "graph.obj"))

        # If the entrypoint emitted router-config.json alongside the graph
        # (v0.1.7 — generated from session.config.sources.providers[*].gtfs_rt),
        # move it next to graph.obj so the serving otp-<sid> container picks
        # up the GTFS-RT updaters at load time.
        built_router_cfg = Path(str(settings.graph_dir)) / "router-config.json"
        if built_router_cfg.exists():
            shutil.move(str(built_router_cfg), str(graph_target / "router-config.json"))

        current = Path(str(settings.graph_dir)) / sid / "current"
        if current.exists() or current.is_symlink():
            current.unlink()
        # IMPORTANT: relative target. The symlink lives inside a Docker volume
        # that's mounted at different paths in different containers (worker:
        # /data/graphs/<sid>/, otp-<sid>: /var/otp/graph/<sid>/). An absolute
        # target would only resolve in the worker's namespace; the otp serving
        # container would fail at startup with "graph.obj: No such file or
        # directory". A relative target (`current -> 20260429-042955`) works in
        # any container that mounts the volume.
        current.symlink_to(graph_target.name, target_is_directory=True)

        _prune_old_graphs(sid, keep=settings.graph_builds_kept)

        succeeded = True
        return output, True, str(graph_target)
    finally:
        if not succeeded:
            _discard_failed_build(graph_target)
        # Always revive what a max-memory rebuild stopped — even on build
        # failure or an exception promoting the graph. The serving containers
        # re-read their `current` symlink, so a rebuilt session comes back on
        # the fresh graph.
        if max_memory and stopped_services:
            _start_services(stopped_services)
            _MAXMEM_MARKER.unlink(missing_ok=True)


# Pinned in `app/engine_versions.py`, which the serve template reads too — build
# and serve must not drift apart. Was `:latest`, which never moved because the
# deploy path only pulls web/worker; see that module's docstring. The build
# version can be split from the serve one to try a candidate (VIATOR_MOTIS_BUILD_VERSION).
_MOTIS_IMAGE = engine_versions.MOTIS_BUILD_IMAGE
# The MOTIS program inside that image.
_MOTIS_PROGRAM = "/motis"


# Separator the rebuild-log emits between captured stdout and stderr from
# any docker subprocess. Module-level constant so Sonar's S1192 isn't
# tripped by the OTP + MOTIS builders both reaching for the same string.
_STDERR_SEP = "\n--- stderr ---\n"

# Exit statuses of a `docker run` whose process died on a signal (128 + n).
_SIGNAL_EXITS = {
    137: "killed (SIGKILL) - usually out of memory, or the container was stopped",
    139: "crashed (SIGSEGV, segmentation fault)",
    134: "aborted (SIGABRT)",
    143: "terminated (SIGTERM)",
}


def _describe_exit(code: int) -> str:
    """`exit 137 - killed (SIGKILL) - ...` for a rebuild log line."""
    meaning = _SIGNAL_EXITS.get(code)
    return f"exit {code}" + (f" - {meaning}" if meaning else "")


# When its import throws, MOTIS (exe/main.cc, 2.11.x) prints the message, then
# its whole configuration, and exits 1. With eu19's 105 feeds the configuration
# alone is longer than the 32 000 characters the job log keeps: on 2026-12-16 it
# pushed the message out of the log, and the build folder holding MOTIS's own
# logs was deleted, so the failure could not be explained.
_MOTIS_ERROR_PREFIX = "unable to import: "
_MOTIS_CONFIG_DUMP = "\nconfig:\n"
_MOTIS_ERROR_MAX_CHARS = 2_000
# The end of the MOTIS log written last (`<build>/logs/<step>.txt`), read before
# a failed build's folder is deleted.
_MOTIS_LOG_TAIL_BYTES = 16 * 1024
_MOTIS_LOG_TAIL_LINES = 12
_MOTIS_LOG_LINE_MAX_CHARS = 300
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _split_motis_error(stdout: str) -> tuple[str, str]:
    """`(stdout without MOTIS's configuration dump, MOTIS's error message)`.

    The message is on one line, and "" when MOTIS printed none: on success, and
    when it crashed or was killed, which print nothing."""
    start = stdout.find(_MOTIS_ERROR_PREFIX)
    if start < 0:
        return stdout, ""
    end = stdout.find(_MOTIS_CONFIG_DUMP, start)
    if end < 0:
        end = len(stdout)
    message = " ".join(stdout[start + len(_MOTIS_ERROR_PREFIX) : end].split())
    kept = stdout[:start] + "\n[viator] motis stopped on an error: see the end of this log"
    if end < len(stdout):
        left_out = len(stdout) - end
        kept += f" (the configuration it printed next is left out, {left_out} characters)"
    return kept + "\n", _clip(message, _MOTIS_ERROR_MAX_CHARS)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " …"


def _size_label(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 1_000_000 else f"{n / 1e3:.0f} kB"


def _motis_log_tail(logs_dir: Path) -> list[str]:
    """MOTIS's logs with their sizes, then the last lines of the one written
    last: the step that was running when the import stopped. Read before a
    failed build's folder is deleted, which takes these logs with it. Empty
    when there are none."""
    try:
        stats = {p: p.stat() for p in logs_dir.glob("*.txt") if p.is_file()}
    except OSError:
        return []
    if not stats:
        return []
    logs = sorted(stats, key=lambda p: (stats[p].st_mtime, p.name))
    lines = [
        "motis logs, last written last: "
        + ", ".join(f"{p.name} {_size_label(stats[p].st_size)}" for p in logs)
    ]
    written = [p for p in logs if stats[p].st_size > 0]
    if not written:
        return lines
    last = written[-1]
    size = stats[last].st_size
    try:
        with last.open("rb") as fh:
            fh.seek(max(0, size - _MOTIS_LOG_TAIL_BYTES))
            raw = fh.read(_MOTIS_LOG_TAIL_BYTES)
    except OSError:
        return lines
    text = _ANSI_ESCAPE.sub("", raw.decode("utf-8", "replace")).replace("\r", "\n")
    tail = [line.strip() for line in text.split("\n") if line.strip()]
    if size > _MOTIS_LOG_TAIL_BYTES:
        tail = tail[1:]  # the first line read may start mid-line
    lines.append(f"last lines of logs/{last.name}:")
    lines += [
        "  " + _clip(line, _MOTIS_LOG_LINE_MAX_CHARS) for line in tail[-_MOTIS_LOG_TAIL_LINES:]
    ]
    return lines


def _motis_build_mem_limit() -> str | None:
    """The MOTIS build containers' cap (MOTIS_BUILD_MEM_LIMIT), None for none.

    Issue #374: opt-in, and with `--memory-swap` equal to it (no swap), so a
    MOTIS import that outgrows it is OOM-killed (exit 137 in the build log)
    instead of filling the host swap. A malformed value is logged and ignored:
    a typo in `.env` must not stop every MOTIS build.
    """
    try:
        return memory_caps.validate_mem_limit(settings.motis_build_mem_limit)
    except ValueError as exc:
        log.warning("MOTIS_BUILD_MEM_LIMIT ignored: %s", exc)
        return None


def _strip_tiles_block(config_yml: Path) -> None:
    """Remove the top-level `tiles:` block from a MOTIS-generated config.yml.

    MOTIS's `config` subcommand always emits a `tiles:` section referencing
    `tiles-profiles/full.lua`, which is a built-in container asset that
    *doesn't* land in the data directory. At import time MOTIS verifies the
    file's presence and aborts with `[VERIFY FAIL] tiles profile
    tiles-profiles/full.lua does not exist`. VIATOR doesn't surface map
    tiles, so the cleanest mitigation is to delete the block here, between
    `config` and `import`.

    The YAML written by MOTIS is plain (no anchors, no folding, top-level
    keys flush to column 0). A simple state machine over lines is
    sufficient and avoids pulling PyYAML for one operation in the worker.
    """
    out: list[str] = []
    in_tiles = False
    for line in config_yml.read_text(encoding="utf-8").splitlines(keepends=True):
        if line.startswith("tiles:"):
            in_tiles = True
            continue
        if in_tiles:
            # Indented lines belong to the tiles: block; the first un-indented
            # line that doesn't start with whitespace ends it. Empty lines
            # mid-block stay in the block.
            stripped = line.lstrip(" \t")
            if line and line[0] not in (" ", "\t") and stripped:
                in_tiles = False
                out.append(line)
            continue
        out.append(line)
    # `config_yml` is constructed inside `run_build_motis` from
    # `settings.graph_dir / "motis" / session_id / <timestamp> / "config.yml"`.
    # The `session_id` is validated by the `_SLUG` regex at the API layer
    # (`^[a-z][a-z0-9-]+$` — see app/api/admin/sessions.py) before ever
    # reaching a rebuild job, so it cannot contain `..`, `/`, or any other
    # path-traversal char. Every other path component is a constant or a
    # `strftime`-formatted timestamp. Sonar's taint analysis can't follow
    # this validation chain — pythonsecurity:S2083 suppressed on next line.
    config_yml.write_text("".join(out), encoding="utf-8")  # NOSONAR


def _motis_change_notes(sid: str, config_yml: Path, inbox_root: Path) -> list[str]:
    """Writes the build's time to change into `config.yml` (4 minutes when the
    inbox holds a NeTEx file) and gives the notes for the job log. Never raises:
    a build does not fail over this."""
    try:
        return motis_config.set_change_minutes(config_yml, motis_config.change_minutes(inbox_root))
    except Exception as exc:
        log.warning("MOTIS time to change not written for %s (%s)", sid, type(exc).__name__)
        return [f"motis: time to change not written ({type(exc).__name__})"]


def run_build_motis(
    *, session_id: str | None, max_memory: bool = False, container_name: str | None = None
) -> tuple[str, bool, str]:
    """P1 MOTIS — invoke `/motis config` + `/motis import` via the docker socket.

    Returns the same `(log, success, data_path)` triple as the OTP builder
    so the `tick()` loop can stay engine-agnostic past the dispatch point.

    Lifecycle (mirrors motis-spike/README.md, post Phase-0.5 spike fixes):
      1. Read inbox/<sid>/osm/osm.pbf, inbox/<sid>/gtfs/*.zip and
         inbox/<sid>/netex/*.zip — same inputs operators already prepare
         for OTP plus the NeTEx slot the upload endpoint routes by format.
         MOTIS auto-detects each timetable file by content (the README
         lists GTFS + NeTEx + GTFS Flex + GTFS Fares v2 as supported).
      2. `/motis config <pbf> <timetable...>` writes `config.yml` into
         a fresh per-session staging dir under graphs/motis/<sid>/<timestamp>/.
      3. Strip the `tiles:` block from the generated config.yml. MOTIS
         bakes in a `tiles-profiles/full.lua` reference that lives inside
         the container image; the verify step at import time fails because
         the file isn't in the data dir. VIATOR doesn't surface map tiles,
         so dropping the block is the cleanest fix.
      4. `/motis import --data /data` reads the (now-edited) config and
         writes the preprocessed data flat into /data (without --data it
         defaults to /data/data/ which trips up the serve container).
      5. Promote the staging dir to `graphs/motis/<sid>/current` (relative
         symlink) so the serving `motis-<sid>` container's mount picks
         it up at /var/motis-graphs/motis/<sid>/current/.

    All `docker run` invocations use `--user 0:0` because the MOTIS image
    runs as a `motis` user by default which can't write to host-owned mount
    dirs. The serve container in `_MOTIS_SVC_TEMPLATE` uses the same override.

    `max_memory` is wired through for parity with the OTP builder but
    has no MOTIS-specific tuning yet — MOTIS's RAM footprint is dominated
    by data mmap, not heap. Operators who need to stop sibling services
    for big imports can flip it; the same `_stop_services` / `_start_services`
    plumbing runs.
    """
    if session_id is None:
        return "ERROR: MOTIS build requires a session_id (no phase1 path)", False, ""
    sid = session_id

    inbox_root = settings.inbox_dir / sid
    pbf = inbox_root / "osm" / "osm.pbf"
    gtfs_dir = inbox_root / "gtfs"
    netex_dir = inbox_root / "netex"
    timetable_files = _motis_timetable_files(inbox_root)

    if not pbf.exists():
        return f"ERROR: no osm.pbf at {pbf} — upload or refresh first", False, ""
    if not timetable_files:
        return (
            f"ERROR: no timetable files under {gtfs_dir} or {netex_dir} — upload or refresh first",
            False,
            "",
        )

    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    # MOTIS data lives under graphs/motis/<sid>/<timestamp>/ so the OTP
    # session subtree (graphs/<sid>/...) is never mixed with MOTIS data —
    # makes the orchestrator's per-engine mount path unambiguous.
    motis_root = Path(str(settings.graph_dir)) / "motis" / sid
    staging = motis_root / timestamp
    staging.mkdir(parents=True, exist_ok=True)

    stopped_services: list[str] = []
    if max_memory:
        # Mirrors the OTP path's recovery contract: the marker holds the
        # service names (one per line) so a worker crash mid-build lets the
        # next start-up revive what got stopped. A bare timestamp would
        # leave the recovery path with nothing to restart.
        stopped_services = _max_memory_stop_targets(_serving_session_services())
        try:
            _MAXMEM_MARKER.parent.mkdir(parents=True, exist_ok=True)
            _MAXMEM_MARKER.write_text("\n".join(stopped_services), encoding="utf-8")
        except OSError as exc:
            log.warning("max-memory marker write failed (%s) — crash recovery off", exc)
        _stop_services(stopped_services)

    succeeded = False
    try:
        # The MOTIS container is spawned via the *host's* docker daemon (the
        # worker has /var/run/docker.sock mounted). Bind-mounting the worker's
        # own path (e.g. /data/inbox/<sid>) would NOT work: the daemon
        # resolves those paths against the host filesystem, not the worker's
        # view, so a bind would silently create an empty host directory and
        # mount that — motis would then see no osm.pbf and fail with
        # `[VERIFY FAIL] path /inbox/osm/osm.pbf does not exist`. The fix is
        # to mount by *named volume* instead — both volume names match the
        # worker's own mount sources (`viator inspect` confirms).
        #
        # `--user` matches the WORKER's uid/gid (not the image's default
        # `motis` user, not `0:0`). The worker created the staging dir
        # under viator_graphs, so the dir is owned by the worker's uid;
        # MOTIS using the same uid can write to it. `0:0` (root) was an
        # earlier fix from the Phase-0.5 spike, but it left config.yml
        # root-owned — then `_strip_tiles_block` (running as the worker)
        # crashed with PermissionError on its rewrite. Matching uids
        # closes that loop.
        worker_user = f"{os.getuid()}:{os.getgid()}"
        build_mem_limit = _motis_build_mem_limit()
        common_cmd = [
            "docker",
            "run",
            "--rm",
            *_name_args(container_name),
            # Issue #374: `--memory X --memory-swap X` when MOTIS_BUILD_MEM_LIMIT
            # is set (cap, no swap); nothing when it is empty (the default).
            *memory_caps.docker_run_memory_args(build_mem_limit),
            # Issue #374: if the HOST runs out of memory, the kernel kills a
            # build first rather than a serving router or postgres.
            *memory_caps.BUILD_OOM_SCORE_ARGS,
            # The container's own log is capped like every other container's.
            *disk_guard.DOCKER_RUN_LOG_ARGS,
            "--user",
            worker_user,
            "--network",
            "viator_default",
            # Inbox volume mounted read-only — config & import only read.
            # All sessions' inboxes are visible at /inbox/<sid>/... in the
            # container; we always reference the current sid's subtree.
            "-v",
            "viator_inbox:/inbox:ro",
            # Graphs volume mounted read-write — staging dir lives at
            # /graphs/motis/<sid>/<timestamp>/. The worker already mkdir'd
            # this dir against its own /data/graphs mount, so it's visible
            # to the new container at the parallel path under /graphs.
            "-v",
            "viator_graphs:/graphs",
            "-w",
            f"/graphs/motis/{sid}/{timestamp}",
        ]

        # `/motis config <pbf> <gtfs...>` writes config.yml to cwd. The
        # container has no ENTRYPOINT, so the absolute binary path `/motis`
        # is required (not just `motis`). Container input paths reach into
        # the inbox volume at /inbox/<sid>/... (matching the host's
        # `viator_inbox` volume layout — the worker reads/writes the same
        # tree at /data/inbox/<sid>/...).
        in_container_pbf = f"/inbox/{sid}/osm/{pbf.name}"
        # Preserve each file's source subdir (gtfs/ or netex/) in the
        # in-container path so MOTIS auto-detects the right loader per
        # file. f.parent.name is "gtfs" or "netex" from the glob above.
        # What MOTIS cannot read is rewritten into a copy under the graphs
        # volume: NeTEx calendars and files (app/netex_calendar.py), GTFS files
        # (app/gtfs_motis_clean.py), which also get a time to change where they
        # publish none; the inbox keeps the original.
        netex_notes: list[str] = []
        in_container_timetables = [
            _motis_timetable_path(sid, f, motis_root, netex_notes) for f in timetable_files
        ]
        build_map_key = motis_reuse.key_of_map(_MOTIS_IMAGE, pbf)
        netex_notes += sncf_change_times.build_notes(inbox_root)
        # NeTEx first, GTFS as backup (app/timetable_backup.py): of two
        # providers of one timetable MOTIS is given one file; a small NeTEx
        # file is first tried alone, where a refusal costs seconds.
        backups = _MotisBackups(sid, inbox_root, motis_root)
        backups.choose(timetable_files, in_container_timetables)
        config_cmd = [
            *common_cmd,
            _MOTIS_IMAGE,
            _MOTIS_PROGRAM,
            "config",
            in_container_pbf,
            *in_container_timetables,
        ]

        log.info(
            "session %s MOTIS build: /motis config (timetable=%d feeds)",
            sid,
            len(timetable_files),
        )
        # `config_cmd` is built from constants + filesystem-derived names; nothing
        # operator-supplied flows untrimmed into the argv. Bandit S603 doesn't apply.
        config_proc = subprocess.run(  # noqa: S603
            config_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if config_proc.returncode != 0:
            return (
                (
                    f"[viator] motis config failed (exit {config_proc.returncode})\n"
                    + (config_proc.stdout or "")
                    + _STDERR_SEP
                    + (config_proc.stderr or "")
                ),
                False,
                "",
            )

        # `motis config` references `tiles-profiles/full.lua` (a built-in
        # asset inside the container image). At import time MOTIS verifies
        # that file exists in the data dir and aborts if not. VIATOR has
        # no use for map tiles, so we strip the `tiles:` block from the
        # generated config.yml here, between `config` and `import`. See
        # Phase-0.5 spike findings (2026-06-19).
        config_yml = staging / motis_reuse.CONFIG_FILE
        if not config_yml.exists():
            return (
                f"[viator] motis config produced no config.yml at {config_yml}",
                False,
                "",
            )
        _strip_tiles_block(config_yml)
        # A NeTEx file declaring no time zone is dropped whole by MOTIS unless
        # its dataset has a default_timezone; a GTFS agency stating none stops
        # the whole import (app/motis_timezones.py).
        try:
            tz_notes = motis_timezones.set_default_timezones(
                config_yml, _motis_dataset_timezones(sid)
            )
        except Exception as exc:  # never fail the build over this
            log.warning("MOTIS time zones not written for %s (%s)", sid, type(exc).__name__)
            tz_notes = [f"motis time zone: not written ({type(exc).__name__})"]
        # The session's own choices (app/motis_config.py), after MOTIS wrote its own.
        try:
            setting_notes = motis_config.apply(config_yml, _motis_import_settings(sid))
        except Exception as exc:  # never fail the build over this
            log.warning("MOTIS settings not written for %s (%s)", sid, type(exc).__name__)
            setting_notes = [f"motis setting: not written ({type(exc).__name__})"]
        # Four minutes at a NeTEx stop, whose times MOTIS does not read.
        change_notes = _motis_change_notes(sid, config_yml, inbox_root)
        # `motis config` wrote a dataset for every file; those this build does
        # not read leave config.yml here, the backups kept for a refusal. A
        # small NeTEx file is first tried alone, where a refusal costs seconds.
        backups.try_alone(common_cmd)
        reserve = backups.hold_back(config_yml)
        # What an earlier build of the session has already done (app/motis_reuse.py):
        # the streets and places of the same map, or all a failed build finished.
        reused = _motis_reuse_earlier_build(
            staging,
            motis_root,
            build_map_key,
            [_motis_worker_path(p) for p in in_container_timetables],
        )

        # `/motis import --data <dir>` reads <dir>/config.yml and writes
        # preprocessed data flat into <dir>. Without `--data` it defaults to
        # creating `data/` under cwd as the output dir, which then doesn't
        # match the serve container's `--data /var/motis-graphs/...` mount
        # path. cwd already IS the staging dir (set via -w on common_cmd),
        # so we pass the same path here.
        in_container_data = f"/graphs/motis/{sid}/{timestamp}"
        import_cmd = [
            *common_cmd,
            _MOTIS_IMAGE,
            _MOTIS_PROGRAM,
            "import",
            "--data",
            in_container_data,
        ]
        staged = _motis_staged_build(sid)
        log.info("session %s MOTIS build: /motis import%s", sid, " (in stages)" if staged else "")
        # A feed MOTIS refuses is left out and the import run again
        # (app/motis_refused.py): one bad feed no longer stops the build.
        import_proc, refused_notes = motis_refused.run_leaving_out_refused(
            _MotisImport(import_cmd, staged=staged, container_name=container_name),
            config_yml,
            error_of=lambda stdout: _split_motis_error(stdout)[1],
            reserve=reserve,
            on_refused=backups.refused_in_import,
        )
        refused_notes = reused.left_out + refused_notes
        stage_notes: list[str] = import_proc.lines() if staged else []
        motis_stdout, motis_error = _split_motis_error(import_proc.stdout or "")
        output = (
            # Records which engine built this graph. Under the old `:latest` the
            # tag said nothing — production ran v2.10.2 for months unnoticed — so
            # this line is only meaningful because the tag is now pinned. A probe
            # (`/motis --version`) was tried and dropped: it added a third docker
            # run to a lifecycle two tests deliberately assert is exactly two, and
            # the complete answer is the resolved *digest*, which belongs with the
            # `engine_build` row (MCT design ch.10.2), not a per-build shell-out.
            f"[viator] engine: {_MOTIS_IMAGE}\n"
            + (
                f"[viator] build memory cap: {build_mem_limit} (no swap)\n"
                if build_mem_limit
                else ""
            )
            + "[viator] motis config OK (tiles block stripped)\n"
            + (config_proc.stdout or "")
            + "\n--- motis import ---\n"
            + motis_stdout
            + _STDERR_SEP
            + (import_proc.stderr or "")
            # Last, so that `tick()`, which keeps the output's last 32 000
            # characters in the job log, keeps them: what the NeTEx copies
            # changed, the time zones, then MOTIS's loader errors (written to
            # logs/tt.txt, never to stdout).
            + "\n"
            + "".join(
                f"[viator] {line}\n"
                for line in gtfs_motis_clean.short_notes(netex_notes)
                + backups.notes()
                + change_notes
                + tz_notes
                + setting_notes
                + reused.notes
                + motis_timezones.import_error_lines(staging / "logs" / "tt.txt")
                + stage_notes
                + refused_notes
            )
        )

        if import_proc.returncode != 0:
            # The exit status is the only trace when MOTIS is killed: its
            # stderr is empty and the progress bars stop mid-step (2026-10-02,
            # eu19 died at "tt 92% sbb: Parse Files" with nothing else).
            # When it stops on an error instead (exit 1), its message goes last,
            # after the end of its own logs, which go with the build's folder.
            log_tail = _motis_log_tail(staging / "logs")
            kept = _motis_set_aside(staging, motis_root, refused_notes)
            return (
                output
                + "".join(f"[viator] {line}\n" for line in log_tail)
                + (f"[viator] motis: {kept}\n" if kept else "")
                + (f"[viator] motis stopped on an error: {motis_error}\n" if motis_error else "")
                + f"\n[viator] motis import failed: {_describe_exit(import_proc.returncode)}\n",
                False,
                "",
            )

        # Sanity check: config.yml must still exist post-import. MOTIS's
        # `tt.bin` is the actual proof of successful timetable indexing
        # (Phase-0.5 confirmed `nigiri/` is NOT a directory — Nigiri keeps
        # the timetable as flat files alongside config.yml).
        if not (staging / motis_reuse.CONFIG_FILE).exists() or not (staging / "tt.bin").exists():
            return (
                output + "\nERROR: post-import data dir missing config.yml or tt.bin",
                False,
                "",
            )

        current = motis_root / "current"
        if current.exists() or current.is_symlink():
            current.unlink()
        # Relative target — see the rationale in run_build's symlink section
        # (volume mount paths differ between worker and serve containers).
        current.symlink_to(staging.name, target_is_directory=True)

        _prune_old_motis_imports(sid, keep=settings.graph_builds_kept)

        succeeded = True
        return output, True, str(staging)
    finally:
        if not succeeded:
            _discard_failed_build(staging)
        if max_memory and stopped_services:
            _start_services(stopped_services)
            _MAXMEM_MARKER.unlink(missing_ok=True)


def _discard_failed_build(build_dir: Path) -> None:
    """Delete the folder a failed build wrote into.

    Success prunes old builds (`GRAPH_BUILDS_KEPT`), but nothing ever removed a *failed*
    build's folder, and a failed Europe-wide MOTIS import leaves tens of GB of
    partial street and timetable data behind. On 2026-10-01 about fifteen of
    them filled the 678 GB disk and took the site down (web, postgres). The
    build log is kept in `rebuild_jobs.log`. What a MOTIS import had finished is
    set aside before this, one folder per session (`_motis_set_aside`); the rest
    is of no use. Never removes the folder `current` points to.
    """
    if not build_dir.exists():
        return
    current = build_dir.parent / "current"
    try:
        if current.is_symlink() and current.resolve() == build_dir.resolve():
            return
    except OSError:
        return
    shutil.rmtree(build_dir, ignore_errors=True)
    log.info("removed failed build folder %s", build_dir)


# How a trial's import ended when MOTIS printed no message: a crash (abort,
# segmentation fault) is the file's doing; a kill (a cancel, the disk guard,
# the kernel) ends the trials; anything else says nothing about the file.
_TRIAL_CRASHED = frozenset({134, 139})
_TRIAL_STOPPED = frozenset({137, 143})


@dataclass
class _TrialRun:
    """The trials of one build: the verdicts, and what was done."""

    trials: timetable_backup.Trials
    keys: set[str] = field(default_factory=set)  # of the files still there
    tried: int = 0
    refused: int = 0
    stopped: bool = False
    started: float = field(default_factory=time.monotonic)

    def notes(self) -> list[str]:
        lines: list[str] = []
        if self.tried:
            minutes = (time.monotonic() - self.started) / 60
            end = ", stopped before the end" if self.stopped else ""
            lines.append(f"netex trial: {self.tried} files tried alone in {minutes:.1f} min{end}")
        if self.refused:
            lines.append(
                f"netex: {self.refused} files MOTIS refused, in a trial or an earlier import, "
                "are not given to it"
            )
        return lines


class _MotisBackups:
    """Which file of each pair of providers a MOTIS build reads
    (app/timetable_backup.py). Nothing here fails the build: on an error every
    file is given to MOTIS, as before, and the log says so."""

    def __init__(self, sid: str, inbox_root: Path, motis_root: Path):
        self._sid = sid
        self._inbox_root = inbox_root
        self._motis_root = motis_root
        self._choice = timetable_backup.Choice()
        # Slot ("netex/x.zip") -> the path MOTIS reads it from, in the container.
        self._paths: dict[str, str] = {}
        self._left_out: dict[str, str] = {}  # slot -> reason (tried alone, no backup)
        self._trial_notes: list[str] = []
        self._trials: timetable_backup.Trials | None = None
        self._trial_keys: set[str] = set()

    def choose(self, files: list[Path], in_container: list[str]) -> None:
        self._paths = {
            f"{f.parent.name}/{f.name}": p for f, p in zip(files, in_container, strict=True)
        }
        try:
            pairs = timetable_backup.pairs_of(_session_providers(self._sid))
            state_dir = self._inbox_root / "_fetch_state"
            unreadable: dict[str, str] = {}
            for pair in pairs:
                structure = feed_fetch.load_state(state_dir, pair.primary_state).get("structure")
                if reason := timetable_backup.unreadable_reason(structure):
                    unreadable[pair.primary_slot] = reason
            self._choice = timetable_backup.choose(pairs, set(self._paths), unreadable)
        except Exception as exc:
            log.warning("MOTIS backups not chosen for %s (%s)", self._sid, type(exc).__name__)
            self._choice = timetable_backup.Choice(
                notes=[f"backups: not read ({type(exc).__name__}); every file is given to MOTIS"]
            )

    def try_alone(self, common_cmd: list[str]) -> None:
        """Try alone each small NeTEx file the build reads and has no verdict
        for. A refused one is replaced by its backup, or left out."""
        try:
            self._try_alone(common_cmd)
        except Exception as exc:
            log.warning("MOTIS trials failed for %s (%s)", self._sid, type(exc).__name__)
            self._trial_notes.append(f"netex trial: not run ({type(exc).__name__})")

    def _try_alone(self, common_cmd: list[str]) -> None:
        held = self._choice.held_slots
        run = _TrialRun(timetable_backup.Trials(self._motis_root))
        for slot, path in sorted(self._paths.items()):
            if slot.startswith("netex/") and slot not in held:
                verdict = self._verdict(run, common_cmd, path)
                if verdict is not None and not verdict.ok:
                    run.refused += 1
                    self._known_refused(slot, verdict.reason)
        self._trials, self._trial_keys = run.trials, run.keys
        run.trials.save(run.keys)
        self._trial_notes += run.notes()

    def _verdict(
        self, run: _TrialRun, common_cmd: list[str], path: str
    ) -> timetable_backup.Verdict | None:
        """What is known of the file MOTIS reads at `path`: the verdict kept
        for it, else a trial's when the file is small enough for one."""
        read = _motis_worker_path(path)
        key = timetable_backup.trial_key(_MOTIS_IMAGE, read)
        if key is None:
            return None
        run.keys.add(key)
        verdict = run.trials.get(key)
        # A large file is not tried alone; a refusal met during an earlier
        # import is known for it all the same.
        if verdict is not None or run.stopped or not timetable_backup.wants_trial(read):
            return verdict
        if time.monotonic() - run.started > timetable_backup.TRIAL_BUDGET_SECONDS:
            run.stopped = True
            return None
        verdict, run.stopped = self._trial(common_cmd, path)
        run.tried += 1
        if verdict is not None:
            run.trials.record(key, verdict)
        return verdict

    def _known_refused(self, slot: str, reason: str) -> None:
        """A file MOTIS refused, in a trial or in an earlier import: its
        backup is read in its place, or it is left out."""
        name = slot.rsplit("/", 1)[-1]
        if slot in self._choice.reserve:
            self._choice.replace(slot, f"MOTIS refused it: {reason}")
            return
        self._left_out[slot] = reason
        self._trial_notes.append(
            f"motis refused {name}: {reason}. Left out of this build, it has no backup"
        )

    def _trial(
        self, common_cmd: list[str], in_container: str
    ) -> tuple[timetable_backup.Verdict | None, bool]:
        """One file imported alone, without the map: `(verdict, stopped)`. No
        verdict when the run says nothing about the file; `stopped` when it
        was killed (a cancel: no more trials)."""
        folder = self._motis_root / timetable_backup.TRIAL_DIR / "run"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        in_container_folder = f"/graphs/motis/{self._sid}/{timetable_backup.TRIAL_DIR}/run"
        # `common_cmd` ends with the build's working directory: the trial's own here.
        if common_cmd[-2:-1] != ["-w"]:
            raise ValueError("the build command no longer ends with its working directory")
        base = [*common_cmd[:-1], in_container_folder, _MOTIS_IMAGE, _MOTIS_PROGRAM]
        try:
            # Constants and names from the filesystem, as the build's own commands.
            config = subprocess.run(  # noqa: S603
                [*base, "config", in_container], capture_output=True, text=True, check=False
            )
            if config.returncode != 0:
                return None, config.returncode in _TRIAL_STOPPED
            try:
                motis_timezones.set_default_timezones(
                    folder / motis_reuse.CONFIG_FILE, _motis_dataset_timezones(self._sid)
                )
            except Exception as exc:
                log.warning("MOTIS trial: time zone not written (%s)", type(exc).__name__)
            proc = subprocess.run(  # noqa: S603
                [*base, "import", "--data", in_container_folder],
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        if proc.returncode == 0:
            return timetable_backup.Verdict(ok=True), False
        message = _split_motis_error(proc.stdout or "")[1]
        refusal = motis_refused.refused_dataset(message)
        if refusal is not None:
            reason = refusal.reason
        elif message:
            reason = message
        elif proc.returncode in _TRIAL_CRASHED:
            reason = f"MOTIS crashed on it (exit {proc.returncode})"
        else:
            return None, proc.returncode in _TRIAL_STOPPED
        refused = timetable_backup.Verdict(ok=False, reason=timetable_backup.clip_reason(reason))
        return refused, False

    def hold_back(self, config_yml: Path) -> dict[str, motis_refused.Backup]:
        """Take out of config.yml the datasets this build does not read.
        Returns `{a dataset's path: the backup held for it}`."""
        try:
            not_read = [h.slot for h in self._choice.held] + list(self._left_out)
            paths = [self._paths[slot] for slot in not_read if slot in self._paths]
            blocks = motis_refused.take_out(config_yml, paths)
            reserve: dict[str, motis_refused.Backup] = {}
            for read, backup in self._choice.reserve.items():
                backup_path = self._paths.get(backup, "")
                if read in self._paths and backup_path in blocks:
                    reserve[self._paths[read]] = motis_refused.Backup(
                        backup_path, blocks[backup_path]
                    )
            return reserve
        except Exception as exc:
            log.warning("MOTIS backups not held back for %s (%s)", self._sid, type(exc).__name__)
            self._trial_notes.append(
                f"backups: config.yml not edited ({type(exc).__name__}); "
                "every file is given to MOTIS"
            )
            return {}

    def refused_in_import(self, refusal: motis_refused.Refusal) -> None:
        """MOTIS refused a NeTEx file during the import: kept like a trial's
        verdict, so the next build does not meet it again."""
        slot = next((s for s, p in self._paths.items() if p == refusal.path), "")
        if self._trials is None or not slot.startswith("netex/"):
            return
        key = timetable_backup.trial_key(_MOTIS_IMAGE, _motis_worker_path(refusal.path))
        if key is None:
            return
        self._trials.record(
            key,
            timetable_backup.Verdict(ok=False, reason=timetable_backup.clip_reason(refusal.reason)),
        )
        self._trial_keys.add(key)
        self._trials.save(self._trial_keys)

    def notes(self) -> list[str]:
        return self._trial_notes + self._choice.summary()


def _session_providers(session_id: str) -> list[dict[str, Any]]:
    """The session's providers, normalised. Raises on a database or config error."""
    with SessionLocal() as db:
        row = db.get(SessionRow, session_id)
        config = dict(row.config) if row is not None and row.config else {}
    return ingestion.normalize_providers(config)


def _motis_worker_path(in_container: str) -> Path:
    """Where the worker sees a file named as the MOTIS containers see it
    (`/inbox/…`, `/graphs/…`: `_motis_timetable_path`)."""
    volume, _, rel = in_container.lstrip("/").partition("/")
    return Path(str(settings.inbox_dir if volume == "inbox" else settings.graph_dir)) / rel


def _motis_reuse_earlier_build(
    staging: Path, motis_root: Path, build_map_key: str, timetables: list[Path]
) -> motis_reuse.Begun:
    """`motis_reuse.begin` for this build. Never fails it: on an error the
    import does everything again."""
    try:
        config_text = (staging / motis_reuse.CONFIG_FILE).read_text(encoding="utf-8")
        return motis_reuse.begin(
            staging,
            motis_root,
            map_key=build_map_key,
            inputs_key=motis_reuse.key_of_inputs(build_map_key, config_text, timetables),
        )
    except Exception as exc:
        log.exception("MOTIS: nothing taken from an earlier build")
        return motis_reuse.Begun(
            [f"motis: nothing taken from an earlier build ({type(exc).__name__})"], []
        )


def _motis_set_aside(staging: Path, motis_root: Path, left_out: list[str]) -> str | None:
    """`motis_reuse.set_aside` after a failed import; None (the folder is then
    deleted) on an error too."""
    try:
        return motis_reuse.set_aside(
            staging, motis_root, left_out=left_out, min_free_gb=settings.build_min_free_gb
        )
    except Exception:
        log.exception("MOTIS: the failed build's finished steps were not kept")
        return None


_NETEX_CACHE_DIR = "_netex"
_BUILD_DIR_RE = re.compile(r"^\d{8}-\d{6}$")


class _Summarised(Protocol):
    def summary(self) -> str: ...


@dataclass(frozen=True)
class _MotisCopy:
    """How the MOTIS build makes its copy of one timetable format."""

    cache_dir: str  # under graphs/motis/<sid>/, kept by the prune
    version: int  # part of the cache key: a new version redoes every copy
    make: Callable[[Path, Path], _Summarised | None]  # (src, dest) -> stats, or None for no copy
    label: str  # "netex" / "gtfs" in the build log's notes


# GTFS and NeTEx slots share a file name (`<id>.zip`): one cache folder each.
# The converters are looked up at each call (tests replace them).
_MOTIS_COPIES = {
    "netex": _MotisCopy(
        _NETEX_CACHE_DIR,
        netex_calendar.CONVERTER_VERSION,
        lambda src, dest: netex_calendar.convert_zip(src, dest),
        "netex",
    ),
    "gtfs": _MotisCopy(
        "_gtfs",
        gtfs_motis_clean.CLEANER_VERSION,
        # The session's inbox holds SNCF's times beside its gtfs/ folder, and
        # its netex/ folder says what MOTIS counts at a stop without a time.
        lambda src, dest: gtfs_motis_clean.clean_zip(
            src,
            dest,
            sncf_change_times.times_of(src.parent.parent),
            motis_config.change_minutes(src.parent.parent),
        ),
        "gtfs",
    ),
}


class _MotisImport:
    """One run of the import, called again after a refused feed was left out.

    In stages (one container per import task, app/motis_build.py: the job's
    log then says what each task cost and which one a failure stopped in), a
    later run starts at the stage that failed, and the result keeps the stages
    done before it, so their time and memory stay in the log."""

    def __init__(self, import_cmd: list[str], *, staged: bool, container_name: str | None):
        self._cmd = import_cmd
        self._staged = staged
        self._container_name = container_name
        self._done: list[motis_build.StageResult] = []
        self._stages: tuple[str, ...] = motis_build.STAGES

    def __call__(self) -> Any:
        if not self._staged:
            return subprocess.run(  # noqa: S603
                self._cmd, capture_output=True, text=True, check=False
            )
        result = motis_build.run_staged(
            self._cmd,
            run=_run_motis_stage,
            container_name=self._container_name,
            stages=self._stages,
        )
        failed = result.failed_stage
        finished = [s for s in result.stages if s.outcome != "failed"]
        result.stages = self._done + result.stages
        if failed in self._stages:
            self._done = self._done + finished
            self._stages = self._stages[self._stages.index(failed) :]
        return result


def _run_motis_stage(cmd: list[str], **kwargs: Any) -> Any:
    """`subprocess.run`, looked up at call time: the commands are the import's
    own (constants and names from the filesystem) and `docker stats` of the
    build's container."""
    return subprocess.run(cmd, **kwargs)  # noqa: S603


def _motis_staged_build(session_id: str) -> bool:
    """True when the session asks for its import one task per container
    (`ingestion.wants_staged_build`). Never fails the build: a database error
    gives the one-container import, the behaviour before."""
    try:
        with SessionLocal() as db:
            row = db.get(SessionRow, session_id)
            return row is not None and ingestion.wants_staged_build(row.config)
    except Exception as exc:
        log.warning("MOTIS staged build not read for %s (%s)", session_id, type(exc).__name__)
        return False


def _motis_import_settings(session_id: str) -> dict[str, bool]:
    """The session's own MOTIS settings (`motis_config.settings_of`). Never
    fails the build: a database error gives none, MOTIS's own choices."""
    try:
        with SessionLocal() as db:
            row = db.get(SessionRow, session_id)
            return motis_config.settings_of(row.config) if row is not None else {}
    except Exception as exc:
        log.warning("MOTIS settings not read for %s (%s)", session_id, type(exc).__name__)
        return {}


def _motis_dataset_timezones(session_id: str) -> dict[str, str]:
    """`{inbox file name: zone}` of the session's NeTEx providers with a
    country (`motis_timezones.dataset_timezones`), and `{"gtfs/<file>": zone}`
    of its GTFS ones (`gtfs_dataset_timezones`). Never fails the build: a
    database or config error gives none, the behaviour before."""
    try:
        with SessionLocal() as db:
            row = db.get(SessionRow, session_id)
            config = dict(row.config) if row is not None and row.config else {}
        providers = ingestion.normalize_providers(config)
        return {
            **motis_timezones.dataset_timezones(providers),
            **motis_timezones.gtfs_dataset_timezones(providers),
        }
    except Exception as exc:
        log.warning("MOTIS dataset time zones not read for %s (%s)", session_id, type(exc).__name__)
        return {}


def _motis_timetable_files(inbox_root: Path) -> list[Path]:
    """The timetable files a MOTIS build reads: every `*.zip` of the
    session's `gtfs/` and `netex/` subdirs.

    MOTIS auto-detects timetable format by file content — its README
    explicitly lists GTFS + NeTEx as supported static timetables. VIATOR
    places GTFS zips in `inbox/<sid>/gtfs/` and NeTEx zips in
    `inbox/<sid>/netex/` (`ingestion.staged_slot_for_format`); we feed both
    directories into `motis config` and let MOTIS decide what each file is.
    Sorted independently then concatenated so the ordering across rebuilds
    stays deterministic. A provider's file of a format it no longer uses is
    renamed `*.zip.orphaned` at the save or refresh (`app/inbox_sweep.py`,
    issue #381), so the glob never reads it.
    """
    gtfs_dir = inbox_root / "gtfs"
    netex_dir = inbox_root / "netex"
    return (sorted(gtfs_dir.glob("*.zip")) if gtfs_dir.is_dir() else []) + (
        sorted(netex_dir.glob("*.zip")) if netex_dir.is_dir() else []
    )


def _motis_timetable_path(sid: str, f: Path, motis_root: Path, notes: list[str]) -> str:
    """In-container path MOTIS reads `f` from: the inbox file itself, or a
    copy MOTIS can read, kept in `graphs/motis/<sid>/_netex/` or `_gtfs/`
    under the same file name (MOTIS names the dataset after it): a NeTEx zip
    with its calendar rewritten and its files repaired (app/netex_calendar.py),
    a GTFS zip with its padded fields trimmed (app/gtfs_motis_clean.py). The
    copy is redone only when the source changes. Whichever of the two MOTIS
    would read, a zip whose index MOTIS's zip reader refuses goes through one
    more copy (`_motis_zip_index_copy`)."""
    read = _motis_converted_copy(f, motis_root, notes) or f
    read = _motis_zip_index_copy(read, f, motis_root, notes)
    if read == f:
        return f"/inbox/{sid}/{f.parent.name}/{f.name}"
    rel = read.relative_to(Path(str(settings.graph_dir)))
    return f"/graphs/{rel.as_posix()}"


def _motis_converted_copy(f: Path, motis_root: Path, notes: list[str]) -> Path | None:
    """The copy of `f` its format's converter makes for MOTIS (`_MOTIS_COPIES`),
    None when it makes none or fails (MOTIS then reads the published file)."""
    copy = _MOTIS_COPIES.get(f.parent.name)
    if copy is None:
        return None
    cache = motis_root / copy.cache_dir
    dest = cache / f.name
    marker = cache / f"{f.name}.source"
    try:
        st = f.stat()
        key = f"{copy.version}:{st.st_size}:{st.st_mtime_ns}"
        # A GTFS copy depends on what MOTIS counts at a stop without a time.
        minutes = motis_config.change_minutes(f.parent.parent)
        if copy.label == "gtfs" and minutes != gtfs_change_times.ENGINE_DEFAULT_MINUTES:
            key += f":default={minutes}"
        # A copy that depends on SNCF's times says so: a new file of theirs redoes it.
        sncf_key = f"{key}:sncf={sncf_change_times.fingerprint(f.parent.parent)}"
        cache.mkdir(parents=True, exist_ok=True)
        cached = marker.read_text(encoding="utf-8") if marker.exists() else None
        if cached is None or cached.split("\n", 1)[0] not in (key, sncf_key):
            dest.unlink(missing_ok=True)
            stats = copy.make(f, dest)
            summary = stats.summary() if stats is not None else ""
            if getattr(stats, "asks_sncf", False):
                key = sncf_key
            marker.write_text(f"{key}\n{summary}", encoding="utf-8")
            cached = marker.read_text(encoding="utf-8")
    except Exception:
        # Never fail the build over this: MOTIS reads the published file.
        log.exception("%s copy for MOTIS failed for %s; using the original", copy.label, f.name)
        notes.append(f"{copy.label} for MOTIS: {f.name} not rewritten (failed), original used")
        return None
    if not dest.exists():
        return None
    summary = cached.split("\n", 1)[1] if "\n" in cached else ""
    notes.append(f"{copy.label} for MOTIS: {f.name} rewritten ({summary})")
    return dest


# The copies of `_motis_zip_index_copy`, under graphs/motis/<sid>/, kept by the
# prune. One folder per inbox subdir, named like it (`_zipindex/netex/db.zip`):
# GTFS and NeTEx slots share file names, and `motis_timezones` knows a NeTEx
# dataset by the folder its file is in.
_ZIP_INDEX_CACHE_DIR = "_zipindex"


def _motis_zip_index_copy(read: Path, f: Path, motis_root: Path, notes: list[str]) -> Path:
    """`read`, or a copy of it whose central directory MOTIS's zip reader can
    open (app/zip_offsets.py: DB's 2.09 GiB export of 16 Dec 2026 gave its
    members' positions past 2 GiB as ZIP64 placeholders, and every eu19 rebuild
    ended `unable to open zip`). `f` is the inbox file `read` stands for. The
    copy is redone only when `read` changes; a zip that needs none removes the
    copy made for an earlier version. Never fails the build: on any error
    MOTIS reads `read` and says what it makes of it."""
    cache = motis_root / _ZIP_INDEX_CACHE_DIR / f.parent.name
    dest = cache / f.name
    marker = cache / f"{f.name}.source"
    try:
        problem = zip_offsets.index_problem(read)
    except (OSError, ValueError):
        return read
    if problem is None:
        dest.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        return read
    if not problem.fixable:
        notes.append(
            f"zip for MOTIS: {f.name} not copied: some of its file positions are past "
            "4 GiB, which MOTIS's zip reader cannot read"
        )
        return read
    try:
        st = read.stat()
        key = f"{zip_offsets.REWRITER_VERSION}:{read}:{st.st_size}:{st.st_mtime_ns}"
        cached = marker.read_text(encoding="utf-8") if marker.exists() else None
        if cached is None or cached.split("\n", 1)[0] != key or not dest.exists():
            marker.unlink(missing_ok=True)
            dest.unlink(missing_ok=True)
            if zip_offsets.write_readable_copy(read, dest) is None:
                return read
            marker.write_text(f"{key}\n{read}", encoding="utf-8")
    except Exception:
        log.exception("zip index copy for MOTIS failed for %s", f.name)
        notes.append(f"zip for MOTIS: {f.name} not copied (failed): MOTIS may not open it")
        return read
    notes.append(
        f"zip for MOTIS: {f.name} copied with an index MOTIS can open ({problem.summary()})"
    )
    return dest


def _prune_old_motis_imports(sid: str, keep: int) -> None:
    base = Path(str(settings.graph_dir)) / "motis" / sid
    if not base.is_dir():
        return
    # Build folders only: `current` and the `_netex` conversion cache stay.
    snapshots = sorted(
        (p for p in base.iterdir() if p.is_dir() and _BUILD_DIR_RE.match(p.name)),
        reverse=True,
    )
    for old in snapshots[keep:]:
        shutil.rmtree(old, ignore_errors=True)


def _prune_old_graphs(sid: str, keep: int) -> None:
    base = Path(str(settings.graph_dir)) / sid
    if not base.is_dir():
        return
    snapshots = sorted(
        (p for p in base.iterdir() if p.is_dir() and p.name != "current"),
        reverse=True,
    )
    for old in snapshots[keep:]:
        shutil.rmtree(old, ignore_errors=True)


if __name__ == "__main__":
    main()
