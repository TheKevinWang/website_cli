import asyncio

import pytest

from website_cli import (
    ExecutionRuntime,
    OperationError,
    OperationSpec,
    ResourceEvidence,
    SessionKey,
)
from website_cli.operations import OperationBinding


async def invoke(runtime, binding):
    async def local(context):
        return await binding.local_call(context, {})

    return await runtime.invoke(
        binding.spec, {}, session=SessionKey("fixture"), local_call=local, binding=binding
    )


@pytest.mark.parametrize("failed", [False, True])
async def test_explicit_request_evidence_reaches_resource_observation(tmp_path, failed):
    evidence = ResourceEvidence(http_status=403, markers=("proxy_ip_banned",))

    async def handler(context, arguments):
        if failed:
            raise OperationError("PROXY_REJECTED", "IP rejected", resource_evidence=evidence)
        context.report_resource_evidence(evidence)
        return "observed"

    binding = OperationBinding(OperationSpec("fixture", "check"), handler)
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    if failed:
        with pytest.raises(OperationError) as caught:
            await invoke(runtime, binding)
        assert caught.value.outcome == "unknown"
        assert ResourceEvidence.from_dict(caught.value.as_dict()["resource_evidence"]) == evidence
    else:
        assert await invoke(runtime, binding) == "observed"
    assert runtime.observations[-1].resource_evidence == evidence


async def test_adapted_error_evidence_and_task_ownership(tmp_path):
    evidence = ResourceEvidence(markers=("proxy_ip_banned",))

    async def handler(context, arguments):
        async def foreign_task():
            with pytest.raises(OperationError, match="active operation task"):
                context.report_resource_evidence(evidence)

        await asyncio.create_task(foreign_task())
        try:
            raise ValueError("site error")
        except ValueError as error:
            raise adapt(error) from error

    def adapt(error):
        return OperationError("REJECTED", "Rejected", resource_evidence=evidence)

    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    binding = OperationBinding(
        OperationSpec("fixture", "check"),
        handler,
        error_adapter=adapt,
    )
    with pytest.raises(OperationError):
        await invoke(runtime, binding)
    assert runtime.observations[-1].resource_evidence == evidence


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"http_status": True, "error_kind": "", "business_code": "", "markers": []},
        {"http_status": 403, "error_kind": "", "business_code": "", "markers": ["x" * 129]},
        {
            "http_status": 403,
            "error_kind": "",
            "business_code": "",
            "markers": [],
            "body": "private",
        },
    ],
)
def test_evidence_rejects_invalid_or_unbounded_frames(value):
    with pytest.raises(ValueError):
        ResourceEvidence.from_dict(value)


def test_plain_error_and_evidence_free_observation_remain_compatible():
    assert "resource_evidence" not in OperationError("OLD", "Old").as_dict()
    assert ResourceEvidence.from_dict(None) is None
