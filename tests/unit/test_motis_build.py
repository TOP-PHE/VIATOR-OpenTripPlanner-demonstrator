"""A MOTIS import run one task per container (app/motis_build.py)."""

from __future__ import annotations

from typing import Any

import pytest

from app import ingestion, motis_build, session_config

_IMPORT = ["docker", "run", "--rm", "img", "/motis", "import", "--data", "/graphs/x"]
_REFUSAL = (
    "unable to import: task {} not found or disabled\nconfig:\nosm: /inbox/x/osm/osm.pbf\n"
    "timetable:\n  datasets: …\n"
)


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _Docker:
    """A fake `docker`: an answer per stage (by its --filter, "remaining" for
    none), and what `docker stats` says each time it is asked."""

    def __init__(self, answers: dict[str, _Proc] | None = None, stats: list[str] | None = None):
        self.answers = answers or {}
        self.stats = list(stats or [])
        self.imports: list[list[str]] = []
        self.stats_calls = 0

    def __call__(self, cmd: list[str], **_kwargs: Any) -> _Proc:
        if "stats" in cmd:
            self.stats_calls += 1
            return _Proc(stdout=self.stats.pop(0) if self.stats else "")
        self.imports.append(list(cmd))
        stage = cmd[cmd.index("--filter") + 1] if "--filter" in cmd else motis_build.REMAINING
        return self.answers.get(stage, _Proc(stdout=f"running tasks: [{stage}]\n"))


def _clock(step: float = 60.0):
    now = [0.0]

    def tick() -> float:
        now[0] += step
        return now[0]

    return tick


def test_each_stage_is_one_import_with_its_filter_then_one_without() -> None:
    docker = _Docker()
    result = motis_build.run_staged(_IMPORT, run=docker)
    assert docker.imports == [
        *[[*_IMPORT, "--filter", stage] for stage in motis_build.STAGES],
        _IMPORT,
    ]
    assert result.returncode == 0
    assert result.failed_stage is None
    assert [s.name for s in result.stages] == [*motis_build.STAGES, motis_build.REMAINING]
    assert {s.outcome for s in result.stages} == {"done"}


def test_the_stages_respect_motis_dependencies() -> None:
    """MOTIS 2.11.2, src/import.cc: a stage listed before one it depends on
    would make that container run two tasks."""
    needs = {
        "tbd": {"tt"},
        "matches": {"tt", "osr"},
        "osr_footpath": {"tt", "osr", "matches"},
        "adr_extend": {"adr", "tt"},
        "route_shapes": {"tt", "osr"},
    }
    order = list(motis_build.STAGES)
    for stage, before in needs.items():
        assert all(order.index(dep) < order.index(stage) for dep in before), stage
    assert "tiles" not in order


def test_a_stage_the_configuration_does_not_enable_is_passed_over() -> None:
    docker = _Docker(
        {"tbd": _Proc(1, _REFUSAL.format("tbd")), "adr": _Proc(1, _REFUSAL.format("adr"))}
    )
    result = motis_build.run_staged(_IMPORT, run=docker)
    assert result.returncode == 0
    assert result.failed_stage is None
    outcomes = {s.name: s.outcome for s in result.stages}
    assert outcomes["tbd"] == "not enabled"
    assert outcomes["adr"] == "not enabled"
    assert outcomes["tt"] == "done"
    # Every other stage still ran, and the refusals' configuration dumps are not kept.
    assert len(docker.imports) == len(motis_build.STAGES) + 1
    assert "not found or disabled" not in result.stdout
    assert "config:" not in result.stdout
    assert "motis stage tbd: not in this configuration" in result.lines()


def test_a_stage_an_earlier_build_finished_says_so() -> None:
    """MOTIS lists the tasks left to run: none when it finds the stage done."""
    docker = _Docker({"osr": _Proc(stdout="running tasks: []\n")})
    result = motis_build.run_staged(_IMPORT, run=docker)
    assert result.returncode == 0
    assert [s.name for s in result.stages if s.outcome == "already done"] == ["osr"]
    assert "motis stage osr: already done, not run again" in result.lines()


def test_the_closing_import_is_never_said_already_done() -> None:
    """It has nothing left to run in every good build."""
    docker = _Docker({motis_build.REMAINING: _Proc(stdout="running tasks: []\n")})
    result = motis_build.run_staged(_IMPORT, run=docker)
    assert {s.outcome for s in result.stages} == {"done"}


