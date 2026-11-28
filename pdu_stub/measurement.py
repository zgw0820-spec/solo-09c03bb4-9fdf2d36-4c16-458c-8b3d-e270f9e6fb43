"""Time-based simulation of a single shared current recorder.

A measurement session replays a configurable list of sample currents,
starting when the outlet goes live. When every sample has been replayed the
recorder detaches (the session is *finalizing*) and, after an optional
report delay, the measured peak becomes readable (*ready*). A session can be
interrupted — by configuration or because a newer command superseded it —
which means there is no valid peak.

This module is deliberately free of web-framework imports so it can be
unit-tested and reused directly.
"""

from __future__ import annotations

from dataclasses import dataclass

WAITING_START = "waiting_start"
SAMPLING = "sampling"
FINALIZING = "finalizing"
READY = "ready"
INTERRUPTED = "interrupted"

#: Session states in which the shared recorder is still attached.
RECORDER_ATTACHED = frozenset({WAITING_START, SAMPLING})

#: Inrush profile used when an outlet does not configure its own samples.
DEFAULT_SAMPLE_AMPS = [1.1, 4.6, 8.9, 5.4, 2.8]


@dataclass
class MeasurementSession:
    """One recorder attachment, tied to a single power-on command."""

    command_id: str
    outlet_id: str
    created_at: float
    # Monotonic time at which the outlet goes live and sampling starts.
    start_at: float
    sample_amps: list[float]
    sample_interval_s: float
    # Extra delay after sampling ends before the peak report is readable.
    peak_report_delay_s: float = 0.0
    # If set, sampling is interrupted after this many samples.
    interrupt_after_samples: int | None = None
    interrupted: bool = False
    interrupt_reason: str | None = None
    # Frozen sample count at the moment of an event-driven interruption.
    samples_taken: int = 0

    @property
    def end_at(self) -> float:
        """When the last sample has been replayed."""
        return self.start_at + len(self.sample_amps) * self.sample_interval_s

    @property
    def report_at(self) -> float:
        """When the peak report becomes readable."""
        return self.end_at + self.peak_report_delay_s


def interrupt(session: MeasurementSession, now: float, reason: str) -> None:
    """Cut a session short: no valid peak will be reported."""
    if session.interrupted:
        return
    session.interrupted = True
    session.interrupt_reason = reason
    session.samples_taken = _samples_done(session, now)


def _samples_done(session: MeasurementSession, now: float) -> int:
    if now < session.start_at:
        return 0
    done = int((now - session.start_at) // session.sample_interval_s)
    return min(done, len(session.sample_amps))


def session_status(session: MeasurementSession, now: float) -> dict:
    """Snapshot of one session.

    ``recorder_held`` is True while the shared recorder stays attached to
    this session's outlet. The peak is only present in the ``ready`` state;
    an interrupted session never reports one.
    """
    total = len(session.sample_amps)
    status = {
        "command_id": session.command_id,
        "outlet_id": session.outlet_id,
        "total_samples": total,
        "sample_count": 0,
        "recorder_held": False,
        "peak_amps": None,
        "reason": None,
    }
    if session.interrupted:
        status.update(
            state=INTERRUPTED,
            sample_count=session.samples_taken,
            reason=session.interrupt_reason,
        )
        return status
    if now < session.start_at:
        status.update(state=WAITING_START, recorder_held=True)
        return status
    done = int((now - session.start_at) // session.sample_interval_s)
    if (
        session.interrupt_after_samples is not None
        and done >= session.interrupt_after_samples
    ):
        taken = min(session.interrupt_after_samples, total)
        status.update(
            state=INTERRUPTED,
            sample_count=taken,
            reason=f"sampling interrupted after {taken} samples",
        )
        return status
    if done < total:
        status.update(state=SAMPLING, recorder_held=True, sample_count=done)
        return status
    if now < session.report_at:
        status.update(state=FINALIZING, sample_count=total)
        return status
    status.update(
        state=READY,
        sample_count=total,
        peak_amps=max(session.sample_amps) if session.sample_amps else 0.0,
    )
    return status
