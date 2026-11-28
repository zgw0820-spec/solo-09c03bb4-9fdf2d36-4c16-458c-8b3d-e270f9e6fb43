"""Peak measurement: recorder gating, handover evidence, late peak reports."""

from __future__ import annotations

from tests.conftest import Harness, pdu_settings, wait_for


async def test_measured_peak_above_declared_is_flagged(harness: Harness) -> None:
    pdu_settings(
        "m1",
        stable_delay_s=0.5,
        sample_amps=[1.0, 9.4, 4.0],
        sample_interval_s=0.05,
    )
    await harness.set_limit(20)

    response = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["measure_peak"] is True
    assert body["recorder_held"] is True
    assert body["state"] == "starting"
    command_id = body["command_id"]

    # The recorder shows up in the branch summary while attached.
    summary = await harness.branch()
    assert summary["recorder_busy"] is True
    assert summary["recorder_command_id"] == command_id
    assert summary["recorder_outlet_id"] == "m1"

    measurement = await wait_for(
        lambda: harness.measurement(command_id),
        lambda m: m["state"] == "ready",
    )
    assert measurement["measured_peak_amps"] == 9.4
    assert measurement["exceeds_declared"] is True
    assert measurement["valid_peak"] is True
    assert measurement["declared_peak_amps"] == 9

    # The outlet progress carries the same result.
    progress = await harness.outlet("m1")
    assert progress["measured_peak_amps"] == 9.4
    assert progress["exceeds_declared"] is True
    assert progress["recorder_held"] is False
    assert (await harness.branch())["recorder_busy"] is False


async def test_measured_peak_below_declared_is_not_flagged(
    harness: Harness,
) -> None:
    pdu_settings(
        "m1",
        stable_delay_s=0.5,
        sample_amps=[1.0, 7.2, 4.0],
        sample_interval_s=0.05,
    )
    await harness.set_limit(20)
    response = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    command_id = response.json()["command_id"]

    measurement = await wait_for(
        lambda: harness.measurement(command_id),
        lambda m: m["state"] == "ready",
    )
    assert measurement["measured_peak_amps"] == 7.2
    assert measurement["exceeds_declared"] is False
    assert measurement["valid_peak"] is True


async def test_second_measurement_waits_for_recorder_holding_nothing(
    harness: Harness,
) -> None:
    # m1 samples for a while; m2 wants a measurement too; n1 is a plain
    # power-on that must not be blocked by the busy recorder.
    pdu_settings(
        "m1",
        stable_delay_s=10,
        sample_amps=[1.0, 8.0, 9.0, 4.0],
        sample_interval_s=0.2,
    )
    pdu_settings("m2", stable_delay_s=10, sample_amps=[1.0, 2.0])
    pdu_settings("n1", stable_delay_s=10)
    await harness.set_limit(20)

    first = await harness.power_on("m1", peak=5, steady=2, measure_peak=True)
    assert first.json()["state"] == "starting"

    second = await harness.power_on("m2", peak=5, steady=2, measure_peak=True)
    assert second.status_code == 202
    body = second.json()
    assert body["state"] == "waiting_recorder"
    # While waiting, m2 holds neither quota nor the recorder.
    assert body["reserved_amps"] == 0
    assert body["recorder_held"] is False
    summary = await harness.branch()
    assert summary["used_amps"] == 5
    assert summary["waiting_recorder_outlets"] == ["m2"]
    assert summary["recorder_outlet_id"] == "m1"

    # A plain power-on only needs branch capacity and starts immediately.
    plain = await harness.power_on("n1", peak=5, steady=2)
    assert plain.status_code == 202
    assert plain.json()["state"] == "starting"
    assert plain.json()["measure_peak"] is False

    # Once m1's sampling ends, the recorder is handed to m2.
    m2 = await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["state"] in {"starting", "stable", "ack_timeout"},
    )
    assert m2["recorder_held"] is True
    summary = await harness.branch()
    assert summary["recorder_outlet_id"] == "m2"
    assert summary["waiting_recorder_outlets"] == []


