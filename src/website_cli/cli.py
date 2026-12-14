import asyncio
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import click
import typer
from typer.core import TyperGroup
from typer.main import get_command

from . import __version__
from .accounts import SuppliedAccount, load_accounts
from .artifacts import ArtifactPolicy
from .batch import BatchResult
from .browser.debug import BrowserDebugPolicy, browser_debug_scope
from .config import load_config
from .errors import OperationError
from .output import dumps
from .paths import config_path
from .registry import sites
from .run_logging import RunLogger, inspect_run, list_runs, read_events, run_logging_scope
from .runtime import ExecutionRuntime
from .sessions.models import SessionKey


@dataclass
class CommandOptions:
    session: str = "default"
    account: str | None = None
    accounts: list[SuppliedAccount] = field(default_factory=list)
    authenticate: bool = False
    json: bool = False
    concurrency: int = 1
    stop_on_error: bool = False
    runtime: ExecutionRuntime = field(default_factory=ExecutionRuntime)


class LazyGroup(TyperGroup):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # These shared options are also accepted after a site's arguments. Walk
        # declared option arities so a site value such as --title --keep-open
        # stays a value, and never consume anything beyond a literal separator.
        forwarded: list[str] = []
        remaining: list[str] = []
        command: click.Command = self
        current = ctx
        index = 0
        while index < len(args):
            token = args[index]
            if token == "--":
                remaining.extend(args[index:])
                break
            name, equals, _ = token.partition("=")
            if name in {"--cdp", "--trace", "--keep-open", "--log-dir"}:
                forwarded.append(token)
                if name != "--keep-open" and not equals:
                    if index + 1 == len(args) or args[index + 1].startswith("--"):
                        raise click.BadOptionUsage(name, f"Option {name!r} requires an argument.")
                    index += 1
                    forwarded.append(args[index])
            else:
                remaining.append(token)
                options = {
                    opt: param for param in command.get_params(current)
                    if isinstance(param, click.Option)
                    for opt in (*param.opts, *param.secondary_opts)
                }
                option = options.get(name)
                # A short option may carry its value in the same token (-tTEXT).
                attached = False
                if option is None and token.startswith("-") and not token.startswith("--"):
                    for offset, letter in enumerate(token[1:], 1):
                        option = options.get("-" + letter)
                        if option is None or not option.is_flag:
                            attached = offset + 1 < len(token)
                            break
                if option is not None and not option.is_flag:
                    count = option.nargs - int(bool(equals) or attached)
                    remaining.extend(args[index + 1:index + 1 + count])
                    index += min(count, len(args) - index - 1)
                elif not token.startswith("-") and isinstance(command, click.Group):
                    child = command.get_command(current, token)
                    if child is not None:
                        current = click.Context(child, info_name=token, parent=current)
                        command = child
                        if not getattr(command, "_website_cli_debug_options", True):
                            remaining.extend(args[index + 1:])
                            break
            index += 1
        return super().parse_args(ctx, [*forwarded, *remaining])

    def invoke(self, ctx: click.Context) -> object:
        # A native CLI adapter may build another runtime inside its dispatcher.
        # Carry this invocation's policy into it, then reset it on every exit.
        policy = BrowserDebugPolicy(ctx.params.get("cdp"), ctx.params.get("keep_open", False))
        logger = RunLogger(ctx.params.get("log_dir"))
        with browser_debug_scope(policy), run_logging_scope(logger):
            return super().invoke(ctx)

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        click.Group.format_help(self, ctx, formatter)

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(set(super().list_commands(ctx)) | set(sites.names()))

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        command = super().get_command(ctx, cmd_name)
        if command is None and cmd_name in sites.names():
            definition = sites.load(cmd_name)
            registered = definition.register_cli()
            command = get_command(registered) if isinstance(registered, typer.Typer) else registered
            opaque = not isinstance(command, click.Group) and (
                type(command).parse_args is not click.Command.parse_args
                or any(
                    isinstance(param, click.Argument)
                    and param.nargs == -1 and param.type is click.UNPROCESSED
                    for param in command.params
                )
            )
            command._website_cli_debug_options = (  # type: ignore[attr-defined]
                isinstance(registered, typer.Typer) or not opaque or definition.cli_debug_options
            )
        return command

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        # Root help must not import all integrations just to find their help strings.
        rows = []
        for name in self.list_commands(ctx):
            command = super().get_command(ctx, name)
            summary = command.get_short_help_str() if command else "Installed site integration"
            rows.append((name, summary))
        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)


app = typer.Typer(
    cls=LazyGroup,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="Run typed operations from installed website integrations.",
)
modules_app = typer.Typer(help="Inspect installed integrations.")
app.add_typer(modules_app, name="modules")
sessions_app = typer.Typer(help="Inspect, close, delete, or explicitly recover a browser session.")
app.add_typer(sessions_app, name="sessions")
operations_app = typer.Typer(help="Inspect durable managed operation receipts without replay.")
app.add_typer(operations_app, name="operations")
runs_app = typer.Typer(help="Inspect local action logs without opening a browser.")
app.add_typer(runs_app, name="runs")


