"""Pin the DSP TCK validation gate against Eclipse's zero-exit-on-failure launcher."""

import asyncio
import hashlib
import os
import runpy
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import REPO_ROOT
from starlette.testclient import TestClient

ROOT = REPO_ROOT


def _properties(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line and not line.startswith("#"))


def test_tck_external_connector_configuration() -> None:
    """Supply all launcher-required URLs so provider tests can actually start."""
    properties = _properties(ROOT / "tck.properties")
    assert properties["dataspacetck.dsp.local.connector"] == "false"
    for suffix in (
        "agent.id",
        "http.url",
        "http.base.url",
        "negotiation.initiate.url",
        "transfer.initiate.url",
    ):
        assert properties[f"dataspacetck.dsp.connector.{suffix}"]
    assert properties["CAT_01_01_DATASETID"] == properties["CAT_01_02_DATASETID"]
    assert properties["CAT_01_03_DATASETID"] != properties["CAT_01_01_DATASETID"]


@pytest.mark.parametrize(
    ("report", "selected", "success"),
    [
        ("Passed tests: 12\nFailed tests: 0\nAll tests passed\nTest run complete", 12, True),
        ("\x1b[32mPassed tests: 12\x1b[0m\nFailed tests: 0\nAll tests passed\nTest run complete", 12, True),
        ("Passed tests: 11\nFailed tests: 0\nAll tests passed\nTest run complete", 12, False),
        ("Passed tests: 13\nFailed tests: 0\nAll tests passed\nTest run complete", 12, False),
        ("Passed tests: 12\nFailed tests: 1\nFailures:\nTest run complete", 12, False),
        ("Passed tests: 0\nFailed tests: 0\nAll tests passed\nTest run complete", 0, False),
        ("Passed tests: 12\nFailed tests: 0\nAll tests passed", 12, False),
        ("Passed tests: 12\nFailed tests: 0\nFailures:\nTest run complete", 12, False),
        ("Passed tests: 12\nFailed tests: 0\nPassed tests: 1\nAll tests passed\nTest run complete", 12, False),
        ("Test run complete", 12, False),
        ("", 12, False),
    ],
)
def test_tck_report_exit_status(tmp_path: Path, report: str, selected: int, success: bool) -> None:
    """A validator exit code of zero alone cannot pass the TCK gate, nor a miscounted summary."""
    log = tmp_path / "validator.log"
    log.write_text(report, encoding="utf-8")
    checker = ROOT / "tools" / "check_tck_report.py"
    result = subprocess.run(
        [sys.executable, str(checker), str(log), str(selected)], capture_output=True, text=True, check=False
    )
    assert (result.returncode == 0) is success
    # The selected count is mandatory.
    result = subprocess.run([sys.executable, str(checker), str(log)], capture_output=True, text=True, check=False)
    assert result.returncode != 0


SELECTED = sum(
    1
    for line in (ROOT / "tools" / "tck" / "scenarios.txt").read_text().splitlines()
    if line and not line.startswith("#")
)