async def test_normal_power_on_can_take_capacity_from_recorder_waiter(
    harness: Harness,
) -> None:
    # m2 waits for the recorder holding nothing; a plain request that fits
    # the remaining capacity goes first, and m2 falls back to waiting for
    # capacity once the branch is full.
    pdu_settings("m1", stable_delay_s=10, sample_amps=[1.0], sample_interval_s=5)
    pdu_settings("m2", stable_delay_s=10)
    pdu_settings("n1", stable_delay_s=10)
    await harness.set_limit(10)

    await harness.power_on("m1", peak=4, steady=2, measure_peak=True)
    second = await harness.power_on("m2", peak=6, steady=2, measure_peak=True)
    assert second.json()["state"] == "waiting_recorder"

    # n1 takes the remaining 6 A. m2 now lacks capacity as well.
    plain = await harness.power_on("n1", peak=6, steady=2)
    assert plain.json()["state"] == "starting"
    m2 = await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["state"] == "waiting_capacity",
    )
    assert m2["reserved_amps"] == 0
    assert (await harness.branch())["used_amps"] == 10


async def test_interrupted_sampling_marks_no_valid_peak_and_frees_recorder(
    harness: Harness,
) -> None:
    pdu_settings(
        "m1",
        stable_delay_s=10,
        sample_amps=[1.0, 8.0, 9.0, 4.0],
        sample_interval_s=0.05,
        interrupt_after_samples=2,
    )
    pdu_settings("m2", stable_delay_s=10, sample_amps=[1.0, 2.0])
    await harness.set_limit(20)

    first = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    command_id = first.json()["command_id"]
    second = await harness.power_on("m2", peak=5, steady=2, measure_peak=True)
    assert second.json()["state"] == "waiting_recorder"

    measurement = await wait_for(
        lambda: harness.measurement(command_id),
        lambda m: m["state"] == "interrupted",
    )
    assert measurement["measured_peak_amps"] is None
    assert measurement["valid_peak"] is False
    assert measurement["exceeds_declared"] is None
    assert measurement["recorder_held"] is False

    # The interrupted session freed the recorder for m2.
    await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["state"] in {"starting", "stable", "ack_timeout"},
    )


async def test_lost_ack_holds_recorder_until_sampling_confirmed_done(
    harness: Harness,
) -> None:
    # Acknowledgement lost; the outlet comes up and even reports stable, but
    # the recorder is only released when the measurement session confirms
    # that sampling has ended.
    pdu_settings(
        "m1",
        mode="lost_ack",
        ack_delay_s=5,
        power_on_delay_s=0.1,
        stable_delay_s=0.1,
        sample_amps=[1.0, 9.1, 4.0],
        sample_interval_s=0.2,
    )
    pdu_settings("m2", stable_delay_s=10, sample_amps=[1.0, 2.0])
    await harness.set_limit(20)

    first = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    assert first.json()["state"] == "ack_timeout"
    command_id = first.json()["command_id"]
    await harness.power_on("m2", peak=5, steady=2, measure_peak=True)

    # The outlet reports stable long before sampling ends (0.2 s vs 0.6 s):
    # the recorder must stay attached to m1.
    progress = await wait_for(
        lambda: harness.outlet("m1"),
        lambda b: b["state"] == "stable",
    )
    assert progress["recorder_held"] is True
    assert (await harness.branch())["recorder_outlet_id"] == "m1"
    assert (await harness.outlet("m2"))["state"] == "waiting_recorder"

    # When the session confirms sampling ended, the recorder moves on even
    # though the acknowledgement never arrived.
    m2 = await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["state"] in {"starting", "stable", "ack_timeout"},
    )
    assert m2["recorder_held"] is True

    measurement = await wait_for(
        lambda: harness.measurement(command_id),
        lambda m: m["state"] == "ready",
    )
    assert measurement["measured_peak_amps"] == 9.1
    assert measurement["exceeds_declared"] is True


async def test_late_peak_report_is_still_attributed_after_handover(
    harness: Harness,
) -> None:
    # The peak report is delayed well past the recorder handover; it must
    # still land on the original command id.
    pdu_settings(
        "m1",
        stable_delay_s=10,
        sample_amps=[2.0, 9.6],
        sample_interval_s=0.05,
        peak_report_delay_s=0.6,
    )
    pdu_settings(
        "m2",
        stable_delay_s=10,
        sample_amps=[1.0, 3.0],
        sample_interval_s=0.05,
    )
    await harness.set_limit(20)

    first = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    command_id = first.json()["command_id"]
    await harness.power_on("m2", peak=5, steady=2, measure_peak=True)

    # Sampling ends quickly and the recorder is handed to m2 while m1's
    # report is still pending.
    m2 = await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["recorder_held"] is True,
    )
    assert m2["recorder_held"] is True
    measurement = await harness.measurement(command_id)
    assert measurement["state"] == "finalizing"
    assert measurement["measured_peak_amps"] is None
    assert measurement["recorder_held"] is False

    # The delayed report still arrives against m1's command.
    measurement = await wait_for(
        lambda: harness.measurement(command_id),
        lambda m: m["state"] == "ready",
    )
    assert measurement["measured_peak_amps"] == 9.6
    assert measurement["exceeds_declared"] is True
    assert measurement["valid_peak"] is True


