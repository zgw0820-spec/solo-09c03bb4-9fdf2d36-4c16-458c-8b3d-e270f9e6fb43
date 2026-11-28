#!/usr/bin/env python3
"""Live end-to-end demo against the Docker Compose stack.

Scenarios
---------
1. Delayed start: peak is charged on issue, steady only after stable.
2. Lost acknowledgement: peak stays charged while the outlet still reports off,
   then becomes steady once the outlet is confirmed stable.
3. Lost rejection: peak stays charged until the PDU confirms terminal
   non-execution, then all quota is released.
4. Parallel start: an outlet with enough remaining quota starts even though
   another outlet is waiting for quota and a third is in ack-timeout.
5. Peak measurement: the shared recorder measures the real inrush peak and
   the result is checked against the declared peak.
6. Recorder handover: a second measurement waits for the recorder; a delayed
   peak report still lands on the first command.
7. Interrupted sampling: no valid peak, and the recorder moves on.

Usage (stack running):
    python examples/demo.py
Optional environment:
    RESTORATION_URL=http://localhost:8000
    PDU_URL=http://localhost:8001
"""

from __future__ import annotations

import asyncio
import os
import sys

import httpx

REST = os.getenv("RESTORATION_URL", "http://localhost:8000").rstrip("/")
PDU = os.getenv("PDU_URL", "http://localhost:8001").rstrip("/")


def show(title: str, body: dict) -> None:
    fields = {
        key: body.get(key)
        for key in (
            "outlet_id",
            "state",
            "reserved_amps",
            "peak_amps",
            "steady_amps",
            "ack_received",
            "outlet_power",
            "outlet_stable",
            "measurement_state",
            "measured_peak_amps",
            "exceeds_declared",
            "recorder_held",
            "message",
        )
        if key in body
    }
    print(f"  {title}: {fields}")


async def show_measurement(rest: httpx.AsyncClient, command_id: str, title: str) -> dict:
    body = (await rest.get(f"/measurements/{command_id}")).json()
    print(
        f"  {title}: state={body['state']} measured={body['measured_peak_amps']} "
        f"declared={body['declared_peak_amps']} exceeds={body['exceeds_declared']} "
        f"valid={body['valid_peak']} recorder_held={body['recorder_held']}"
    )
    return body


async def reset(rest: httpx.AsyncClient, pdu: httpx.AsyncClient) -> None:
    await pdu.post("/pdu/reset")
    await rest.post("/admin/reset")
    await rest.put("/branch/limit", json={"limit_amps": 20})
    print("Branch limit set to 20 A\n")


async def wait_state(
    rest: httpx.AsyncClient, outlet_id: str, states: set[str], timeout: float = 10
) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: dict = {}
    while loop.time() < deadline:
        last = (await rest.get(f"/outlets/{outlet_id}")).json()
        if last.get("state") in states:
            return last
        await asyncio.sleep(0.15)
    raise RuntimeError(f"{outlet_id} did not reach {states}; last={last}")


async def scenario_delayed(rest: httpx.AsyncClient, pdu: httpx.AsyncClient) -> None:
    print("== 1) Delayed start ==")
    await reset(rest, pdu)
    await pdu.put(
        "/pdu/outlets/A1/settings",
        json={"mode": "ok", "power_on_delay_s": 1.5, "stable_delay_s": 0.5},
    )
    first = (await rest.post(
        "/outlets/A1/power-on", json={"peak_amps": 9, "steady_amps": 3}
    )).json()
    show("issued", first)
    print(f"  branch: {(await rest.get('/branch')).json()['used_amps']} A used")

    starting = await wait_state(rest, "A1", {"starting"})
    show("starting", starting)
    print(
        "  branch while outlet is live but not stable: "
        f"{(await rest.get('/branch')).json()['used_amps']} A used"
    )

    stable = await wait_state(rest, "A1", {"stable"})
    show("stable", stable)
    branch = (await rest.get("/branch")).json()
    print(f"  branch after stable: {branch['used_amps']} A used, "
          f"{branch['remaining_amps']} A free\n")


