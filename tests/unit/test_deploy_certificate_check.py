"""The deploy's last step (.github/workflows/deploy.yml): a certificate browsers refuse
fails the job, one that is about to end gives a warning.

29 Dec 2026: the certificate had ended that morning and the deploy still said OK."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "deploy.yml"

# The network replaced: curl's verdict and the certificate the server shows.
_FAKES = """
curl() { [ -z "$REFUSED" ] || { echo "$REFUSED" >&2; return 60; }; }
openssl() { if [ "$1" = s_client ]; then cat "$CERT"; else command openssl "$@"; fi; }
"""


def _step() -> dict:
    steps = yaml.safe_load(DEPLOY.read_text(encoding="utf-8"))["jobs"]["deploy"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Certificate check") > names.index("Public-side post-deploy smoke")
    return steps[names.index("Certificate check")]


def _run(tmp_path: Path, days_left: int, refused: str = "") -> subprocess.CompletedProcess[str]:
    if sys.platform == "win32" or not (shutil.which("bash") and shutil.which("openssl")):
        pytest.skip("needs bash and openssl")
    cert = tmp_path / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-subj",
            "/CN=viator.test",
            "-days",
            str(days_left),
            "-keyout",
            str(tmp_path / "key.pem"),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    step = _step()
    env = {"VIATOR_HOST": "viator.test", "WARN_DAYS": str(step["env"]["WARN_DAYS"])}
    return subprocess.run(
        ["bash", "-e", "-c", _FAKES + step["run"]],
        env={**os.environ, **env, "CERT": str(cert), "REFUSED": refused},
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_certificate_with_time_left_passes(tmp_path: Path) -> None:
    done = _run(tmp_path, 60)
    assert done.returncode == 0
    assert done.stdout.startswith("Certificate valid until ")
    assert "::" not in done.stdout


def test_a_certificate_near_its_end_warns_and_passes(tmp_path: Path) -> None:
    done = _run(tmp_path, 10)
    assert done.returncode == 0
    assert done.stdout.startswith("::warning::The certificate ends on ")


def test_a_refused_certificate_fails_the_job(tmp_path: Path) -> None:
    done = _run(tmp_path, 60, refused="curl: (60) SSL certificate problem: certificate has expired")
    assert done.returncode == 1
    assert done.stdout.startswith("::error::The new version is live")
    assert "certificate has expired" in done.stdout
