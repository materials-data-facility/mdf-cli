"""`mdf ls`, `mdf read` and `mdf context`: look inside a dataset without downloading it."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Optional, Tuple

import typer
from rich.text import Text

from mdf.cli import theme
from mdf.cli.app import PANEL_EXPLORE, app
from mdf.cli.commands._shared import _abort_on_exception, _human_size
from mdf.cli.formatting import chrome, console, json_ok, resolve_identifier_with_notice
from mdf.cli.options import ApiUrlOpt, JsonOpt, ServiceOpt
from mdf.core import context as context_core
from mdf.core import explore
from mdf.core.agent import _make_anonymous_client
from mdf.core.config import resolve_service
from mdf.core.explore import DatasetRoot, ExploreError

VersionOpt = typer.Option(None, "--version", "-v", help="Dataset version")


@contextmanager
def _anonymous(
    source_id: str, service: Optional[str], api_url: Optional[str], json_mode: bool
) -> Iterator[Tuple[Any, str]]:
    """An anonymous client and the resolved id, with failures reported the CLI's way."""
    client = _make_anonymous_client(api_url=api_url, service_instance=resolve_service(service))
    try:
        resolved = resolve_identifier_with_notice(client, source_id, json_mode=json_mode)
        yield client, resolved
    except ExploreError as exc:
        _abort_on_exception(
            exc, json_output=json_mode, title="Could not look inside", hint=exc.hint or "", kind=exc.kind
        )
    finally:
        client.close()


@contextmanager
def _root(
    source_id: str, version: Optional[str], service: Optional[str], api_url: Optional[str], json_mode: bool
) -> Iterator[DatasetRoot]:
    """The dataset's folder, from its public card."""
    with _anonymous(source_id, service, api_url, json_mode) as (client, resolved):
        yield explore.dataset_root(client, resolved, version)


@app.command("ls", rich_help_panel=PANEL_EXPLORE)
def ls(
    source_id: str = typer.Argument(..., help="Dataset source ID or DOI"),
    path: str = typer.Argument("", help="Folder inside the dataset (default: the top)"),
    version: Optional[str] = VersionOpt,
    json_output: JsonOpt = False,
    service: ServiceOpt = None,
    api_url: ApiUrlOpt = None,
):
    """List one folder of a dataset, without downloading it.

    Needs a Globus login (`mdf login`), or MDF_CLIENT_ID and MDF_CLIENT_SECRET.

    Examples:
        mdf ls my_dataset_v1
        mdf ls my_dataset_v1 data/raw
        mdf ls my_dataset_v1 --json
    """
    with _root(source_id, version, service, api_url, json_output) as root:
        result = explore.list_folder(explore.transfer_client(), root, path)

    if json_output:
        json_ok(result)
        return
    if not result["entries"]:
        console.print("[secondary]This folder is empty.[/secondary]")
        return
    table = theme.table()
    table.add_column("Size", justify="right", no_wrap=True)
    table.add_column("Name", overflow="fold")
    for entry in result["entries"]:
        is_dir = entry["type"] == "dir"
        size = "" if is_dir or entry["size"] is None else _human_size(entry["size"])
        # Text, not markup: file names are written by the dataset's authors.
        table.add_row(size, Text(explore.display_name(entry["name"]) + ("/" if is_dir else "")))
    console.print(table)
    if result["truncated"]:
        console.print(f"[warn]Only the first {explore.MAX_ENTRIES} items are shown.[/warn]")


@app.command("read", rich_help_panel=PANEL_EXPLORE)
def read(
    source_id: str = typer.Argument(..., help="Dataset source ID or DOI"),
    path: str = typer.Argument(..., help="File inside the dataset, e.g. README.txt"),
    version: Optional[str] = VersionOpt,
    json_output: JsonOpt = False,
    service: ServiceOpt = None,
    api_url: ApiUrlOpt = None,
):
    """Print the start of one file in a dataset, without downloading it.

    Reads text, CSV, PDF, Word (.docx) and Excel (.xlsx) files that are open to
    the public. No login needed.

    Examples:
        mdf read my_dataset_v1 README.txt
        mdf read my_dataset_v1 data/results.csv --json
    """
    with _root(source_id, version, service, api_url, json_output) as root:
        result = explore.read_file(root, path)

    if json_output:
        json_ok(result)
        return
    print(result["text"])
    if result["truncated"]:
        chrome(True).print("[hint]Only the start of the file is shown.[/hint]")


@app.command("context", rich_help_panel=PANEL_EXPLORE)
def context(
    source_id: str = typer.Argument(..., help="Dataset source ID or DOI"),
    version: Optional[str] = VersionOpt,
    json_output: JsonOpt = False,
    service: ServiceOpt = None,
    api_url: ApiUrlOpt = None,
):
    """Work out what a dataset is about: materials, methods, properties, software.

    Reads its record, README and file names, and shows the words behind each
    finding. A + marks what its record does not say, so search cannot find it.
    Without a Globus login only the record is read.

    Examples:
        mdf context my_dataset_v1
        mdf context my_dataset_v1 --json
    """
    with _anonymous(source_id, service, api_url, json_output) as (client, resolved):
        result = context_core.look(client, resolved, version, explore.transfer_client)

    if json_output:
        json_ok(result)
        return
    console.print(Text(explore.display_name(str(result["title"] or source_id)), style="bold"))
    shown = context_core.brief(result)
    table = theme.table()
    table.add_column("", no_wrap=True)
    table.add_column("Finding", overflow="fold")
    table.add_column("From", overflow="fold")
    for field, facts in shown["facts"].items():
        for index, fact in enumerate(facts):
            table.add_row(
                field.replace("_", " ") if index == 0 else "",
                Text(("+ " if fact["new"] else "  ") + fact["value"]),
                Text(explore.display_name(f"{fact['source']}: {fact['evidence']}")),
            )
        if shown["facts_not_shown"].get(field):
            table.add_row("", f"  and {shown['facts_not_shown'][field]} more", "")
    console.print(table if shown["facts"] else "[secondary]Nothing recognized.[/secondary]")
    layout = result["structure"]
    if layout:
        console.print(f"Folder: {layout['folders']} folders, {layout['files']} files, by {layout['organized_by']}")
    for problem in result["problems"] + result["not_seen"]:
        console.print(Text(f"Note: {explore.display_name(problem)}", style="yellow"))
