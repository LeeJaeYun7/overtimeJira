from datetime import datetime, timedelta, timezone

import pytest

from fault_detector import FaultResult, Severity, detect_fault, detect_heartbeat_timeout


# ── AC1: Faulted + errorCode 조합 ────────────────────────────

class TestFaultedStatus:
    def test_critical_error_is_fault(self):
        result = detect_fault({"status": "Faulted", "errorCode": "HighTemperature"})
        assert result.is_fault is True
        assert result.severity == Severity.CRITICAL
        assert result.error_code == "HighTemperature"

    def test_warning_error_is_fault(self):
        result = detect_fault({"status": "Faulted", "errorCode": "ConnectorLockFailure"})
        assert result.is_fault is True
        assert result.severity == Severity.WARNING

    def test_all_critical_codes_detected(self):
        critical_codes = [
            "GroundFailure", "HighTemperature", "InternalError",
            "PowerMeterFailure", "OverCurrentFailure", "OverVoltage", "WeakSignal",
        ]
        for code in critical_codes:
            result = detect_fault({"status": "Faulted", "errorCode": code})
            assert result.is_fault is True, f"{code} should be detected as fault"
            assert result.severity == Severity.CRITICAL, f"{code} should be CRITICAL"

    def test_unknown_error_code_is_warning(self):
        result = detect_fault({"status": "Faulted", "errorCode": "UnknownError"})
        assert result.is_fault is True
        assert result.severity == Severity.WARNING


# ── AC2: Available → 정상 ────────────────────────────────────

class TestAvailableStatus:
    def test_available_is_not_fault(self):
        result = detect_fault({"status": "Available", "errorCode": "NoError"})
        assert result.is_fault is False
        assert result.severity is None
        assert result.error_code is None

    def test_available_overrides_error_code(self):
        result = detect_fault({"status": "Available", "errorCode": "HighTemperature"})
        assert result.is_fault is False

    def test_charging_status_is_not_fault(self):
        result = detect_fault({"status": "Charging", "errorCode": "NoError"})
        assert result.is_fault is False


# ── AC3: Heartbeat 타임아웃 ───────────────────────────────────

class TestHeartbeatTimeout:
    def test_timeout_over_180s_is_fault(self):
        last = datetime.now(timezone.utc) - timedelta(seconds=200)
        result = detect_heartbeat_timeout(last)
        assert result.is_fault is True
        assert result.severity == Severity.CRITICAL
        assert result.error_code == "HeartbeatTimeout"

    def test_exactly_180s_is_fault(self):
        last = datetime.now(timezone.utc) - timedelta(seconds=180)
        result = detect_heartbeat_timeout(last)
        assert result.is_fault is True

    def test_recent_heartbeat_is_not_fault(self):
        last = datetime.now(timezone.utc) - timedelta(seconds=30)
        result = detect_heartbeat_timeout(last)
        assert result.is_fault is False