def _log_directory(ctx: typer.Context) -> Path:
    logger = ctx.find_root().obj.runtime.run_logger
    if logger.directory is None:
        raise OperationError("INVALID_INPUT", "Select the log directory with --log-dir")
    return Path(logger.directory)


@runs_app.command("show")
def run_show(ctx: typer.Context, run_id: str) -> None:
    typer.echo(dumps(inspect_run(_log_directory(ctx), run_id)))


@runs_app.command("list")
def run_list(ctx: typer.Context, limit: int = 20) -> None:
    typer.echo(dumps(list_runs(_log_directory(ctx), limit=limit)))


@runs_app.command("failure")
def run_failure(ctx: typer.Context, run_id: str) -> None:
    summary = inspect_run(_log_directory(ctx), run_id)
    typer.echo(dumps({
        "run_id": run_id, "status": summary["status"], "failure": summary["failure"],
    }))


@runs_app.command("events")
def run_events(
    ctx: typer.Context, run_id: str, after: int = 0, limit: int = 100, step: str | None = None,
) -> None:
    typer.echo(dumps(read_events(_log_directory(ctx), run_id, after=after, limit=limit, step=step)))


@operations_app.command("status")
def operation_status(ctx: typer.Context, site: str, identifier: str) -> None:
    options: CommandOptions = ctx.find_root().obj
    require_no_trace(options)
    result = asyncio.run(
        options.runtime.artifacts.run(
            lambda: options.runtime.operation_status(
                identifier, session=SessionKey(site, options.session)
            ),
            site=site, operation="operations.status", session=options.session,
        )
    )
    typer.echo(
        dumps(
            dict(
                ok=True,
                site=site,
                operation="operations.status",
                session=options.session,
                data=result,
            )
        )
    )


def require_no_trace(options: CommandOptions) -> None:
    if options.runtime.artifacts.policy.trace is not None:
        raise OperationError("CAPABILITY_UNSUPPORTED", "Command does not support browser tracing")
    if options.runtime.browser_debug.capabilities:
        raise OperationError("CAPABILITY_UNSUPPORTED", "Command does not use a debug browser")


def control_session(ctx: typer.Context, site: str, action: str) -> None:
    options: CommandOptions = ctx.find_root().obj
    require_no_trace(options)
    if options.accounts or options.account:
        raise OperationError("INVALID_INPUT", "Session control uses --session and site only")
    result = asyncio.run(options.runtime.artifacts.run(
        lambda: options.runtime.session_control(action, SessionKey(site, options.session)),
        site=site, operation="sessions." + action, session=options.session,
    ))
    typer.echo(
        dumps(
            dict(
                ok=True,
                site=site,
                operation="sessions." + action,
                session=options.session,
                data=result,
            )
        )
    )


@sessions_app.command("status")
def session_status(ctx: typer.Context, site: str) -> None:
    control_session(ctx, site, "status")


@sessions_app.command("close")
def session_close(ctx: typer.Context, site: str) -> None:
    control_session(ctx, site, "close")


@sessions_app.command("recover")
def session_recover(ctx: typer.Context, site: str) -> None:
    control_session(ctx, site, "recover")


@sessions_app.command(
    "delete", help="Close the browser and delete its saved record; keep its profile."
)
def session_delete(ctx: typer.Context, site: str) -> None:
    control_session(ctx, site, "delete")


