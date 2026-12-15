"""The workspace side of ``httk serve STORE``: ``-w/--workspace``, ``--run`` and a workspace's files.

All access to *httk-workflow*, which *httk-serve* does not declare, is here and
lazy, through its ``httk.workflow.serving`` seam. Without it, ``-w`` and
``--run`` are usage errors and a working directory inside a workspace is not
noticed.
"""

import argparse
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from httk.core import FileRecord, Run
from httk.store.storage_layout import family_entry_type_definition


def resolve(
    parser: argparse.ArgumentParser, arguments: argparse.Namespace, cwd: Path
) -> tuple[Any, list[tuple[str, str]]]:
    """Return the served workspace (or ``None``) and the ``(job key, run source id)`` pairs of ``--run``.

    ``-w`` names the workspace; else ``--run`` takes the workspace enclosing
    *cwd* or an existing default; else a workspace enclosing *cwd* is used
    when *httk-workflow* is installed. Errors exit through ``parser.error``.

    :param parser: The ``httk serve`` parser, for usage errors.
    :param arguments: Parsed arguments of a STORE mode.
    :param cwd: The command's working directory.
    :return: The workspace and the run sources, in ``--run`` order.
    """

    explicit = arguments.workspace is not None or bool(arguments.run)
    try:
        from httk.workflow.serving import (  # pyright: ignore[reportMissingImports]
            job_run_sources,
            serving_workspace,
        )
        from httk.workflow.workspace import Workspace  # pyright: ignore[reportMissingImports]
    except ImportError:
        if explicit:
            flag = "-w/--workspace" if arguments.workspace is not None else "--run"
            parser.error(f"argument {flag}: needs httk-workflow (install httk2)")
        return None, []
    # Workspace errors may be refused formats (ValueError), extensions (RuntimeError) or unreadable files.
    errors = (ValueError, RuntimeError, OSError)
    if not explicit:
        root = Workspace.discover(cwd)
        try:
            return (None if root is None else Workspace(root)), []
        except errors as exc:
            # The working directory alone never changes what a plain `httk serve STORE` does.
            print(f"httk serve: warning: ignoring workspace at {root}: {exc}", file=sys.stderr)
            return None, []
    prefix = "argument -w/--workspace: " if arguments.workspace is not None else "argument --run: "
    try:
        workspace = serving_workspace(arguments.workspace, cwd)
    except errors as exc:
        parser.error(f"{prefix}{exc}")
    if not arguments.run:
        return workspace, []
    if workspace is None:
        parser.error("argument --run: no workspace: pass -w WORKSPACE")
    try:
        return workspace, job_run_sources(workspace, arguments.run, cwd=cwd)
    except errors as exc:
        parser.error(f"argument --run: {exc}")


def prepare(arguments: argparse.Namespace, workspace: Any, sources: list[tuple[str, str]]) -> None:
    """Look up what *workspace* and *sources* need in the store and record it on *arguments*.

    Without ``--data-path`` and ``--data-url``, the workspace's files are served
    as ``--data-path NAME=ROOT`` would serve them when the store holds a file
    URL under ``data/NAME/`` and, if it holds runs, a run of this workspace;
    otherwise a warning says why not. Sets ``data_path``, ``workspace_line``
    (the ``Files:`` line, or ``None``) and ``run_entries`` (job key, runs entry
    type, entry id). The store is opened only for these reads and closed.

    :param arguments: Parsed arguments of a STORE mode.
    :param workspace: The workspace from :func:`resolve`, or ``None``.
    :param sources: The run sources from :func:`resolve`.
    :raises ValueError: If a job has no run in the store, or the store cannot be read.
    :raises OSError: If the store file cannot be read.
    :raises ImportError: If the store's database driver is not installed.
    :raises RuntimeError: If the store's layout is refused on reopen.
    """

    from .optimade.cli import _record_classes, open_store  # lazy: that module prints through this one

    arguments.workspace_line, arguments.run_entries = None, []
    files = None
    if workspace is not None and arguments.data_path is None and arguments.data_url is None:
        from httk.workflow.serving import workspace_data_name  # pyright: ignore[reportMissingImports]

        files = workspace_data_name(workspace), str(workspace.root), workspace.workspace_id
    if files is None and not sources:
        return
    # ponytail: a short-lived open before the handler opens the store again; hand the open store
    # to the handlers if a second open of a large store ever shows in startup time.
    with open_store(arguments.store, _record_classes(arguments.records, Path.cwd())) as store:
        layouts = store.entry_layout
        runs = next((layout for layout in layouts if Run in layout.records), None)
        if files is not None:
            name, root, workspace_id = files
            problem = None
            # A store with runs must hold one of this workspace's (source ids are <workspace id>:<job id>),
            # so a same-named workspace elsewhere is not served in its place.
            if runs is not None and not _any(store, Run, "source_id", f"{workspace_id}:"):
                problem = f"{arguments.store} was not collected from workspace {name} ({root})"
            elif not any(FileRecord in layout.records for layout in layouts) or not _any(
                store, FileRecord, "url", f"data/{name}/"
            ):
                problem = f"no stored files of workspace {name}"
            if problem is None:
                arguments.data_path = {name: root}
                arguments.workspace_line = f"Files: workspace {name} ({root})"
            else:
                print(f"httk serve: warning: {problem}; not serving its files", file=sys.stderr)
        entry_type = None if runs is None or not sources else family_entry_type_definition(runs).served_form().name
        for key, source_id in sources:
            row = None
            if runs is not None:
                search: Any = store.searcher(only_latest=True)  # SQL types cannot express query expressions
                run = search.variable(Run)
                search.add(run.source_id == source_id)
                row = search.results(id=run.id).first()
            if row is None:
                raise ValueError(
                    f"job {key} has no run in {arguments.store}; "
                    f"collect it first with `httk collect --into {arguments.store} …`"
                )
            arguments.run_entries.append((key, entry_type, row.id))


def _any(store: Any, record_type: type, field: str, prefix: str) -> bool:
    """Report whether *store* holds a *record_type* whose *field* starts with *prefix*."""

    search = store.searcher()
    variable = search.variable(record_type)
    search.add(getattr(variable, field).startswith(prefix))
    return search.results(value=getattr(variable, field)).first() is not None


def print_lines(arguments: argparse.Namespace, *, entry_base: str | None, optimade_base: str) -> None:
    """Print the workspace files line and one ``Run KEY: URL`` line per ``--run`` job.

    :param arguments: Arguments :func:`prepare` has filled in.
    :param entry_base: Base URL of the packaged site's entry page, or ``None``
        to print OPTIMADE entry URLs.
    :param optimade_base: Base URL of the OPTIMADE API, without ``/v1``.
    """

    if arguments.workspace_line is not None:
        print(arguments.workspace_line)
    for key, entry_type, entry_id in arguments.run_entries:
        if entry_base is not None:
            url = f"{entry_base}/entry?{urlencode({'type': entry_type, 'id': entry_id})}"
        else:
            url = f"{optimade_base}/v1/{quote(entry_type, safe='')}/{quote(entry_id, safe='')}"
        print(f"Run {key}: {url}")
    sys.stdout.flush()