async def test_rejected_measure_command_frees_quota_and_recorder(
    harness: Harness,
) -> None:
    pdu_settings("m1", mode="lost_ack_rejected", ack_delay_s=5)
    pdu_settings("m2", stable_delay_s=10, sample_amps=[1.0, 2.0])
    await harness.set_limit(20)

    first = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    command_id = first.json()["command_id"]
    await harness.power_on("m2", peak=5, steady=2, measure_peak=True)

    # Terminal non-execution settles both the quota and the measurement.
    progress = await wait_for(
        lambda: harness.outlet("m1"),
        lambda b: b["state"] == "released_not_executed",
    )
    assert progress["reserved_amps"] == 0
    measurement = await wait_for(
        lambda: harness.measurement(command_id),
        lambda m: m["state"] == "not_executed",
    )
    assert measurement["valid_peak"] is False
    assert measurement["measured_peak_amps"] is None

    # The recorder was handed to m2.
    await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["recorder_held"] is True,
    )


async def test_outlet_stable_first_does_not_release_recorder(
    harness: Harness,
) -> None:
    # The outlet stabilises almost immediately, but the sample list runs
    # much longer: the handover waits for the session, not for stable.
    pdu_settings(
        "m1",
        stable_delay_s=0.05,
        sample_amps=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        sample_interval_s=0.15,
    )
    pdu_settings("m2", stable_delay_s=10, sample_amps=[1.0])
    await harness.set_limit(20)

    await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    await harness.power_on("m2", peak=5, steady=2, measure_peak=True)

    progress = await wait_for(
        lambda: harness.outlet("m1"),
        lambda b: b["state"] == "stable",
    )
    assert progress["recorder_held"] is True
    assert (await harness.outlet("m2"))["state"] == "waiting_recorder"

    # Only when the session finishes sampling does m2 get the recorder.
    await wait_for(
        lambda: harness.outlet("m2"),
        lambda b: b["recorder_held"] is True,
        timeout_s=5.0,
    )


async def test_recorder_busy_refusal_when_not_waiting(harness: Harness) -> None:
    pdu_settings("m1", stable_delay_s=10, sample_amps=[1.0], sample_interval_s=5)
    await harness.set_limit(20)
    await harness.power_on("m1", peak=5, steady=2, measure_peak=True)

    refused = await harness.power_on(
        "m2", peak=5, steady=2, wait=False, measure_peak=True
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "recorder_busy"
    # The refusal leaves no trace.
    response = await harness.client.get("/outlets/m2")
    assert response.status_code == 404


async def test_measurement_lookup_by_command_id_and_unknown_404(
    harness: Harness,
) -> None:
    pdu_settings("m1", stable_delay_s=10, sample_amps=[1.0], sample_interval_s=5)
    await harness.set_limit(20)
    response = await harness.power_on("m1", peak=9, steady=3, measure_peak=True)
    command_id = response.json()["command_id"]

    measurement = await harness.measurement(command_id)
    assert measurement["outlet_id"] == "m1"
    assert measurement["measure_peak"] is True
    assert measurement["declared_peak_amps"] == 9
    assert measurement["state"] in {"sampling", "unknown"}
    assert measurement["valid_peak"] is None

    unknown = await harness.client.get("/measurements/does-not-exist")
    assert unknown.status_code == 404


async def test_plain_power_on_reports_not_requested(harness: Harness) -> None:
    pdu_settings("n1", stable_delay_s=0.05)
    await harness.set_limit(20)
    response = await harness.power_on("n1", peak=5, steady=2)
    command_id = response.json()["command_id"]

    measurement = await harness.measurement(command_id)
    assert measurement["measure_peak"] is False
    assert measurement["state"] == "not_requested"
    assert measurement["measured_peak_amps"] is None
    assert measurement["valid_peak"] is None