def version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def root(
    ctx: typer.Context,
    log_dir: Annotated[
        Path | None, typer.Option(help="Save named action logs in this directory")
    ] = None,
    session: Annotated[str, typer.Option()] = "default",
    account: Annotated[str | None, typer.Option()] = None,
    accounts_file: Annotated[Path | None, typer.Option()] = None,
    account_source: Annotated[str | None, typer.Option()] = None,
    proxy: Annotated[str | None, typer.Option(help="Explicit proxy endpoint")] = None,
    proxy_source: Annotated[str | None, typer.Option()] = None,
    route_intent: Annotated[
        str | None, typer.Option(help="Browser route: inherit, direct, or proxy")
    ] = None,
    operation_id: Annotated[
        str | None, typer.Option(help="Stable request key for one managed operation")
    ] = None,
    step_timeout: Annotated[
        float | None, typer.Option(help="Default time limit in seconds for each named site action")
    ] = None,
    authenticate: Annotated[bool, typer.Option()] = False,
    config: Annotated[Path | None, typer.Option()] = None,
    data_dir: Annotated[Path | None, typer.Option()] = None,
    summary: Annotated[Path | None, typer.Option(help="Save this command's JSON summary")] = None,
    trace: Annotated[
        Path | None, typer.Option(help="Save a browser trace; also accepted after the command")
    ] = None,
    cdp: Annotated[
        str | None, typer.Option(help="Attach to Chrome; also accepted after command arguments")
    ] = None,
    keep_open: Annotated[
        bool, typer.Option("--keep-open", help="Keep the browser and final tabs for inspection")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    concurrency: Annotated[int, typer.Option(min=1)] = 1,
    stop_on_error: Annotated[bool, typer.Option()] = False,
    version: Annotated[bool, typer.Option(callback=version_callback, is_eager=True)] = False,
) -> None:
    configuration = load_config(config or config_path(), required=config is not None)
    accounts = load_accounts(accounts_file) if accounts_file else []
    if account and accounts_file:
        raise OperationError("INVALID_INPUT", "Use either --account or --accounts-file")
    if trace is not None and (accounts_file is not None or authenticate):
        raise OperationError(
            "INVALID_INPUT", "Use traces for one operation without account batching "
            "or authentication setup"
        )
    if (cdp is not None or keep_open) and (accounts_file is not None or authenticate):
        raise OperationError(
            "INVALID_INPUT", "Use browser debugging for one operation without account batching "
            "or authentication setup",
        )
    if operation_id and (accounts_file is not None or authenticate):
        raise OperationError(
            "INVALID_INPUT",
            "Use an operation ID for one operation; "
            "run authentication and account batches separately",
        )
    runtime = ExecutionRuntime(
        configuration=configuration,
        root=data_dir,
        settings=dict(
            account_source=account_source,
            proxy=proxy,
            proxy_source=proxy_source,
            route_intent=route_intent,
            step_timeout=step_timeout,
        ),
        diagnostics=lambda message: typer.echo(message, err=True),
        operation_id=operation_id,
        artifact_policy=ArtifactPolicy(summary=summary, trace=trace),
        browser_debug=BrowserDebugPolicy(cdp=cdp, keep_open=keep_open),
    )
    ctx.obj = CommandOptions(
        session, account, accounts, authenticate, json_output, concurrency, stop_on_error, runtime
    )


@modules_app.command("list")
def list_modules(ctx: typer.Context) -> None:
    options: CommandOptions = ctx.find_root().obj
    require_no_trace(options)

    async def inspect() -> list[str]:
        return sites.names()

    names = asyncio.run(options.runtime.artifacts.run(
        inspect, site=None, operation="modules.list", session=None,
    ))
    typer.echo(
        dumps(dict(ok=True, site=None, operation="modules.list", session=None, data=names))
        if options.json
        else "\n".join(names)
    )


def execute_site(
    ctx: click.Context,
    site: str,
    operation: str,
    call: Callable[[object], Awaitable[object]],
    *,
    client_options: dict[str, object] | None = None,
) -> None:
    options: CommandOptions = ctx.find_root().obj
    definition = sites.load(site)

    async def perform(account: SuppliedAccount | None) -> object:
        session = account.session if account and account.session else options.session
        client = definition.client_factory(
            runtime=options.runtime, session=session, account=account, **(client_options or {})
        )
        try:
            if options.authenticate:
                if definition.prepare_account is None:
                    raise OperationError("AUTH_UNSUPPORTED", "Site has no authentication hook")
                await definition.prepare_account(client)
            return await call(client)
        except OperationError:
            raise
        except Exception as exc:
            binding = definition.operations.get(operation)
            if binding and binding.error_adapter:
                raise binding.error_adapter(exc) from exc
            raise

    async def run() -> object:
        if options.accounts:
            return await options.runtime.run_many(
                options.accounts,
                site,
                perform,
                concurrency=options.concurrency,
                stop_on_error=options.stop_on_error,
            )
        account = (
            SuppliedAccount(site, options.account, session=options.session)
            if options.account
            else None
        )
        return await perform(account)

    result = asyncio.run(options.runtime.artifacts.run(
        run, site=site, operation=operation, session=None if options.accounts else options.session,
    ))
    ok = result.ok if isinstance(result, BatchResult) else True
    typer.echo(
        dumps(dict(ok=ok, site=site, operation=operation, session=options.session, data=result))
    )
    if not ok:
        raise typer.Exit(1)


def main() -> None:
    try:
        result = app(standalone_mode=False)
        if isinstance(result, int) and result:
            raise SystemExit(result)
    except OperationError as exc:
        typer.echo(dumps(dict(ok=False, error=exc.as_dict())))
        status = (
            exc.exit_code
            if exc.exit_code is not None
            else (2 if exc.code == "INVALID_INPUT" else 1)
        )
        raise SystemExit(status) from None
    except click.ClickException as exc:
        if "--json" in sys.argv:
            typer.echo(
                dumps(
                    dict(
                        ok=False,
                        error=OperationError(
                            "INVALID_INPUT", "Invalid command arguments"
                        ).as_dict(),
                    )
                )
            )
        else:
            exc.show()
        raise SystemExit(2) from None
    except click.exceptions.Exit as exc:
        raise SystemExit(exc.exit_code) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception:
        typer.echo(
            dumps(
                dict(
                    ok=False,
                    error=OperationError(
                        "INTERNAL", "Operation failed; inspect site diagnostics", outcome="unknown"
                    ).as_dict(),
                )
            )
        )
        raise SystemExit(1) from None
