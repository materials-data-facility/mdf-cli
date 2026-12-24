"""`mdf show ID` and `mdf related ID`."""

from __future__ import annotations

import inspect
from typing import Any, Optional

import typer
from rich.markup import escape

from mdf.cli import theme
from mdf.cli.app import PANEL_EXPLORE, app
from mdf.cli.commands._shared import (
    _add_id_column,
    _add_title_column,
    _command_hint,
    _one_line,
    _or_dash,
    _resolve_identifier_with_notice,
)
from mdf.cli.formatting import (
    EXIT_USAGE,
    api_spinner,
    console,
    emit_json_result,
    format_authors,
    format_status_badge,
    is_success,
    json_fail,
    normalize_license,
    require_success,
)
from mdf.cli.options import (
    ApiUrlOpt,
    DevUserOpt,
    JsonOpt,
    ServiceOpt,
    TokenOpt,
    open_client,
)
from mdf.core.backend_client import site_url_for
from mdf.core.config import resolve_service


@app.command("related", rich_help_panel=PANEL_EXPLORE)
def related(
    source_id: str = typer.Argument(..., help="Source ID (or DOI) of the dataset"),
    by: str = typer.Option("author", "--by", help="Relation type: author | similar"),
    limit: int = typer.Option(20, "--limit", "-n", help="Max results"),
    json_output: JsonOpt = False,
    service: ServiceOpt = None,
    api_url: ApiUrlOpt = None,
    token: TokenOpt = None,
    dev_user: DevUserOpt = None,
):
    """List datasets related to a given dataset.

    - `--by author` (default): datasets sharing at least one author (ORCID-first,
      falls back to normalized name).
    - `--by similar`: nearest neighbors over the dataset embedding snapshot
      (title + description). Requires a built embedding snapshot.

    Examples:
        mdf related my_dataset_v1
        mdf related 10.18126/xxxx --by similar --limit 10
    """
    if by not in ("author", "similar"):
        if json_output:
            json_fail(
                kind="validation",
                message=f"Unsupported relation type: {by}",
                hint="use `--by author` or `--by similar`",
            )
        console.print(theme.error_panel(
            f"Unsupported relation type: {escape(str(by))}",
            title="Bad option",
            hint="use `--by author` or `--by similar`",
        ))
        raise typer.Exit(code=EXIT_USAGE)

    resolved = resolve_service(service)
    with open_client(api_url=api_url, token=token, service=resolved, dev_user=dev_user, json_mode=json_output) as client:
        resolved_id = _resolve_identifier_with_notice(client, source_id, json_mode=json_output)

        if by == "similar":
            spinner_text = "Finding similar datasets..."
        else:
            spinner_text = "Finding related datasets..."

        with api_spinner(spinner_text):
            if by == "similar":
                result = client.similar_by_embedding(resolved_id, limit=limit)
            else:
                result = client.related_by_author(resolved_id, limit=limit)

    if json_output:
        emit_json_result(result)
        return

    if not is_success(result):
        # "No relations" and "we could not ask" are different answers.
        require_success(result, error_prefix="Related failed")

    if by == "similar" and result.get("available") is False:
        reason = result.get("reason") or "Embedding snapshot unavailable."
        console.print()
        console.print(theme.empty_panel(
            escape(str(reason)),
            title="similarity unavailable",
            hints=["`mdf related <id> --by author` works without embeddings"],
        ))
        return

    results = result.get("results", [])
    if not results:
        console.print()
        if by == "similar" and result.get("reason"):
            console.print(theme.empty_panel(
                escape(str(result["reason"])),
                title="no similar datasets",
                hints=["try `--by author` instead"],
            ))
        else:
            console.print(theme.empty_panel(
                f"No related datasets found for {escape(str(resolved_id))}",
                title="no relations",
                hints=[
                    "try `--by similar` for embedding neighbors"
                    if by == "author"
                    else "try `--by author` for co-authored datasets",
                    "or search the whole catalog with `mdf search <query>`",
                ],
            ))
        return

    if by == "similar":
        console.print(
            f"\n[bold]{theme.number(len(results))} similar dataset(s)[/bold] "
            f"to {theme.ident(resolved_id)} [secondary](by embedding)[/secondary]\n"
        )
        table = theme.table()
        _add_id_column(table, "Source ID", [row.get("source_id") for row in results])
        table.add_column("Score", style="value", justify="right")
        table.add_column("Year", style="secondary", no_wrap=True, justify="right")
        table.add_column("DOI", style="secondary", no_wrap=True)
        _add_title_column(table)
        for row in results:
            score = row.get("score")
            score_str = f"{float(score):.3f}" if score is not None else "—"
            table.add_row(
                escape(str(row.get("source_id", ""))),
                score_str,
                escape(_or_dash(row.get("publication_year"))),
                escape(_or_dash(row.get("doi"))),
                _one_line(row.get("title")),
            )
        console.print(table)
        return

    console.print(
        f"\n[bold]{theme.number(len(results))} related dataset(s)[/bold] "
        f"sharing authors with {theme.ident(resolved_id)}\n"
    )
    table = theme.table()
    _add_id_column(table, "Source ID", [row.get("source_id") for row in results])
    table.add_column("Shared", style="value", justify="right")
    table.add_column("Year", style="secondary", no_wrap=True, justify="right")
    table.add_column("DOI", style="secondary", no_wrap=True)
    _add_title_column(table)
    for row in results:
        table.add_row(
            escape(str(row.get("source_id", ""))),
            escape(_or_dash(row.get("shared_authors"))),
            escape(_or_dash(row.get("publication_year"))),
            escape(_or_dash(row.get("doi"))),
            _one_line(row.get("title")),
        )
    console.print(table)



