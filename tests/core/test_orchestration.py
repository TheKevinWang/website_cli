import asyncio

from website_cli import ExecutionRuntime, OperationSpec, SessionKey


async def test_orchestrator_children_do_not_inherit_resource_ownership(tmp_path):
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    coordinator = OperationSpec("echo", "batch", orchestrates=True)

    async def local(ctx):
        return ctx.session.name

    async with runtime.operation(coordinator, SessionKey("echo", "default")):
        results = await asyncio.gather(
            *(
                runtime.invoke(
                    OperationSpec("echo", "read"),
                    {},
                    session=SessionKey("echo", str(i)),
                    local_call=local,
                )
                for i in range(3)
            )
        )
    assert results == ["0", "1", "2"]
