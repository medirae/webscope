"""webscope command line (click, rendered with rich).

    webscope init
    webscope add NAME URL [-s HOST]...
    webscope list | show NAME | rm NAME
    webscope crawl NAME [--dry-run] [--save-args] [-- <any katana flags>]
    webscope config
    webscope completion bash|zsh|fish

Global flags (--config, --data-dir, --db, --katana-bin) follow the precedence
flag > env var > config file > default; see config.py.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import rich_click as click
from click.shell_completion import CompletionItem, get_completion_class
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import Engine
from sqlmodel import Session

from . import __version__, katana, ops
from .config import CONFIG_TEMPLATE, Settings, resolve_settings
from .errors import CrawlError, WebscopeError
from .models import Website, init_db

COMPLETE_VAR = "_WEBSCOPE_COMPLETE"
SHELLS = ("bash", "zsh", "fish")

click.rich_click.USE_RICH_MARKUP = True
click.rich_click.SHOW_ARGUMENTS = True
click.rich_click.STYLE_HELPTEXT = "dim"

console = Console()
err_console = Console(stderr=True)

EPILOG = (
    "Precedence for settings: [bold]flag[/] > [bold]env var[/] (WEBSCOPE_*) > "
    "[bold]config file[/] > default. Run [cyan]webscope config[/] to see what is in effect."
)


class App:
    """Per-invocation state: resolved settings + lazily opened database."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._engine: Engine | None = None

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = init_db(self.settings.db_path)
        return self._engine

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Commit on success, roll back on any exception."""
        with ops.session_scope(self.engine) as session:
            yield session


# --------------------------------------------------------------------------- completion helpers


def _complete_site(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
    """Tab-complete website names from the db; never raises (a broken completer is worse than none)."""
    try:
        root = ctx.find_root()
        settings = resolve_settings(cli=dict(root.params))
        if not settings.db_path.exists():
            return []
        engine = init_db(settings.db_path, create=False)
        with Session(engine) as session:
            return [
                CompletionItem(site.name, help=site.root_url)
                for site in ops.list_websites(session)
                if site.name.startswith(incomplete.lower())
            ]
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- root group


@click.group(epilog=EPILOG)
@click.option("--config", "config_path", type=click.Path(dir_okay=False, path_type=Path), help="Config file (TOML).")
@click.option("--data-dir", type=click.Path(file_okay=False, path_type=Path), help="Where the db and crawls live.")
@click.option("--db", "db_path", type=click.Path(dir_okay=False, path_type=Path), help="SQLite database file.")
@click.option("--katana-bin", help="katana executable.")
@click.version_option(__version__, prog_name="webscope")
@click.pass_context
def cli(ctx: click.Context, **flags: Any) -> None:
    """[bold]webscope[/]: pre-crawl websites with katana and explore their structure."""
    ctx.obj = App(resolve_settings(cli=flags))


# --------------------------------------------------------------------------- commands


@cli.command()
@click.pass_obj
def init(app: App) -> None:
    """Create the data directory, the database, and a commented config file."""
    s = app.settings
    _ = app.engine  # creates the file + tables
    s.crawls_dir.mkdir(parents=True, exist_ok=True)
    console.print(f"database   [green]{s.db_path}[/]")
    console.print(f"crawls dir [green]{s.crawls_dir}[/]")
    if s.config_file_exists:
        console.print(f"config     [green]{s.config_path}[/] (exists, left untouched)")
    else:
        s.config_path.parent.mkdir(parents=True, exist_ok=True)
        s.config_path.write_text(CONFIG_TEMPLATE)
        console.print(f"config     [green]{s.config_path}[/] (written)")


@cli.command()
@click.argument("name")
@click.argument("url")
@click.option("-s", "--subdomain", "subdomains", multiple=True, metavar="HOST",
              help="Extra hostname to treat as internal (repeatable), e.g. api.example.com.")  # fmt: skip
@click.pass_obj
def add(app: App, name: str, url: str, subdomains: tuple[str, ...]) -> None:
    """Register a website. NAME becomes its crawl directory; URL may be a bare domain."""
    with app.session() as session:
        site = ops.add_website(session, name, url, subdomains=subdomains)
    console.print(f"added [bold]{site.name}[/] -> {site.root_url}")


@cli.command("list")
@click.pass_obj
def list_(app: App) -> None:
    """List registered websites with page/link/resource counts."""
    with app.session() as session:
        sites = ops.list_websites(session)
        counts = ops.website_counts(session)
    if not sites:
        console.print("[dim]no websites yet; try `webscope add NAME URL`[/]")
        return
    table = Table(header_style="bold")
    table.add_column("name", style="cyan", no_wrap=True)
    table.add_column("root url", overflow="fold")
    table.add_column("crawled")
    for col in ("pages", "links", "resources"):
        table.add_column(col, justify="right")
    for site in sites:
        c = counts.get(site.pk, {"pages": 0, "links": 0, "resources": 0})
        crawled = f"[green]{site.crawled_at:%Y-%m-%d}[/]" if site.crawled_at else "[dim]-[/]"
        table.add_row(site.name, site.root_url, crawled, *(f"{c[k]:,}" for k in ("pages", "links", "resources")))
    console.print(table)


@cli.command()
@click.argument("name", shell_complete=_complete_site)
@click.pass_obj
def show(app: App, name: str) -> None:
    """Show one website: settings, stored katana flags, link roles."""
    with app.session() as session:
        site = ops.get_website(session, name)
        c = ops.website_counts(session).get(site.pk, {"pages": 0, "links": 0, "resources": 0})
        roles = ops.link_role_counts(session, site)
    lines = [
        f"[bold]root url[/]    {site.root_url}",
        f"[bold]subdomains[/]  {', '.join(site.subdomains) or '[dim]none[/]'}",
        f"[bold]crawled[/]     {site.crawled_at or '[dim]never[/]'}",
        f"[bold]crawl dir[/]   {site.crawl_dir(app.settings.crawls_dir)}",
        f"[bold]katana args[/] {shlex.join(katana.to_argv(site.katana_args)) or '[dim]none stored[/]'}",
        f"[bold]totals[/]      {c['pages']:,} pages, {c['links']:,} links, {c['resources']:,} resources",
    ]
    console.print(Panel("\n".join(lines), title=site.name, title_align="left"))
    if roles:
        table = Table("role", "links", header_style="bold")
        for role, n in roles.items():
            table.add_row(role, f"{n:,}")
        console.print(table)


@cli.command()
@click.argument("name", shell_complete=_complete_site)
@click.option("-y", "--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--purge", is_flag=True, help="Also delete the crawl directory from disk.")
@click.pass_obj
def rm(app: App, name: str, yes: bool, purge: bool) -> None:
    """Delete a website and all its pages, links and resources."""
    with app.session() as session:
        site = ops.get_website(session, name)
        crawl_dir = site.crawl_dir(app.settings.crawls_dir)
        what = f"{site.name} (+ {crawl_dir})" if purge else site.name
        if not yes:
            click.confirm(f"Delete {what} and everything extracted from it?", abort=True)
        ops.delete_website(session, site)
    if purge and crawl_dir.exists():  # only after the db commit succeeded
        shutil.rmtree(crawl_dir)
    console.print(f"deleted [bold]{site.name}[/]")


@cli.command(
    context_settings={"ignore_unknown_options": True},
    epilog="Everything after NAME that is not a webscope option goes straight to katana. "
    "Put [cyan]--[/] before katana flags to be explicit: [cyan]webscope crawl docs -- -d 8 -jc[/]",
)
@click.argument("name", shell_complete=_complete_site)
@click.argument("katana_args", nargs=-1, type=click.UNPROCESSED)
@click.option("--dry-run", is_flag=True, help="Print the katana command and exit.")
@click.option("--save-args", is_flag=True, help="Remember the given katana flags for this website.")
@click.pass_obj
def crawl(app: App, name: str, katana_args: tuple[str, ...], dry_run: bool, save_args: bool) -> None:
    """Run katana against a website. Flags are layered: built-ins < config file < saved < given on the command line."""
    with app.session() as session:
        site = ops.get_website(session, name)
        extra = katana.parse_tokens(katana_args)
        plan = katana.build_command(
            binary=app.settings.katana_bin,
            root_url=site.root_url,
            crawl_dir=site.crawl_dir(app.settings.crawls_dir),
            layers=[app.settings.katana_defaults, site.katana_args, extra],
        )
        if save_args and extra and not dry_run:
            ops.set_katana_args(session, site, extra)
    console.print(f"[dim]$ {shlex.join(plan.argv)}[/]", soft_wrap=True)
    if dry_run:
        return
    plan.crawl_dir.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(plan.argv, check=False)
    except FileNotFoundError:
        raise CrawlError(
            f"katana executable not found: {plan.argv[0]!r} (set --katana-bin / WEBSCOPE_KATANA_BIN)"
        ) from None
    except KeyboardInterrupt:
        raise CrawlError("interrupted; website not marked as crawled") from None
    if proc.returncode != 0:
        raise CrawlError(f"katana exited with status {proc.returncode}; website not marked as crawled")
    with app.session() as session:
        ops.mark_crawled(session, site.pk)
    console.print(f"[green]done[/]: responses in {plan.responses_dir}, urls in {plan.urls_file}")


@cli.command("config")
@click.pass_obj
def config_(app: App) -> None:
    """Show the effective settings and which layer each value came from."""
    s = app.settings
    table = Table("setting", "value", "from", header_style="bold")
    colors = {"cli": "magenta", "env": "yellow", "file": "blue", "default": "dim"}
    for name in ("config_path", "data_dir", "db_path", "crawls_dir", "katana_bin"):
        src = s.sources[name]
        table.add_row(name, str(getattr(s, name)), f"[{colors[src]}]{src}[/]")
    defaults = shlex.join(katana.to_argv(s.katana_defaults)) or "-"
    table.add_row("katana_defaults", defaults, f"[{colors[s.sources['katana_defaults']]}]{s.sources['katana_defaults']}[/]")
    console.print(table)
    state = "found" if s.config_file_exists else "not found (run `webscope init` to create one)"
    console.print(f"[dim]config file: {state}[/]")


@cli.command()
@click.argument("shell", type=click.Choice(SHELLS))
def completion(shell: str) -> None:
    """Print the shell completion script.

    \b
    zsh:   source <(webscope completion zsh)
    bash:  source <(webscope completion bash)
    fish:  webscope completion fish | source
    """
    comp_class = get_completion_class(shell)
    if comp_class is None:  # unreachable: shell is validated by click.Choice
        raise click.UsageError(f"unsupported shell: {shell}")
    click.echo(comp_class(cli, {}, "webscope", COMPLETE_VAR).source())


# --------------------------------------------------------------------------- entry point


def main() -> None:
    try:
        cli(prog_name="webscope")
    except WebscopeError as exc:
        err_console.print(f"[bold red]error:[/] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()