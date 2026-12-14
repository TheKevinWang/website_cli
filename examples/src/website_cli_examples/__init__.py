"""Read operations demonstrating HTTP and browser site integrations."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated

import httpx
import typer

from website_cli import ExecutionRuntime, OperationError, SuppliedAccount
from website_cli.cli import execute_site
from website_cli.operations import OperationBinding, OperationSpec
from website_cli.registry import SiteDefinition
from website_cli.resource_evidence import ResourceEvidence
from website_cli.runtime import OperationContext
from website_cli.sessions.models import SessionKey

HN_API = "https://hacker-news.firebaseio.com/v0"
QUOTES = "https://quotes.toscrape.com/scroll"


@dataclass(frozen=True)
class Story:
    id: int
    title: str
    url: str
    score: int
    comments: int


@dataclass(frozen=True)
class Quote:
    text: str
    author: str
    tags: list[str]


class Limit:
    def decode(self, arguments: object) -> dict[str, int]:
        limit = arguments.get("limit") if isinstance(arguments, Mapping) else None
        if type(limit) is not int or not 1 <= limit <= 50:
            raise OperationError("INVALID_INPUT", "Limit must be between 1 and 50")
        return {"limit": limit}

    def encode(self, value: object) -> dict[str, int]:
        return self.decode(value)


async def top(
    context: OperationContext, arguments: Mapping[str, object]
) -> list[Story]:
    limit = Limit().decode(arguments)["limit"]
    proxy = context.assignment.proxy
    try:
        async with httpx.AsyncClient(
            proxy=proxy.value if proxy else None,
            trust_env=proxy is None and context.settings.route_intent == "inherit",
            timeout=10,
        ) as http:
            response = await http.get(f"{HN_API}/topstories.json")
            response.raise_for_status()
            ids = response.json()[:limit]
            results: list[Story] = []
            for item_id in ids:
                response = await http.get(f"{HN_API}/item/{item_id}.json")
                response.raise_for_status()
                item = response.json()
                if (
                    not isinstance(item, dict)
                    or item.get("dead")
                    or item.get("deleted")
                ):
                    continue
                results.append(
                    Story(
                        item_id,
                        item["title"],
                        item.get("url")
                        or f"https://news.ycombinator.com/item?id={item_id}",
                        item.get("score", 0),
                        item.get("descendants", 0),
                    )
                )
            context.report_resource_evidence(
                ResourceEvidence(http_status=response.status_code)
            )
            return results
    except httpx.HTTPStatusError as exc:
        context.report_resource_evidence(
            ResourceEvidence(http_status=exc.response.status_code)
        )
        raise OperationError(
            "SITE_REQUEST_FAILED", "Hacker News returned an HTTP error"
        ) from None
    except (httpx.RequestError, ValueError, TypeError, KeyError):
        raise OperationError(
            "SITE_REQUEST_FAILED", "Could not read the Hacker News feed"
        ) from None


_SCAN_QUOTES = r"""
Array.from(document.querySelectorAll('.quote'), item => ({
  text: item.querySelector('.text')?.textContent?.trim(),
  author: item.querySelector('.author')?.textContent?.trim(),
  tags: Array.from(item.querySelectorAll('.tag'), tag => tag.textContent.trim())
}))
"""


async def quotes(
    context: OperationContext, arguments: Mapping[str, object]
) -> list[Quote]:
    limit = Limit().decode(arguments)["limit"]
    browser = context.browser
    if browser is None:
        raise OperationError(
            "BROWSER_UNAVAILABLE", "Install one of the public browser backends"
        )
    await browser.navigate(QUOTES)
    try:
        async with asyncio.timeout(20):
            while True:
                rows = await browser.evaluate_json(_SCAN_QUOTES, world="main")
                if not isinstance(rows, list):
                    raise OperationError(
                        "SITE_CHANGED", "Could not read the quote list"
                    )
                if len(rows) >= limit:
                    results = []
                    for item in rows[:limit]:
                        if not isinstance(item, dict):
                            raise OperationError("SITE_CHANGED", "Invalid quote data")
                        tags = item.get("tags")
                        if not isinstance(tags, list):
                            raise OperationError("SITE_CHANGED", "Invalid tags")
                        results.append(
                            Quote(str(item["text"]), str(item["author"]), [str(t) for t in tags])
                        )
                    return results
                await browser.evaluate_json(
                    "(() => { window.scrollTo(0, document.body.scrollHeight); return null; })()",
                    world="main",
                )
                await asyncio.sleep(0.25)
    except TimeoutError:
        raise OperationError(
            "SITE_TIMEOUT", "The quote list did not load in time"
        ) from None


HN_TOP = OperationBinding(
    OperationSpec("hn", "top", resource_needs=frozenset({"proxy"})),
    top,
    argument_codec=Limit(),
)
QUOTES_LIST = OperationBinding(
    OperationSpec(
        "quotes",
        "list",
        requires_browser=True,
        resource_needs=frozenset({"browser", "proxy"}),
    ),
    quotes,
    argument_codec=Limit(),
)


class ExampleClient:
    def __init__(
        self,
        binding: OperationBinding,
        runtime: ExecutionRuntime,
        session: SessionKey,
        account: SuppliedAccount | None = None,
    ):
        self.binding = binding
        self.runtime = runtime
        self.session = session
        self.account = account

    async def run(self, limit: int = 10, *, account: SuppliedAccount | None = None) -> object:
        return await self.runtime.execute(
            self.binding, {"limit": limit}, session=self.session, account=account or self.account
        )


def _site(
    name: str, command: str, binding: OperationBinding, help_text: str
) -> SiteDefinition:
    app = typer.Typer(help=help_text)

    def make_client(
        *,
        runtime: ExecutionRuntime | None = None,
        session: str | SessionKey = "default",
        account: SuppliedAccount | None = None,
    ) -> ExampleClient:
        key = session if isinstance(session, SessionKey) else SessionKey(name, session)
        return ExampleClient(binding, runtime or ExecutionRuntime(), key, account)

    @app.callback()
    def group() -> None:
        pass

    @app.command(command)
    def operation(
        ctx: typer.Context, limit: Annotated[int, typer.Option(min=1, max=50)] = 10
    ) -> None:
        async def call(client: object) -> object:
            if not isinstance(client, ExampleClient):
                raise TypeError("Expected the registered example client")
            return await client.run(limit)

        execute_site(ctx, name, command, call)

    return SiteDefinition(name, make_client, lambda: app, operations={command: binding})


def hn_site() -> SiteDefinition:
    return _site(
        "hn", "top", HN_TOP, "Read top stories from the public Hacker News API."
    )


def quotes_site() -> SiteDefinition:
    return _site("quotes", "list", QUOTES_LIST, "Read quotes using a real browser.")
