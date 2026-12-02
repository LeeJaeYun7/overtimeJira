from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class Severity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"


CRITICAL_ERRORS = {
    "GroundFailure",
    "HighTemperature",
    "InternalError",
    "PowerMeterFailure",
    "OverCurrentFailure",
    "OverVoltage",
    "WeakSignal",
}

WARNING_ERRORS = {
    "ConnectorLockFailure",
    "EVCommunicationError",
    "ReaderFailure",
    "ResetFailure",
    "UnderVoltage",
    "OtherError",
}

HEARTBEAT_TIMEOUT_SECONDS = 180


@dataclass
class FaultResult:
    is_fault: bool
    severity: Severity | None
    error_code: str | None
    reason: str


def detect_fault(status_notification: dict) -> FaultResult:
    status = status_notification.get("status", "")
    error_code = status_notification.get("errorCode", "NoError")

    if status == "Available":
        return FaultResult(is_fault=False, severity=None, error_code=None, reason="정상")

    if status == "Faulted":
        severity = (
            Severity.CRITICAL if error_code in CRITICAL_ERRORS else Severity.WARNING
        )
        return FaultResult(
            is_fault=True,
            severity=severity,
            error_code=error_code,
            reason=f"OCPP Faulted: {error_code}",
        )

    return FaultResult(is_fault=False, severity=None, error_code=None, reason=f"비고장 상태: {status}")


def detect_heartbeat_timeout(last_heartbeat_at: datetime) -> FaultResult:
    now = datetime.now(timezone.utc)
    elapsed = (now - last_heartbeat_at).total_seconds()

    if elapsed >= HEARTBEAT_TIMEOUT_SECONDS:
        return FaultResult(
            is_fault=True,
            severity=Severity.CRITICAL,
            error_code="HeartbeatTimeout",
            reason=f"Heartbeat {int(elapsed)}초 미수신",
        )

    return FaultResult(is_fault=False, severity=None, error_code=None, reason="Heartbeat 정상")
