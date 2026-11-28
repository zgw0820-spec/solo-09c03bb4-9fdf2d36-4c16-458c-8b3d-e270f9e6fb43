"""A small local PDU stand-in.

It models one relay per outlet and a configurable power-on command, so the
restoration API can be exercised against delayed starts, lost acknowledgements
and rejected commands without any real hardware.

It also models a single shared current recorder: a power-on command with
``measure_peak=true`` attaches the recorder and replays configurable sample
currents from the moment the outlet goes live. Sampling can be interrupted
(a newer command on the same outlet, or a configured sample limit) and the
peak report can be delayed past the end of sampling.

This service is only meant for local development and the Docker Compose demo.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .measurement import (
    DEFAULT_SAMPLE_AMPS,
    RECORDER_ATTACHED,
    MeasurementSession,
    interrupt,
    session_status,
)

Mode = Literal["ok", "delayed", "lost_ack", "rejected", "lost_ack_rejected"]

REJECTED_MODES = ("rejected", "lost_ack_rejected")


class OutletSettings(BaseModel):
    mode: Mode = "ok"
    # How long the power-on endpoint waits before answering. Lost-ack modes
    # intentionally answer far beyond the API's acknowledgement timeout.
    ack_delay_s: float = Field(default=0.0, ge=0)
    # Delay between command execution and the outlet becoming live.
    power_on_delay_s: float = Field(default=0.0, ge=0)
    # Extra time after the outlet is live before it is reported stable.
    stable_delay_s: float = Field(default=0.0, ge=0)
    # Sample currents replayed by the shared recorder once the outlet is
    # live. Empty means the default inrush profile is used.
    sample_amps: list[float] = Field(default_factory=list)
    # Interval between replayed samples.
    sample_interval_s: float = Field(default=0.2, gt=0)
    # Extra delay after sampling ends before the peak report is readable.
    peak_report_delay_s: float = Field(default=0.0, ge=0)
    # If set, sampling is interrupted after this many samples: the session
    # then reports no valid peak.
    interrupt_after_samples: int | None = Field(default=None, ge=0)


class PowerOnBody(BaseModel):
    command_id: str | None = None
    # Attach the shared recorder and measure the inrush peak for this
    # command. Refused with 409 while the recorder is attached elsewhere.
    measure_peak: bool = False


class CommandRecord(BaseModel):
    command_id: str
    mode: Mode
    created_at: float
    power_on_at: float
    stable_at: float
    ack_delay_s: float
    reason: str | None = None


class OutletRecord(BaseModel):
    outlet_id: str
    settings: OutletSettings
    commands: list[CommandRecord] = Field(default_factory=list)


app = FastAPI(title="PDU stand-in", version="0.2.0")
app.state.outlets = {}
app.state.measurements = {}


def _outlet(outlet_id: str) -> OutletRecord:
    outlet = app.state.outlets.get(outlet_id)
    if outlet is None:
        outlet = OutletRecord(outlet_id=outlet_id, settings=OutletSettings())
        app.state.outlets[outlet_id] = outlet
    return outlet


def _command_status(command: CommandRecord, now: float) -> tuple[str, bool, bool]:
    """Return (status, executed, terminal)."""
    if command.mode in REJECTED_MODES:
        return "not_executed_terminal", False, True
    if now < command.power_on_at:
        return "pending", False, False
    if now < command.stable_at:
        return "starting", True, False
    return "stable", True, False


def _outlet_status(outlet: OutletRecord, now: float) -> dict:
    latest = outlet.commands[-1] if outlet.commands else None
    power = "off"
    stable = False
    last_command = None
    if latest is not None:
        status, executed, terminal = _command_status(latest, now)
        last_command = {
            "command_id": latest.command_id,
            "status": status,
            "executed": executed,
            "terminal": terminal,
            "reason": latest.reason,
        }
        if latest.mode not in REJECTED_MODES and now >= latest.power_on_at:
            power = "on"
            stable = now >= latest.stable_at
    return {
        "outlet_id": outlet.outlet_id,
        "power": power,
        "stable": stable,
        "last_command": last_command,
        "command_count": len(outlet.commands),
    }


def _recorder_holder(now: float, exclude_outlet: str | None = None) -> dict | None:
    """The session currently attaching the shared recorder, if any."""
    for session in app.state.measurements.values():
        if exclude_outlet is not None and session.outlet_id == exclude_outlet:
            continue
        if session_status(session, now)["state"] in RECORDER_ATTACHED:
            return {
                "command_id": session.command_id,
                "outlet_id": session.outlet_id,
            }
    return None


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.post("/pdu/reset")
async def reset() -> dict:
    app.state.outlets = {}
    app.state.measurements = {}
    return {"status": "reset"}


@app.get("/pdu/outlets/{outlet_id}")
async def get_outlet(outlet_id: str) -> dict:
    return _outlet_status(_outlet(outlet_id), time.monotonic())


@app.get("/pdu/outlets/{outlet_id}/settings")
async def get_settings(outlet_id: str) -> OutletSettings:
    return _outlet(outlet_id).settings


@app.put("/pdu/outlets/{outlet_id}/settings")
async def put_settings(outlet_id: str, settings: OutletSettings) -> OutletSettings:
    _outlet(outlet_id).settings = settings
    return settings


@app.get("/pdu/outlets/{outlet_id}/commands/{command_id}")
async def get_command(outlet_id: str, command_id: str) -> dict:
    outlet = _outlet(outlet_id)
    for command in outlet.commands:
        if command.command_id == command_id:
            status, executed, terminal = _command_status(command, time.monotonic())
            return {
                "outlet_id": outlet_id,
                "command_id": command_id,
                "status": status,
                "executed": executed,
                "terminal": terminal,
                "reason": command.reason,
            }
    raise HTTPException(status_code=404, detail="command not found")


@app.get("/pdu/measurements/{command_id}")
async def get_measurement(command_id: str) -> dict:
    session = app.state.measurements.get(command_id)
    if session is None:
        raise HTTPException(status_code=404, detail="measurement not found")
    return session_status(session, time.monotonic())


@app.get("/pdu/recorder")
async def get_recorder() -> dict:
    holder = _recorder_holder(time.monotonic())
    return {
        "busy": holder is not None,
        "command_id": holder["command_id"] if holder else None,
        "outlet_id": holder["outlet_id"] if holder else None,
    }


@app.post("/pdu/outlets/{outlet_id}/power-on")
async def power_on(outlet_id: str, body: PowerOnBody | None = None):
    outlet = _outlet(outlet_id)
    settings = outlet.settings
    command_id = (body.command_id if body and body.command_id else str(uuid.uuid4()))
    measure_peak = bool(body and body.measure_peak)
    now = time.monotonic()

    rejected = settings.mode in REJECTED_MODES
    measurement: MeasurementSession | None = None

    if not rejected:
        if measure_peak:
            # The recorder is a single shared instrument. A session on this
            # outlet is about to be superseded by the new command, so only a
            # session on another outlet blocks us.
            holder = _recorder_holder(now, exclude_outlet=outlet_id)
            if holder is not None:
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "shared recorder is busy",
                        "code": "recorder_busy",
                        "holder": holder,
                    },
                )
        command = CommandRecord(
            command_id=command_id,
            mode=settings.mode,
            created_at=now,
            power_on_at=now + settings.power_on_delay_s,
            stable_at=now + settings.power_on_delay_s + settings.stable_delay_s,
            ack_delay_s=settings.ack_delay_s,
            reason=None,
        )
        outlet.commands.append(command)
        # A newer command power-cycles the outlet: any earlier sampling on
        # this outlet is cut short and reports no valid peak.
        for session in app.state.measurements.values():
            if session.outlet_id == outlet_id and session.command_id != command_id:
                if session_status(session, now)["state"] in RECORDER_ATTACHED:
                    interrupt(
                        session, now, f"superseded by command {command_id}"
                    )
        if measure_peak:
            measurement = MeasurementSession(
                command_id=command_id,
                outlet_id=outlet_id,
                created_at=now,
                start_at=command.power_on_at,
                sample_amps=list(settings.sample_amps) or list(DEFAULT_SAMPLE_AMPS),
                sample_interval_s=settings.sample_interval_s,
                peak_report_delay_s=settings.peak_report_delay_s,
                interrupt_after_samples=settings.interrupt_after_samples,
            )
            app.state.measurements[command_id] = measurement

        if settings.mode == "lost_ack":
            # Simulate an acknowledgement that never reaches the caller.
            await asyncio.sleep(settings.ack_delay_s or 30.0)
        elif settings.ack_delay_s > 0:
            await asyncio.sleep(settings.ack_delay_s)

        response = {
            "outlet_id": outlet_id,
            "command_id": command_id,
            "accepted": True,
            "executed": True,
            "terminal": False,
            "reason": None,
        }
        if measurement is not None:
            response["measurement"] = session_status(
                measurement, time.monotonic()
            )
        return response

    reason = "relay interlock open"
    command = CommandRecord(
        command_id=command_id,
        mode=settings.mode,
        created_at=now,
        power_on_at=now + settings.power_on_delay_s,
        stable_at=now + settings.power_on_delay_s + settings.stable_delay_s,
        ack_delay_s=settings.ack_delay_s,
        reason=reason,
    )
    outlet.commands.append(command)

    # A lost rejection never answers; the API has to discover the terminal
    # outcome by polling the command.
    if settings.mode == "lost_ack_rejected":
        await asyncio.sleep(settings.ack_delay_s or 30.0)
    return {
        "outlet_id": outlet_id,
        "command_id": command_id,
        "accepted": False,
        "executed": False,
        "terminal": True,
        "reason": reason,
    }