def _call_with_track_false(fn: Any, source_id: str) -> Any:
    """Call a preview endpoint with ``track=False`` when supported."""
    try:
        sig = inspect.signature(fn)
        if "track" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            return fn(source_id, track=False)
    except (TypeError, ValueError):
        pass
    return fn(source_id)


@app.command(rich_help_panel=PANEL_EXPLORE)
def show(
    source_id: str = typer.Argument(..., help="Dataset source ID or DOI"),
    cite: bool = typer.Option(False, "--cite", "-c", help="Include the APA citation"),
    files: bool = typer.Option(False, "--files", help="List files from the latest visible publication"),
    sample: bool = typer.Option(False, "--sample", help="Sample the latest visible publication"),
    version: Optional[str] = typer.Option(None, "--version", "-v", help="Dataset version"),
    json_output: JsonOpt = False,
    service: ServiceOpt = None,
    api_url: ApiUrlOpt = None,
    token: TokenOpt = None,
    dev_user: DevUserOpt = None,
):
    """Show dataset details.

    Examples:
        mdf show my_dataset_v1
        mdf show my_dataset_v1 --cite
        mdf show my_dataset_v1 --files
        mdf show my_dataset_v1 --json
    """
    from mdf.cli.dataset_cmd import is_missing_profile, render_files, render_sample

    resolved = resolve_service(service)
    with open_client(api_url=api_url, token=token, service=resolved, dev_user=dev_user, json_mode=json_output) as client:
        source_id = _resolve_identifier_with_notice(client, source_id, json_mode=json_output)
        with api_spinner("Loading dataset..."):
            result = client.get_card(source_id, version=version)
            citation_result = None
            files_result = None
            sample_result = None
            if cite and is_success(result):
                citation_result = client.get_citation(source_id, format="apa", version=version)
            if files and is_success(result):
                files_result = _call_with_track_false(client.dataset_files, source_id)
            if sample and is_success(result):
                sample_result = _call_with_track_false(client.dataset_sample, source_id)

    if json_output:
        # The API response already is {"success", "card", "permissions"}: emit
        # it as-is (never nested under another "card"), plus what was asked for.
        output = dict(result)
        if citation_result:
            output["citation"] = citation_result
        if files_result is not None:
            output["files"] = (
                None if is_missing_profile(files_result) else dict(files_result)
            )
        if sample_result is not None:
            output["sample"] = (
                None if is_missing_profile(sample_result) else dict(sample_result)
            )
        emit_json_result(result, output)
        return

    if not is_success(result):
        require_success(result, error_prefix="Show failed")

    c = result.get("card", {})

    console.print()
    console.print(theme.panel(
        f"[bold]{escape(str(c.get('title', 'Untitled')))}[/bold]\n"
        f"[secondary]{escape(str(c.get('description', 'No description')))}[/secondary]",
        title=f"{theme.SCIENCE} {escape(str(c.get('source_id', '')))}",
        subtitle=f"v{c.get('version', '1.0')}",
    ))

    table = theme.detail_table()

    if c.get("authors"):
        table.add_row("Authors", escape(format_authors(c["authors"])))
    if c.get("publisher"):
        table.add_row("Publisher", escape(str(c["publisher"])))
    if c.get("publication_year"):
        table.add_row("Year", theme.number(c["publication_year"]))
    if c.get("organization"):
        table.add_row("Organization", escape(str(c["organization"])))
    if c.get("keywords"):
        table.add_row("Keywords", escape(", ".join(c["keywords"])))
    if c.get("doi"):
        table.add_row("DOI", f"https://doi.org/{escape(str(c['doi']))}")
    license_label = normalize_license(c.get("license"))
    if license_label:
        table.add_row("License", escape(license_label))
    cover = c.get("cover_photo")
    if isinstance(cover, dict) and cover.get("status") == "ready":
        parts = []
        if cover.get("width") and cover.get("height"):
            parts.append(f"{cover['width']}×{cover['height']}")
        if cover.get("source_path"):
            parts.append(f"from dataset: {cover['source_path']}")
        elif cover.get("source_kind"):
            parts.append(str(cover["source_kind"]))
        if cover.get("caption"):
            parts.append(str(cover["caption"]))
        table.add_row("Cover photo", escape(" · ".join(parts) or "present"))
    table.add_row("Status", format_status_badge(c.get("status", "unknown")))

    ml = c.get("ml") or {}
    if ml:
        if ml.get("task_type"):
            table.add_row("ML Task", escape(str(ml["task_type"])))
        if ml.get("data_format"):
            table.add_row("ML Format", escape(str(ml["data_format"])))

    console.print(table)

    stats = c.get("stats", {})
    if stats:
        # The back end sends `file_types: []` when it does not know them: no
        # empty "Types:" label.
        parts = []
        count = stats.get("data_sources_count")
        if count:
            parts.append(f"[label]Data sources:[/label] {theme.number(count)}")
        file_types = [str(t) for t in stats.get("file_types") or [] if t and str(t).lower() != "unknown"]
        if file_types:
            parts.append(f"[label]Types:[/label] {escape(', '.join(file_types))}")
        if parts:
            console.print(" [secondary]|[/secondary] ".join(parts))

    if citation_result and is_success(citation_result):
        apa = citation_result.get("apa", "")
        if apa:
            console.print()
            console.print(theme.panel(escape(str(apa)), title="Citation"))

    if version and (files or sample):
        console.print(
            "[warn]File previews use the latest visible publication and may differ "
            "from the requested version.[/warn]"
        )
    if files_result is not None:
        render_files(files_result, source_id, sample=False)
    if sample_result is not None:
        render_sample(sample_result, source_id)

    console.print()
    pinned = version or c.get("version")
    version_args = ["--version", str(pinned)] if pinned else []
    if api_url:
        console.print("[hint]Keep your --api-url override when citing or planning a download.[/hint]")
    else:
        if not files and not version:
            _command_hint("Files", "show", source_id, "--files", service=service)
        _command_hint("Cite", "cite", source_id, *version_args, service=service)
        _command_hint("Plan", "clone", source_id, "--plan", *version_args, service=service)
    site = site_url_for(resolved, api_url)
    if site:
        console.print(
            f"[secondary]Web  {escape(site)}/detail/{escape(str(c.get('source_id') or source_id))}[/secondary]",
            soft_wrap=True,
        )
    console.print()
