import pytest

from website_cli import ExecutionRuntime, OperationReceipt, OperationSpec, SessionKey


async def test_caller_identity_reaches_dispatcher_and_status_is_read_only(tmp_path):
    calls = []

    class Dispatcher:
        def routes(self, request):
            return True

        async def invoke(self, spec, arguments, request):
            calls.append(request.operation_id)
            return "value"

        async def operation_status(self, identifier, request):
            return OperationReceipt(
                identifier,
                request.site,
                request.session.name,
                "contract.write",
                "completed",
                "unknown",
            )

    runtime = ExecutionRuntime(root=tmp_path, dispatcher=Dispatcher())
    key = SessionKey("contract", "work")
    assert (
        await runtime.invoke(
            OperationSpec("contract", "write"), {}, session=key, operation_id="original-request"
        )
        == "value"
    )
    receipt = await runtime.operation_status("original-request", session=key)
    assert receipt.state == "completed" and receipt.outcome == "unknown"
    assert calls == ["original-request"]


@pytest.mark.parametrize("identifier", ["", "a b", "../request", "x" * 129])
async def test_invalid_operation_id_is_rejected_before_dispatch(tmp_path, identifier):
    from website_cli import OperationError

    runtime = ExecutionRuntime(root=tmp_path)
    with pytest.raises(OperationError) as error:
        await runtime.invoke(
            OperationSpec("contract", "write"),
            {},
            session=SessionKey("contract"),
            operation_id=identifier,
        )
    assert error.value.code == "INVALID_INPUT"