@pytest.mark.parametrize(
    ("runner", "pull_status", "run_status", "passed", "failed", "jar", "success"),
    [
        ("docker", 0, 0, SELECTED, 0, "pinned", True),
        ("docker", 0, 0, SELECTED, 1, "pinned", False),
        ("docker", 0, 0, SELECTED - 1, 0, "pinned", False),
        ("docker", 0, 7, SELECTED, 0, "pinned", False),
        ("docker", 7, 0, SELECTED, 0, "pinned", False),
        ("local", 0, 0, SELECTED, 0, "pinned", True),
        ("local", 0, 0, SELECTED, 1, "pinned", False),
        ("local", 0, 0, SELECTED - 1, 0, "pinned", False),
        ("local", 0, 7, SELECTED, 0, "pinned", False),
        ("local", 0, 0, SELECTED, 0, "other", False),
        ("local", 0, 0, SELECTED, 0, "tagged", False),
    ],
)
def test_validate_target(
    tmp_path: Path, runner: str, pull_status: int, run_status: int, passed: int, failed: int, jar: str, success: bool
) -> None:
    """Exercise shell failure propagation, runtime pinning and cleanup without a container daemon or JVM."""
    commands = tmp_path / "commands.log"
    report = f"printf 'Passed tests: {passed}\\nFailed tests: {failed}\\nAll tests passed\\nTest run complete\\n'"
    scripts = {
        "docker": (
            '#!/bin/sh\necho "$1" >> "$COMMAND_LOG"\n'
            'case "$1" in\n'
            f"pull) exit {pull_status};;\n"
            'image) echo "test-digest";;\n'
            f"run) {report}; exit {run_status};;\n"
            "esac\n"
        ),
        "java": (
            '#!/bin/sh\nif [ "$1" = -version ]; then exit 0; fi\n'
            f'echo java >> "$COMMAND_LOG"\n{report}\nexit {run_status}\n'
        ),
        "curl": "#!/bin/sh\nexit 0\n",
        "server-python": (
            '#!/bin/sh\nif [ "$1" = -c ]; then exit 0; fi\n'
            'if [ "$1" = tools/tck/server.py ]; then exec sleep 300; fi\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        ),
        "openssl": "#!/bin/sh\nexit 0\n",
        "keytool": "#!/bin/sh\nexit 0\n",
        "javac": "#!/bin/sh\nexit 0\n",
    }
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "tls.p12").touch()
    runtime = tmp_path / "tck-runtime.jar"
    runtime.write_bytes(b"stub runtime")
    digest = hashlib.sha256(b"stub runtime" if jar == "pinned" else b"another runtime").hexdigest()
    for name, content in scripts.items():
        script = tmp_path / name
        script.write_text(content, encoding="utf-8")
        script.chmod(0o755)
    arguments = [
        "make",
        "validate",
        f"PYTHON={tmp_path / 'server-python'}",
        f"TCK_LOG_DIR={tmp_path / 'logs'}",
        f"TCK_RUNNER={runner}",
        f"TCK_RUNTIME_SHA256={digest}",
    ]
    if jar == "tagged":
        # A tag beside the digest is refused before anything is fetched.
        arguments.append("TCK_IMAGE=example.org:5000/tck/runtime:latest@sha256:" + "0" * 64)
    else:
        arguments.append(f"TCK_RUNTIME_JAR={runtime}")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("TCK_")}
    result = subprocess.run(
        arguments,
        cwd=ROOT,
        env={**environment, "PATH": f"{tmp_path}:{os.environ['PATH']}", "COMMAND_LOG": str(commands)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    calls = commands.read_text(encoding="utf-8").splitlines() if commands.exists() else []
    if runner == "docker":
        assert calls[-1] == "rm"
        assert ("run" in calls) is (pull_status == 0)
    else:
        # An unpinned runtime or image never reaches the JVM.
        assert calls == (["java"] if jar == "pinned" else [])
    if jar == "other":
        assert "is not the pinned TCK runtime" in result.stderr
    if jar == "tagged":
        assert "without a tag" in result.stderr


def test_tck_fixtures_and_scenario_controls(tmp_path: Path) -> None:
    """Transfer scenarios receive real finalized state and controlled start timing."""
    harness = runpy.run_path(str(ROOT / "tools" / "tck" / "server.py"))
    app = asyncio.run(harness["prepare_app"](tmp_path))
    properties = _properties(tmp_path / "tck.properties")
    scenarios = harness["SCENARIOS"]
    assert len(set(scenarios)) == len(scenarios) == 18
    assert not any("_C:" in scenario for scenario in scenarios)
    # The scenarios that inspect REQUESTED before a provider callback hold automatic progression.
    assert harness["HELD_REQUESTS"] == {"CN:02-02", "TP:02-05", "TP:03-01", "TP:03-02"}
    for scenario in scenarios:
        key = scenario.replace(":", "_").replace("-", "_")
        if scenario.startswith("CN:"):
            assert properties[f"{key}_OFFERID"] == properties[f"{key}_DATASETID"] + "#offer"
        if scenario.startswith("TP:"):
            assert properties[f"{key}_AGREEMENTID"].startswith("urn:uuid:")
    # The TCK presents one session token, which negotiated the fixture agreement; only a
    # redacted copy of the generated configuration is published as a workflow artifact.
    authorization = properties["dataspacetck.dsp.connector.http.headers.authorization"]
    assert authorization.startswith("Bearer ")
    assert authorization != "Bearer <redacted>"
    redacted = (tmp_path / "tck.properties.redacted").read_text()
    assert authorization not in redacted
    assert redacted == (tmp_path / "tck.properties").read_text().replace(authorization, "Bearer <redacted>")
    headers = {"Authorization": authorization}
    with TestClient(app) as client:
        assert client.post("/_tck/scenario/CN_C:01-01").status_code == 404
        assert client.get("/_tck/scenario/TP:03-01").status_code == 404
        assert client.post("/_tck/scenario/TP:03-01").status_code == 204
        version = client.get("/dsp/.well-known/dspace-version")
        assert version.status_code == 200, version.text
        assert client.post("/dsp/session").status_code == 200
        message = {
            "@context": [harness["DSP_CONTEXT"]],
            "@type": "TransferRequestMessage",
            "consumerPid": "fixture-check",
            "agreementId": properties["TP_03_01_AGREEMENTID"],
            "format": properties["TP_03_01_FORMAT"],
            "callbackAddress": harness["CALLBACK"],
        }
        assert client.post("/dsp/2025-1/transfers/request", json=message).status_code == 401
        response = client.post("/dsp/2025-1/transfers/request", json=message, headers=headers)
        assert response.status_code == 201, response.text
        assert response.json()["state"] == "REQUESTED"
        message["consumerPid"] = "invalid-callback"
        message["callbackAddress"] = "http://localhost:8083"
        assert client.post("/dsp/2025-1/transfers/request", json=message, headers=headers).status_code == 400

    # The control route belongs to the fixture wrapper only, never to the provider application.
    async def refuse(_url: str, _document: object) -> int:
        raise AssertionError("no callback expected")

    provider_app, _ = harness["create_app"](tmp_path, harness["AnonymousSessions"](), refuse)
    with TestClient(provider_app) as client:
        assert client.post("/_tck/scenario/TP:03-01").status_code == 404
