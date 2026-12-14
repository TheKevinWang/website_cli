from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ..errors import OperationError
from ..runtime import OperationContext
from ..sessions.coordination import Coordinator, physical_keys
from .protocol import BrowserHandle


class BorrowedBrowserManager:
    borrowed = True

    def __init__(
        self, handle: BrowserHandle, coordination_key: str, coordinator: Coordinator | None = None
    ) -> None:
        if not coordination_key:
            raise OperationError(
                "RESOURCE_IDENTITY_UNVERIFIED", "Borrowed tab needs a coordination key"
            )
        self.handle = handle
        self.key = coordination_key
        self.coordinator = coordinator or Coordinator()

    @asynccontextmanager
    async def connect(self, context: OperationContext) -> AsyncIterator[BrowserHandle]:
        async with self.coordinator.hold(
            physical_keys(self.handle.instance, explicit=self.key),
            timeout=context.settings.timeout,
        ):
            yield self.handle