async def scenario_lost_ack(rest: httpx.AsyncClient, pdu: httpx.AsyncClient) -> None:
    print("== 2) Lost acknowledgement ==")
    await reset(rest, pdu)
    # The command executes after 2 s, the acknowledgement is never sent.
    await pdu.put(
        "/pdu/outlets/B1/settings",
        json={
            "mode": "lost_ack",
            "ack_delay_s": 30,
            "power_on_delay_s": 2.0,
            "stable_delay_s": 0.3,
        },
    )
    issued = (await rest.post(
        "/outlets/B1/power-on", json={"peak_amps": 8, "steady_amps": 2}
    )).json()
    show("issued (ack lost)", issued)
    branch = (await rest.get("/branch")).json()
    print(f"  branch while outlet still reports off: {branch['used_amps']} A used")

    checked = (await rest.get("/outlets/B1")).json()
    show("after PDU poll", checked)

    stable = await wait_state(rest, "B1", {"stable"}, timeout=15)
    show("eventually stable", stable)
    branch = (await rest.get("/branch")).json()
    print(f"  branch after stable: {branch['used_amps']} A used\n")


async def scenario_lost_rejection(
    rest: httpx.AsyncClient, pdu: httpx.AsyncClient
) -> None:
    print("== 3) Lost rejection (terminal non-execution) ==")
    await reset(rest, pdu)
    await pdu.put(
        "/pdu/outlets/C1/settings",
        json={"mode": "lost_ack_rejected", "ack_delay_s": 30},
    )
    issued = (await rest.post(
        "/outlets/C1/power-on", json={"peak_amps": 8, "steady_amps": 2}
    )).json()
    show("issued (ack lost)", issued)

    released = await wait_state(rest, "C1", {"released_not_executed"}, timeout=10)
    show("released", released)
    branch = (await rest.get("/branch")).json()
    print(f"  branch after release: {branch['used_amps']} A used, "
          f"{branch['remaining_amps']} A free\n")


async def scenario_parallel(
    rest: httpx.AsyncClient, pdu: httpx.AsyncClient
) -> None:
    print("== 4) Parallel start around waiting / ack-timeout outlets ==")
    await reset(rest, pdu)
    await rest.put("/branch/limit", json={"limit_amps": 20})
    await pdu.put(
        "/pdu/outlets/D1/settings",
        json={"mode": "ok", "stable_delay_s": 10},
    )
    await pdu.put(
        "/pdu/outlets/D2/settings",
        json={"mode": "lost_ack", "ack_delay_s": 30, "stable_delay_s": 10},
    )
    await pdu.put(
        "/pdu/outlets/D3/settings",
        json={"mode": "ok", "stable_delay_s": 10},
    )
    await pdu.put(
        "/pdu/outlets/D4/settings",
        json={"mode": "ok", "stable_delay_s": 0},
    )

    for outlet, peak, steady in (("D1", 6, 2), ("D2", 6, 2), ("D3", 9, 1)):
        body = (await rest.post(
            f"/outlets/{outlet}/power-on",
            json={"peak_amps": peak, "steady_amps": steady},
        )).json()
        show(outlet, body)

    # D4 fits in the remaining 8 A and must start despite D3 waiting and D2
    # awaiting an acknowledgement.
    d4 = (await rest.post(
        "/outlets/D4/power-on", json={"peak_amps": 8, "steady_amps": 1}
    )).json()
    show("D4 (parallel start)", d4)

    branch = (await rest.get("/branch")).json()
    print(f"  branch: {branch['used_amps']} A used, "
          f"{branch['remaining_amps']} A free, waiting={branch['waiting_outlets']}")

    await wait_state(rest, "D4", {"stable"})
    branch = (await rest.get("/branch")).json()
    print("  after D4 stable, D3 still does not fit: "
          f"{branch['used_amps']} A used, waiting={branch['waiting_outlets']}")

    await rest.put("/branch/limit", json={"limit_amps": 25})
    d3 = await wait_state(rest, "D3", {"starting", "stable"}, timeout=10)
    show("D3 after limit raise", d3)
    print()


async def wait_measurement(
    rest: httpx.AsyncClient, command_id: str, states: set[str], timeout: float = 10
) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: dict = {}
    while loop.time() < deadline:
        last = (await rest.get(f"/measurements/{command_id}")).json()
        if last.get("state") in states:
            return last
        await asyncio.sleep(0.15)
    raise RuntimeError(f"{command_id} measurement did not reach {states}; last={last}")