def test_a_failed_stage_stops_the_build_and_is_named() -> None:
    docker = _Docker({"tt": _Proc(137, "tt 92% | sbb: Parse Files\n", "killed")})
    result = motis_build.run_staged(_IMPORT, run=docker, clock=_clock())
    assert [cmd[-1] for cmd in docker.imports] == ["osr", "tt"]
    assert result.returncode == 137
    assert result.stderr == "killed"
    assert result.failed_stage == "tt"
    # The failed container's output comes last.
    assert result.stdout.endswith("--- motis import, stage tt ---\ntt 92% | sbb: Parse Files\n")
    lines = result.lines()
    assert "motis stage osr: done in 1 min 00 s" in lines
    assert "motis stage tt: failed in 1 min 00 s (exit 137)" in lines
    assert lines[-1] == "motis import stopped in stage tt"


def test_an_error_of_motis_in_a_stage_is_a_failure_not_a_disabled_task() -> None:
    out = "unable to import: unable to open zip at /inbox/x/netex/db.zip, error=0\nconfig:\n…\n"
    result = motis_build.run_staged(_IMPORT, run=_Docker({"tt": _Proc(1, out)}))
    assert result.failed_stage == "tt"
    assert result.returncode == 1
    assert "unable to open zip" in result.stdout


def test_a_refusal_of_the_closing_import_is_a_failure() -> None:
    docker = _Docker({motis_build.REMAINING: _Proc(1, _REFUSAL.format("x"))})
    result = motis_build.run_staged(_IMPORT, run=docker)
    assert result.failed_stage == motis_build.REMAINING
    assert result.returncode == 1


def test_the_most_memory_seen_is_reported_per_stage_and_overall() -> None:
    docker = _Docker(stats=["1.5GiB / 47GiB\n", "12.25GiB / 47GiB\n", "800MiB / 47GiB\n"])
    watch = motis_build.MemoryWatch(docker, "viator-build-1")
    for _ in range(3):
        watch.sample()
    assert watch.peak == int(12.25 * 2**30)

    stage = motis_build.StageResult("tt", "done", 3725.0, peak_bytes=watch.peak)
    small = motis_build.StageResult("osr", "done", 42.0, peak_bytes=800 * 2**20)
    result = motis_build.StagedImport(stages=[small, stage])
    assert result.lines() == [
        "motis stage osr: done in 42 s, most memory held 800 MiB",
        "motis stage tt: done in 1 h 02 min, most memory held 12.2 GiB",
        "motis stages: 1 h 02 min in all, most memory held 12.2 GiB",
    ]


def test_memory_is_not_asked_without_a_container_name() -> None:
    docker = _Docker()
    result = motis_build.run_staged(_IMPORT, run=docker, stages=("tt",), sample_every=0.001)
    assert docker.stats_calls == 0
    assert all(s.peak_bytes is None for s in result.stages)
    assert result.lines()[-1].startswith("motis stages: ")
    assert "memory" not in result.lines()[-1]


def test_a_failing_docker_stats_never_reaches_the_build() -> None:
    def run(cmd: list[str], **_kwargs: Any) -> _Proc:
        if "stats" in cmd:
            raise OSError("docker gone")
        return _Proc()

    watch = motis_build.MemoryWatch(run, "viator-build-1")
    watch.sample()
    assert watch.peak is None

    refused = motis_build.MemoryWatch(lambda *_a, **_k: _Proc(1, "12GiB / 47GiB"), "c")
    refused.sample()
    assert refused.peak is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12.3GiB / 47GiB", int(12.3 * 2**30)),
        ("512MiB / 47GiB", 512 * 2**20),
        ("900kB / 2GB", 900 * 2**10),
        ("0B / 0B", 0),
        ("", None),
        ("-- / --", None),
        ("abc", None),
    ],
)
def test_docker_stats_memory_column(text: str, expected: int | None) -> None:
    assert motis_build.parse_memory_usage(text) == expected


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("unable to import: task tbd not found or disabled\nconfig:\n", True),
        ("unable to import: unable to open zip", False),
        ("", False),
        (None, False),
    ],
)
def test_disabled_task_message(stdout: str | None, expected: bool) -> None:
    assert motis_build.is_disabled(stdout) is expected


def test_the_session_option_is_a_literal_true() -> None:
    assert ingestion.wants_staged_build({"motis_staged_build": True}) is True
    for config in ({}, {"motis_staged_build": "true"}, {"motis_staged_build": 1}, None, []):
        assert ingestion.wants_staged_build(config) is False


def test_the_session_option_is_checked_when_a_config_is_saved() -> None:
    session_config.validate_settings({"motis_staged_build": True})
    with pytest.raises(ValueError, match="motis_staged_build must be true or false"):
        session_config.validate_settings({"motis_staged_build": "yes"})
