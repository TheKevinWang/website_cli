"""Use finite leases from TikHub Spinneret's released node API."""

from datetime import UTC, datetime, timedelta
from typing import Any

from spinneret import AsyncClient
from spinneret.models import Outcome, Report

from website_cli import ExecutionRuntime, OperationError, SecretValue, SuppliedAccount
from website_cli.browser.dom import proxy_parts
from website_cli.resources import Observation, ResourceAssignment, ResourceRequest


class SpinneretProvider:
    def __init__(self, runtime: ExecutionRuntime) -> None:
        self.runtime = runtime
        config = runtime.configuration.providers.get("spinneret", {})
        environment = runtime.environment
        token_env = config.get("token_env", "SPINNERET_TOKEN")
        url = config.get("url", environment.get("SPINNERET_URL"))
        token = environment.get(token_env) if isinstance(token_env, str) else None
        if not isinstance(url, str) or not url or not token:
            raise OperationError(
                "PROVIDER_UNAVAILABLE",
                "Configure the Spinneret URL and token environment variable",
            )
        self.url, self.token = url, SecretValue(token)
        self.node = str(
            config.get("node", environment.get("SPINNERET_NODE", "website-cli"))
        )
        self.client = str(config.get("client", "website-cli"))
        self.endpoint_group = str(config.get("endpoint_group", ""))

    def _client(self) -> AsyncClient:
        return AsyncClient(self.url, self.token.value, node=self.node)

    async def acquire(self, request: ResourceRequest) -> ResourceAssignment:
        if (
            request.lifetime != "operation"
            or self.runtime.browser_debug.capabilities
            or not self.runtime.enforce_deadline
        ):
            raise OperationError(
                "CAPABILITY_UNSUPPORTED",
                "Public Spinneret leases require operation-owned resources",
            )
        wants_account = request.account_source == "spinneret"
        wants_proxy = request.proxy_source == "spinneret"
        if (wants_account and request.account is not None) or (
            wants_proxy and request.proxy is not None
        ):
            raise OperationError(
                "INVALID_INPUT", "A Spinneret resource conflicts with a supplied value"
            )
        account = (
            request.account.resolve(self.runtime.environment)
            if request.account
            else None
        )
        uri = "/" + request.site
        try:
            async with self._client() as client:
                grant = await client.acquire(
                    request.site, self.client, uri, endpoint_group=self.endpoint_group
                )
                lease = grant.lease
                try:
                    expires = lease.expires_at
                    latest_safe_start = datetime.now(UTC) + timedelta(
                        seconds=request.operation_timeout + 15
                    )
                    if (
                        not lease.lease_id
                        or expires is None
                        or expires <= latest_safe_start
                    ):
                        raise OperationError(
                            "LEASE_TOO_SHORT",
                            "Spinneret lease needs the operation deadline plus a cleanup margin",
                        )
                    if wants_account:
                        account = self._account(
                            request, grant.credential.values, lease.identity_id
                        )
                    proxy = request.proxy
                    if wants_proxy:
                        if grant.proxy is None or not grant.proxy.url:
                            raise OperationError(
                                "PROVIDER_UNAVAILABLE", "Spinneret returned no proxy"
                            )
                        proxy_parts(grant.proxy.url)
                        proxy = SecretValue(grant.proxy.url)
                    return ResourceAssignment(
                        account,
                        proxy,
                        provider="spinneret",
                        lease_groups=(lease.lease_id,),
                        metadata={"uri": uri},
                    )
                except BaseException:
                    if lease.lease_id:
                        try:
                            await client.release(lease.lease_id)
                        except Exception:
                            self.runtime.diagnostics(
                                "Spinneret rejected lease requires expiry"
                            )
                    raise
        except OperationError:
            raise
        except Exception:
            raise OperationError(
                "PROVIDER_UNAVAILABLE", "Spinneret acquisition failed"
            ) from None

    @staticmethod
    def _account(
        request: ResourceRequest, values: dict[str, Any], identity_id: str
    ) -> SuppliedAccount:
        key = values.get("key", identity_id)
        login = values.get("login")
        secrets = values.get("secrets", {})
        if (
            not isinstance(key, str)
            or not key
            or (login is not None and not isinstance(login, str))
            or not isinstance(secrets, dict)
            or any(
                not isinstance(name, str) or not isinstance(value, str)
                for name, value in secrets.items()
            )
        ):
            raise OperationError(
                "INVALID_INPUT",
                "Spinneret credential must deliver account key, login and string secrets",
            )
        return SuppliedAccount(
            request.site,
            key,
            login,
            request.session.name,
            {name: SecretValue(value) for name, value in secrets.items()},
        )

    async def report(
        self, assignment: ResourceAssignment, observation: Observation
    ) -> None:
        evidence = observation.resource_evidence
        success = observation.outcome == "completed" and observation.error_code is None
        if evidence is None and not success:
            return  # Unknown workflow errors do not establish a target or proxy fault.
        # The SDK validator supplies both timestamps when omitted.
        report = Report(  # type: ignore[call-arg]
            report_id=observation.id,
            lease_id=assignment.lease_groups[0],
            uri=str(assignment.metadata["uri"]),
            http_status=evidence.http_status if evidence else 0,
            error_kind=evidence.error_kind if evidence else "",
            markers=[item for item in evidence.markers if len(item) <= 64][:32]
            if evidence
            else [],
            outcome_hint=Outcome.SUCCESS if success else "",
        )
        async with self._client() as client:
            result = await client.report([report])
            if result.rejected:
                raise OperationError(
                    "RESOURCE_REPORT_FAILED", "Spinneret rejected the operation report"
                )

    async def release(self, assignment: ResourceAssignment) -> None:
        async with self._client() as client:
            await client.release(assignment.lease_groups[0])


def create(runtime: ExecutionRuntime) -> SpinneretProvider:
    return SpinneretProvider(runtime)
