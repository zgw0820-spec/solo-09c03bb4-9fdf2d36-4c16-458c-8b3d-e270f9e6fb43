from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, model_validator


class OutletState(str, Enum):
    # Accepted, but the branch does not currently have room. No quota is held.
    WAITING_CAPACITY = "waiting_capacity"
    # Capacity fits, but the shared peak recorder is attached to another
    # outlet. Neither quota nor the recorder is held while waiting.
    WAITING_RECORDER = "waiting_recorder"
    # Quota is held at peak current: command sent / acknowledgement pending.
    STARTING = "starting"
    # The acknowledgement was lost or timed out. Quota remains held at peak
    # until the PDU gives positive evidence about what happened.
    ACK_TIMEOUT = "ack_timeout"
    # Outlet is confirmed on. Quota is now counted at steady current.
    STABLE = "stable"
    # The PDU confirmed the command was not executed and is terminal. All quota
    # has been returned.
    RELEASED_NOT_EXECUTED = "released_not_executed"


# States in which a duplicate request must return the original progress.
ACTIVE_STATES = frozenset(
    {
        OutletState.WAITING_CAPACITY,
        OutletState.WAITING_RECORDER,
        OutletState.STARTING,
        OutletState.ACK_TIMEOUT,
        OutletState.STABLE,
    }
)
TRANSIENT_STATES = frozenset({OutletState.STARTING, OutletState.ACK_TIMEOUT})
WAITING_STATES = frozenset(
    {OutletState.WAITING_CAPACITY, OutletState.WAITING_RECORDER}
)


class MeasurementState(str, Enum):
    # The power-on request did not ask for a peak measurement.
    NOT_REQUESTED = "not_requested"
    # Measurement requested but the command has not been issued yet (waiting
    # for branch capacity or for the shared recorder).
    PENDING = "pending"
    # The recorder is attached and samples are being taken (or the outlet has
    # not come live yet).
    SAMPLING = "sampling"
    # Sampling has ended and the recorder is already free, but the peak
    # report has not been delivered yet.
    FINALIZING = "finalizing"
    # The measured peak is available.
    READY = "ready"
    # Sampling was cut short: there is no valid peak for this command.
    INTERRUPTED = "interrupted"
    # The command was confirmed terminal and never executed, so no
    # measurement ever ran.
    NOT_EXECUTED = "not_executed"
    # The command was issued but there is no positive evidence about the
    # measurement session yet (e.g. the acknowledgement was lost).
    UNKNOWN = "unknown"


# Measurement states after which the shared recorder may be handed over.
RECORDER_FREE_MEASUREMENT_STATES = frozenset(
    {
        MeasurementState.FINALIZING,
        MeasurementState.READY,
        MeasurementState.INTERRUPTED,
        MeasurementState.NOT_EXECUTED,
    }
)
# Measurement states the reconciler keeps polling the PDU for.
OPEN_MEASUREMENT_STATES = frozenset(
    {
        MeasurementState.SAMPLING,
        MeasurementState.FINALIZING,
        MeasurementState.UNKNOWN,
    }
)
# Terminal measurement states: absorbing once reached, never overwritten by
# a stale poll that was issued before the state settled.
FINAL_MEASUREMENT_STATES = frozenset(
    {
        MeasurementState.READY,
        MeasurementState.INTERRUPTED,
        MeasurementState.NOT_EXECUTED,
    }
)


class LimitUpdate(BaseModel):
    limit_amps: float = Field(gt=0, allow_inf_nan=False)


class PowerOnRequest(BaseModel):
    peak_amps: float = Field(gt=0, allow_inf_nan=False)
    steady_amps: float = Field(ge=0, allow_inf_nan=False)
    # If the branch is full, wait for quota by default. Setting this to false
    # turns a full branch into an immediate 409 response.
    wait_for_capacity: bool = True
    # Ask the shared recorder to measure the real inrush peak, so the duty
    # officer can check it against the declared peak_amps. A measuring
    # command is only issued once the branch has room AND the recorder is
    # free; while it waits, neither quota nor the recorder is held.
    measure_peak: bool = False

    @model_validator(mode="after")
    def _steady_not_above_peak(self) -> "PowerOnRequest":
        if self.steady_amps > self.peak_amps:
            raise ValueError("steady_amps must be less than or equal to peak_amps")
        return self


class OutletProgress(BaseModel):
    outlet_id: str
    state: OutletState
    attempt: int
    command_id: str
    peak_amps: float
    steady_amps: float
    reserved_amps: float
    ack_received: bool
    outlet_power: str | None = None
    outlet_stable: bool | None = None
    measure_peak: bool = False
    measurement_state: MeasurementState = MeasurementState.NOT_REQUESTED
    measured_peak_amps: float | None = None
    # True when the measured peak is above the declared peak_amps.
    exceeds_declared: bool | None = None
    recorder_held: bool = False
    message: str
    created_at: datetime
    updated_at: datetime
    last_checked_at: datetime | None = None


class MeasurementProgress(BaseModel):
    """Peak-measurement progress for one power-on command, looked up by
    command id."""

    command_id: str
    outlet_id: str
    attempt: int
    measure_peak: bool
    declared_peak_amps: float
    state: MeasurementState
    recorder_held: bool
    measured_peak_amps: float | None = None
    # True when the measured peak exceeds the declared peak_amps.
    exceeds_declared: bool | None = None
    # None = not decided yet; False = no valid peak (interrupted sampling or
    # a command that never executed).
    valid_peak: bool | None = None
    message: str
    updated_at: datetime


class BranchSummary(BaseModel):
    limit_amps: float | None
    used_amps: float
    remaining_amps: float | None
    peak_reserved_amps: float
    steady_reserved_amps: float
    waiting_outlets: list[str]
    waiting_recorder_outlets: list[str] = []
    recorder_busy: bool = False
    recorder_command_id: str | None = None
    recorder_outlet_id: str | None = None
    outlets: list[OutletProgress]