async def scenario_measure_peak(
    rest: httpx.AsyncClient, pdu: httpx.AsyncClient
) -> None:
    print("== 5) Peak measurement vs declared peak ==")
    await reset(rest, pdu)
    # E1's replacement server actually draws 9.4 A inrush; declared is 9 A.
    await pdu.put(
        "/pdu/outlets/E1/settings",
        json={
            "mode": "ok",
            "stable_delay_s": 1.0,
            "sample_amps": [1.2, 5.1, 9.4, 6.0, 3.1],
            "sample_interval_s": 0.15,
        },
    )
    issued = (await rest.post(
        "/outlets/E1/power-on",
        json={"peak_amps": 9, "steady_amps": 3, "measure_peak": True},
    )).json()
    show("issued (measuring)", issued)
    command_id = issued["command_id"]
    branch = (await rest.get("/branch")).json()
    print(f"  recorder: busy={branch['recorder_busy']} outlet={branch['recorder_outlet_id']}")

    done = await wait_measurement(rest, command_id, {"ready"})
    await show_measurement(rest, command_id, "measurement ready")
    if done["exceeds_declared"]:
        print("  -> measured peak EXCEEDS the declared 9 A: report does not match\n")
    else:
        print("  -> measured peak within the declared 9 A\n")


async def scenario_recorder_handover(
    rest: httpx.AsyncClient, pdu: httpx.AsyncClient
) -> None:
    print("== 6) Recorder handover with a late peak report ==")
    await reset(rest, pdu)
    # F1's peak report is delayed 2 s past the end of sampling; F2 waits for
    # the recorder; G1 is a plain power-on that only needs branch capacity.
    await pdu.put(
        "/pdu/outlets/F1/settings",
        json={
            "mode": "ok",
            "stable_delay_s": 5,
            "sample_amps": [2.0, 8.6],
            "sample_interval_s": 0.3,
            "peak_report_delay_s": 2.0,
        },
    )
    await pdu.put(
        "/pdu/outlets/F2/settings",
        json={"mode": "ok", "stable_delay_s": 5, "sample_amps": [1.0, 4.2]},
    )
    await pdu.put("/pdu/outlets/G1/settings", json={"mode": "ok", "stable_delay_s": 5})

    f1 = (await rest.post(
        "/outlets/F1/power-on",
        json={"peak_amps": 9, "steady_amps": 3, "measure_peak": True},
    )).json()
    show("F1 issued (measuring)", f1)
    f2 = (await rest.post(
        "/outlets/F2/power-on",
        json={"peak_amps": 5, "steady_amps": 2, "measure_peak": True},
    )).json()
    show("F2 waits for recorder", f2)
    g1 = (await rest.post(
        "/outlets/G1/power-on", json={"peak_amps": 5, "steady_amps": 2}
    )).json()
    show("G1 plain power-on proceeds", g1)

    # F2 gets the recorder as soon as F1's sampling ends, while F1's peak
    # report is still pending.
    await wait_state(rest, "F2", {"starting", "stable"})
    branch = (await rest.get("/branch")).json()
    print(f"  recorder handed to: {branch['recorder_outlet_id']}")
    await show_measurement(rest, f1["command_id"], "F1 report still pending")

    done = await wait_measurement(rest, f1["command_id"], {"ready"}, timeout=15)
    await show_measurement(rest, f1["command_id"], "F1 late report")
    print("  -> the late peak is still attributed to F1's command id\n")


async def scenario_interrupted_sampling(
    rest: httpx.AsyncClient, pdu: httpx.AsyncClient
) -> None:
    print("== 7) Interrupted sampling: no valid peak ==")
    await reset(rest, pdu)
    await pdu.put(
        "/pdu/outlets/H1/settings",
        json={
            "mode": "ok",
            "stable_delay_s": 5,
            "sample_amps": [1.0, 8.0, 9.0, 4.0],
            "sample_interval_s": 0.2,
            "interrupt_after_samples": 2,
        },
    )
    issued = (await rest.post(
        "/outlets/H1/power-on",
        json={"peak_amps": 9, "steady_amps": 3, "measure_peak": True},
    )).json()
    command_id = issued["command_id"]
    done = await wait_measurement(rest, command_id, {"interrupted"})
    await show_measurement(rest, command_id, "interrupted")
    print("  -> no valid peak for this command; the recorder is free again\n")


async def main() -> int:
    async with httpx.AsyncClient(base_url=REST, timeout=10) as rest, \
            httpx.AsyncClient(base_url=PDU, timeout=10) as pdu:
        try:
            await rest.get("/healthz")
            await pdu.get("/healthz")
        except httpx.HTTPError as exc:
            print(f"Stack not reachable ({exc}). Start it with: docker compose up -d")
            return 1

        await scenario_delayed(rest, pdu)
        await scenario_lost_ack(rest, pdu)
        await scenario_lost_rejection(rest, pdu)
        await scenario_parallel(rest, pdu)
        await scenario_measure_peak(rest, pdu)
        await scenario_recorder_handover(rest, pdu)
        await scenario_interrupted_sampling(rest, pdu)
    print("All demo scenarios completed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
