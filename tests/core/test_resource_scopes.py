import asyncio

import pytest

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SecretValue, SessionKey
from website_cli.resource_scopes import ResourceScope
from website_cli.resources import ProvidedResources, ResourceAssignment
from website_cli.sessions.models import BrowserInstance


class Owner:
    id = "fixture"

    async def adopt(self, scope):
        pass

    async def close(self, scope):
        pass


async def test_worker_proxy_reuses_assignment_but_never_supplies_an_account(tmp_path):
    released, reported = [], []

    class Provider(ProvidedResources):
        async def acquire(self, request):
            raise AssertionError("Duplicate acquisition")

        async def release(self, assignment):
            released.append(assignment)

        async def report(self, assignment, observation):
            reported.append(observation)

    provider = Provider({})
    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", provider=provider
    )
    assignment = ResourceAssignment(proxy=SecretValue("socks5://fixture"))
    scope = ResourceScope(assignment, provider, "echo", None, "worker", Owner())

    async def local(ctx):
        assert ctx.assignment.account is None
        assert ctx.assignment.proxy == assignment.proxy
        return 7

    for name in ["one", "two"]:
        assert (
            await runtime.invoke(
                OperationSpec("echo", "say"),
                {},
                session=SessionKey("echo", name),
                resource_scope=scope,
                local_call=local,
            )
            == 7
        )
    assert released == [] and len(reported) == 2
    await scope.aclose()
    await scope.aclose()
    assert released == [assignment]


async def test_foreign_task_and_host_rejection_precede_allocation(tmp_path):
    scope = ResourceScope(ResourceAssignment(), ProvidedResources({}), "echo", None, "job", Owner())
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")

    async def call():
        async with runtime.operation(
            OperationSpec("echo", "say"), SessionKey("echo"), resource_scope=scope
        ):
            raise AssertionError("Acquired")

    with pytest.raises(OperationError, match="another task"):
        await asyncio.create_task(call())
    runtime.host_local = True
    with pytest.raises(OperationError) as caught:
        await call()
    assert caught.value.code == "RESOURCE_SCOPE_UNSUPPORTED"


async def test_all_bound_browsers_hold_route_and_transfer_does_not_release():
    released = []

    class Provider(ProvidedResources):
        async def release(self, assignment):
            released.append(assignment)

    scope = ResourceScope(ResourceAssignment(), Provider({}), "echo", None, "session", Owner())
    browsers = [
        BrowserInstance(str(i), "chrome", endpoint=f"http://localhost:{9000 + i}") for i in range(2)
    ]
    for browser in browsers:
        await scope.bind(browser)
    continuing_owner = Owner()
    await scope.transfer_to(continuing_owner)
    assert released == [] and len(scope.consumers) == 2
    await scope.aclose()  # The previous owner's finalizer relinquishes responsibility.
    assert released == [] and not scope.closed
    await scope.claim(continuing_owner)
    await scope.unbind(browsers[0])
    with pytest.raises(OperationError) as caught:
        await scope.aclose()
    assert caught.value.code == "RESOURCE_IN_USE" and released == []
    await scope.unbind(browsers[1])
    await scope.aclose()
    assert len(released) == 1


async def test_uncertain_adoption_preserves_allocation():
    class FailingOwner(Owner):
        async def adopt(self, scope):
            raise OSError("handoff failed")

    scope = ResourceScope(ResourceAssignment(), ProvidedResources({}), "echo", None, "job", Owner())
    original = scope.owner
    with pytest.raises(OSError):
        await scope.transfer_to(FailingOwner())
    assert scope.owner is original and scope.unresolved and not scope.closed
    with pytest.raises(OperationError):
        await scope.aclose()


async def test_confirmed_handoff_to_another_task_preserves_route_until_owner_finishes():
    transferred, finish = asyncio.Event(), asyncio.Event()
    releases = []

    class Provider(ProvidedResources):
        async def release(self, assignment):
            releases.append(assignment)

    class ContinuingOwner(Owner):
        async def adopt(self, scope):
            transferred.set()

        async def close(self, scope):
            for instance in scope.consumers:
                await scope.unbind(instance)

    owner = ContinuingOwner()
    scope = ResourceScope(ResourceAssignment(), Provider({}), "echo", None, "worker", Owner())
    await scope.bind(BrowserInstance("persistent", "chrome", endpoint="http://localhost:9090"))

    async def continuing_task():
        await transferred.wait()
        await scope.claim(owner)
        await finish.wait()
        await scope.aclose()

    task = asyncio.create_task(continuing_task())
    await scope.transfer_to(owner)
    await scope.aclose()
    assert releases == [] and not scope.closed
    finish.set()
    await task
    assert len(releases) == 1 and scope.closed
