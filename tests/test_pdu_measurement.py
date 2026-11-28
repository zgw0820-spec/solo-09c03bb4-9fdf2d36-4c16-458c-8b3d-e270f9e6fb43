"""Unit tests for the recorder session simulation (pure, no web framework)."""

from __future__ import annotations

from pdu_stub.measurement import (
    FINALIZING,
    INTERRUPTED,
    READY,
    SAMPLING,
    WAITING_START,
    MeasurementSession,
    interrupt,
    session_status,
)


def make_session(**overrides) -> MeasurementSession:
    defaults = {
        "command_id": "cmd-1",
        "outlet_id": "A1",
        "created_at": 0.0,
        "start_at": 1.0,
        "sample_amps": [1.0, 9.2, 4.0],
        "sample_interval_s": 0.5,
    }
    defaults.update(overrides)
    return MeasurementSession(**defaults)


def test_waits_for_outlet_to_go_live() -> None:
    session = make_session()
    status = session_status(session, 0.5)
    assert status["state"] == WAITING_START
    assert status["recorder_held"] is True
    assert status["sample_count"] == 0
    assert status["peak_amps"] is None


def test_samples_replay_then_peak_is_max() -> None:
    session = make_session()
    status = session_status(session, 1.6)
    assert status["state"] == SAMPLING
    assert status["recorder_held"] is True
    assert status["sample_count"] == 1

    # 3 samples * 0.5 s -> done at t=2.5, no report delay.
    status = session_status(session, 2.5)
    assert status["state"] == READY
    assert status["recorder_held"] is False
    assert status["peak_amps"] == 9.2


def test_report_delay_keeps_session_finalizing() -> None:
    session = make_session(peak_report_delay_s=1.0)
    # Sampling ends at 2.5, report readable at 3.5.
    status = session_status(session, 3.0)
    assert status["state"] == FINALIZING
    assert status["recorder_held"] is False
    assert status["peak_amps"] is None

    status = session_status(session, 3.5)
    assert status["state"] == READY
    assert status["peak_amps"] == 9.2


def test_interrupt_after_samples_gives_no_valid_peak() -> None:
    session = make_session(interrupt_after_samples=2)
    status = session_status(session, 2.0)
    assert status["state"] == INTERRUPTED
    assert status["recorder_held"] is False
    assert status["sample_count"] == 2
    assert status["peak_amps"] is None
    assert "interrupted" in status["reason"]


def test_event_interrupt_freezes_sample_count() -> None:
    session = make_session()
    interrupt(session, 1.7, "superseded by command cmd-2")
    status = session_status(session, 5.0)
    assert status["state"] == INTERRUPTED
    assert status["sample_count"] == 1
    assert status["peak_amps"] is None
    assert status["reason"] == "superseded by command cmd-2"

    # Interrupting twice keeps the first verdict.
    interrupt(session, 6.0, "again")
    assert session_status(session, 7.0)["reason"] == "superseded by command cmd-2"


def test_interrupt_before_start_reports_zero_samples() -> None:
    session = make_session()
    interrupt(session, 0.2, "pulled")
    status = session_status(session, 10.0)
    assert status["state"] == INTERRUPTED
    assert status["sample_count"] == 0


def test_empty_sample_list_reports_zero_peak() -> None:
    session = make_session(sample_amps=[])
    status = session_status(session, 2.0)
    assert status["state"] == READY
    assert status["peak_amps"] == 0.0
