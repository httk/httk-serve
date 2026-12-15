"""``httk serve STORE -w WORKSPACE --run SELECTOR`` and the automatic serving of a workspace's files."""

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import uvicorn
from httk.core import FileEntry, FileRecord, Run
from httk.core.cli import CLIContext, main
from httk.store import EntryIdScheme, SqliteStore
from httk.workflow import Workspace
from starlette.testclient import TestClient

from httk.serve.cli import command

_MANIFEST = """[workflow]
name = "tests.serve"

[workflow.runner]
entry = "run"
steps = ["start"]

[workflow.inputs.structure]
destination = "POSCAR"
entry_type = "structures"

[workflow.postprocess.report]
file = "report.sh"
outputs = ["report.txt"]
"""
_RUNNER = "from httk.workflow import Runner\nrun = Runner('tests.serve')\n\n\n@run.step\ndef start(a):\n    a.succeed()\n\n\nraise SystemExit(run.main())\n"
_POSCAR = "silicon\n1.0\n2.0 0.0 0.0\n0.0 2.0 0.0\n0.0 0.0 2.0\nSi\n2\nDirect\n0 0 0\n0.5 0.5 0.5\n"


def _httk(*argv: str) -> None:
    assert main(list(argv)) == 0, argv


@pytest.fixture(scope="module")
def collected(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """Run one job tagged ``silicon`` in workspace ``servetest`` and collect it with its ``report`` postprocess."""

    base = tmp_path_factory.mktemp("serve-workspace")
    package = base / "package"
    (package / "scripts").mkdir(parents=True)
    (package / "httk_workflow.toml").write_text(_MANIFEST, encoding="utf-8")
    (package / "run").write_text(f"#!{sys.executable}\n{_RUNNER}", encoding="utf-8")
    (package / "report.sh").write_text("#!/bin/sh\nprintf 'report bytes' > report.txt\n", encoding="utf-8")
    for name in ("run", "report.sh"):
        (package / name).chmod(0o755)
    (base / "POSCAR").write_text(_POSCAR, encoding="utf-8")
    store = base / "results.sqlite"
    with pytest.MonkeyPatch.context() as monkeypatch:
        for variable in ("HOME", "HTTK_CONFIG_HOME", "HTTK_DATA_HOME"):
            (base / variable).mkdir()
            monkeypatch.setenv(variable, str(base / variable))
        monkeypatch.chdir(base)
        _httk("workspace", "init", "--name", "servetest", "ws")
        monkeypatch.chdir(base / "ws")
        _httk("job", "new", str(package), "--install", "--input", "structure=../POSCAR", "--tag", "silicon")
        _httk("run")
        # A workflow installed only into the workspace collects its jobs with --allow-job-collector.
        argv = ["--into", str(store), "--id-base", "t", "--no-id-ledger", "--allow-job-collector"]
        _httk("collect", "--postprocess", "report", *argv)
        monkeypatch.chdir(base)
        with SqliteStore(store) as opened:
            search = opened.searcher(only_latest=True)
            run = search.variable(Run)
            rows = search.results(id=run.id, source_id=run.source_id)
            (run_id,) = [row.id for row in rows if ":postprocess:" not in row.source_id]
            search = opened.searcher()
            file = search.variable(FileRecord)
            search.add(file.name == "report.txt")
            (report,) = [row.url for row in search.results(url=file.url)]
        yield {"base": base, "root": base / "ws", "store": str(store), "run_id": run_id, "report": report}


def _serve(argv: list[str], cwd: Path) -> int:
    return command(argv, CLIContext("httk", cwd))


def test_run_prints_the_entry_page_of_the_stored_run(
    collected: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    store, root = collected["store"], collected["root"]
    expected = f"/entry?type=_httk_runs&id={collected['run_id']}"
    for argv, cwd in (
        ([store, "--check", "--run", "silicon", "-w", str(root)], collected["base"]),
        ([store, "--check", "--run", "silicon"], root),
    ):
        assert _serve(argv, cwd) == 0
        (line,) = [line for line in capsys.readouterr().out.splitlines() if line.startswith("Run ")]
        assert line.startswith("Run silicon--") and line.endswith(f": {expected}")

    assert _serve([store, "--no-site", "--check", "--run", "silicon"], root) == 0
    assert capsys.readouterr().out.splitlines()[-1].endswith(f": /v1/_httk_runs/{collected['run_id']}")


def test_check_run_urls_honour_the_public_url_and_root_path(
    collected: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    store, root = collected["store"], collected["root"]
    expected = f"/entry?type=_httk_runs&id={collected['run_id']}"
    for option, base in (
        (["--public-url", "https://db.example/x/"], "https://db.example/x"),
        (["--root-path", "/db"], "/db"),
    ):
        assert _serve([store, "--check", "--run", "silicon", *option], root) == 0
        assert capsys.readouterr().out.splitlines()[-1].endswith(f": {base}{expected}")


def test_workspace_files_are_served_from_inside_the_workspace(
    collected: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = collected["run_id"]
    run_path = f"/optimade/v1/_httk_runs/{quote(run_id, safe='')}"
    responses: list[dict[str, Any]] = []

    def run(app: Any, **_options: Any) -> None:
        client = TestClient(app)
        responses.append({path: client.get(path) for path in ("/" + collected["report"], run_path)})

    monkeypatch.setattr(uvicorn, "run", run)
    assert collected["report"].startswith("data/servetest/postprocess/")
    store, root = collected["store"], collected["root"]
    assert _serve([store, "--port", "9000", "--run", "silicon"], root) == 0
    served = responses.pop()
    report = served["/" + collected["report"]]
    assert (report.status_code, report.content) == (200, b"report bytes")
    # The printed id is one the served API accepts.
    assert served[run_path].status_code == 200 and served[run_path].json()["data"]["id"] == run_id
    out = capsys.readouterr().out
    assert f"Files: workspace servetest ({root})\n" in out
    assert "\nRun silicon--" in out and f"http://127.0.0.1:9000/entry?type=_httk_runs&id={run_id}\n" in out

    # An explicit --data-url or --data-path wins: no files of the workspace are added.
    elsewhere = root.parent / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    for option in (["--data-url", "https://files.example"], ["--data-path", f"other={elsewhere}"]):
        assert _serve([store, *option], root) == 0
        assert responses.pop()["/" + collected["report"]].status_code == 404
        captured = capsys.readouterr()
        assert "Files:" not in captured.out and "not serving" not in captured.err


def test_a_store_without_the_workspace_files_serves_none(
    collected: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other.sqlite"
    with SqliteStore(other, entry_records={FileEntry: FileRecord}, entry_ids=EntryIdScheme("httk.test", "1")) as store:
        store.save(FileRecord(url="data/elsewhere/out.txt", name="out.txt", size=4, sha256="a" * 64))
    assert _serve([str(other), "--check"], collected["root"]) == 0
    expected = "httk serve: warning: no stored files of workspace servetest; not serving its files\n"
    assert expected in capsys.readouterr().err

    # Without a stored run, --run fails before serving.
    assert _serve([str(other), "--check", "--run", "silicon"], collected["root"]) == 2
    assert f"has no run in {other}; collect it first with `httk collect --into {other}" in capsys.readouterr().err


def test_a_same_named_workspace_is_not_served_in_its_place(
    collected: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Unregistered, so its data name is its directory name, as the collected one's registered name.
    impostor = Workspace.initialize(tmp_path / "servetest")
    assert impostor.workspace_id != Workspace(collected["root"]).workspace_id
    assert _serve([collected["store"], "--check"], impostor.root) == 0
    captured = capsys.readouterr()
    warning = f"httk serve: warning: {collected['store']} was not collected from workspace servetest ({impostor.root})"
    assert f"{warning}; not serving its files\n" in captured.err and "Files:" not in captured.out


def test_an_unreadable_enclosing_workspace_is_ignored_unless_named(
    collected: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".httk-workspace").mkdir()
    (tmp_path / ".httk-workspace" / "format.json").write_text('{"format_version": 2}', encoding="utf-8")
    assert _serve([collected["store"], "--check"], tmp_path) == 0
    assert f"httk serve: warning: ignoring workspace at {tmp_path}: " in capsys.readouterr().err
    assert _serve([collected["store"], "--check", "-w", str(tmp_path)], tmp_path) == 2
    assert "argument -w/--workspace: " in capsys.readouterr().err


def test_unknown_selectors_and_workspaces_are_usage_errors(
    collected: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    store, root = collected["store"], collected["root"]
    assert _serve([store, "--check", "--run", "nothing"], root) == 2
    assert "argument --run: no job" in capsys.readouterr().err
    assert _serve([store, "--check", "-w", "missing-workspace"], root) == 2
    assert "argument -w/--workspace: " in capsys.readouterr().err
