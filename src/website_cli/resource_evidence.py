"""Bounded request facts for resource policies; never response bodies or secrets."""

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class ResourceEvidence:
    http_status: int = 0
    error_kind: str = ""
    business_code: str = ""
    markers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.http_status) is not int or not 0 <= self.http_status <= 999:
            raise ValueError("HTTP status must be an integer from 0 to 999")
        if not isinstance(self.error_kind, str) or self.error_kind not in {
            "",
            "timeout",
            "conn_refused",
            "conn_reset",
            "tls",
            "dns",
            "proxy_auth",
            "other",
        }:
            raise ValueError("Unsupported resource transport error")
        if (
            not isinstance(self.business_code, str)
            or len(self.business_code.encode("utf-8")) > 256
            or not isinstance(self.markers, tuple)
            or len(self.markers) > 64
            or any(
                not isinstance(marker, str) or not 1 <= len(marker.encode("utf-8")) <= 128
                for marker in self.markers
            )
        ):
            raise ValueError("Invalid bounded resource evidence")

    def as_dict(self) -> dict[str, object]:
        return {**asdict(self), "markers": list(self.markers)}

    @classmethod
    def from_dict(cls, value: object) -> "ResourceEvidence | None":
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) != {
            "http_status",
            "error_kind",
            "business_code",
            "markers",
        }:
            raise ValueError("Invalid resource evidence frame")
        status, error, business, markers = (
            value["http_status"],
            value["error_kind"],
            value["business_code"],
            value["markers"],
        )
        if (
            type(status) is not int
            or not isinstance(error, str)
            or not isinstance(business, str)
            or not isinstance(markers, list)
            or any(not isinstance(marker, str) for marker in markers)
        ):
            raise ValueError("Invalid resource evidence values")
        return cls(status, error, business, tuple(markers))
