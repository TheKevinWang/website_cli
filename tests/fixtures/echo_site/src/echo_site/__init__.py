import asyncio
from dataclasses import dataclass
from urllib.parse import urlsplit

import typer

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SessionKey, SuppliedAccount
from website_cli.cli import execute_site
from website_cli.operations import OperationBinding
from website_cli.registry import SiteDefinition


@dataclass(frozen=True)
class EchoResult:
    value: str
    account: str | None


class EchoClient:
    def __init__(self, *, runtime: ExecutionRuntime | None = None, session="default", account=None):
        self.runtime = runtime or ExecutionRuntime()
        self.session = SessionKey("echo", session)
        self.account: SuppliedAccount | None = account

    async def browser(self, url: str) -> object:
        binding = browser_binding()

        async def local(context):
            return await binding.local_call(context, {"url": url})

        return await self.runtime.invoke(
            binding.spec,
            {"url": url},
            session=self.session,
            account=self.account,
            local_call=local,
            binding=binding,
        )

    async def say(self, value: str) -> EchoResult:
        async def local(ctx):
            return EchoResult(value, ctx.assignment.account.key if ctx.assignment.account else None)

        return await self.runtime.invoke(
            OperationSpec("echo", "say"),
            {"value": value},
            session=self.session,
            account=self.account,
            local_call=local,
        )

    async def jobs(self, count: int = 4, workers: int = 2) -> object:
        if not 0 <= count <= 1000 or workers < 1:
            raise OperationError("INVALID_INPUT", "Invalid job count or worker count")

        async def local(ctx):
            async def process(item, worker):
                await asyncio.sleep((count - item) * 0.001)
                # Each child acquires its own scope; the parent is an orchestrator.
                value = await EchoClient(
                    runtime=self.runtime, session=f"job-{item}", account=self.account
                ).say(str(item))
                return value.value

            result = await self.runtime.run_jobs(range(count), process, concurrency=workers)
            return [
                {"index": row.index, "status": row.status, "value": row.data}
                for row in result.results
            ]

        return await self.runtime.invoke(
            OperationSpec("echo", "jobs", orchestrates=True),
            {"count": count, "workers": workers},
            session=self.session,
            local_call=local,
        )

    async def browser_batches(self, url: str):
        binding = stream_binding()

        async def local(context):
            async for item in binding.stream_call(context, {"url": url}):
                yield item

        iterator = self.runtime.invoke_stream(
            binding.spec,
            {"url": url},
            session=self.session,
            account=self.account,
            local_call=local,
            binding=binding,
        )
        try:
            async for item in iterator:
                yield item
        finally:
            await iterator.aclose()


def register_cli():
    app = typer.Typer()

    @app.command()
    def browser(ctx: typer.Context, url: str):
        async def call(client):
            return await client.browser(url)

        execute_site(ctx, "echo", "browser", call)

    @app.command()
    def say(ctx: typer.Context, value: str):
        async def call(client):
            return await client.say(value)

        execute_site(ctx, "echo", "say", call)

    @app.command()
    def jobs(ctx: typer.Context, count: int = 4, workers: int = 2):
        async def call(client):
            return await client.jobs(count, workers)

        execute_site(ctx, "echo", "jobs", call)

    @app.command()
    def batches(ctx: typer.Context, url: str):
        async def call(client):
            result = []
            iterator = client.browser_batches(url)
            try:
                async for batch in iterator:
                    nested = await client.browser(url)

                    async def foreign():
                        return await client.browser(url)

                    try:
                        await asyncio.create_task(foreign())
                    except OperationError as error:
                        assert error.code == "NESTED_TASK_OWNERSHIP"
                    else:
                        raise AssertionError("Foreign task inherited stream authority")
                    result.append({"batch": batch, "nested": nested})
            finally:
                await iterator.aclose()
            return result

        execute_site(ctx, "echo", "batches", call)

    @app.callback()
    def callback():
        pass

    return app


def definition():
    return SiteDefinition(
        "echo",
        EchoClient,
        register_cli,
        operations={"browser": browser_binding(), "browser_batches": stream_binding()},
    )


def browser_binding():
    spec = OperationSpec(
        "echo", "browser", requires_browser=True, resource_needs=frozenset({"browser", "proxy"})
    )

    async def local(context, arguments):
        url = arguments.get("url")
        if (
            not isinstance(url, str)
            or urlsplit(url).scheme != "http"
            or urlsplit(url).hostname != "website-cli-fixture.invalid"
        ):
            raise OperationError(
                "INVALID_INPUT", "Browser fixture requires its controlled HTTP origin"
            )
        if context.browser is None:
            raise OperationError("HOST_CONTEXT_INCOMPATIBLE", "Browser fixture has no owned handle")
        await context.browser.navigate(url)
        result = await context.browser.evaluate_json(
            "({title:document.title,body:document.body.innerText})"
        )
        return {
            "page": result,
            "browser_pid": context.browser.instance.pid,
            "account": context.assignment.account.key if context.assignment.account else None,
        }

    return OperationBinding(spec, local)


def stream_binding():
    spec = OperationSpec(
        "echo",
        "browser_batches",
        requires_browser=True,
        resource_needs=frozenset({"browser", "proxy"}),
    )

    async def local(context, arguments):
        raise OperationError("INVALID_INPUT", "Use the stream API")

    async def iterate(context, arguments):
        binding = browser_binding()
        for index in range(2):
            yield {"index": index, "value": await binding.local_call(context, arguments)}

    return OperationBinding(spec, local, stream_call=iterate)
