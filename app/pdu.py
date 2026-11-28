"""PDU HTTP client used by the restoration service."""

from __future__ import annotations

import httpx


class RecorderBusy(Exception):
    """The PDU refused a measuring command because the shared recorder is
    attached to another outlet. The command was not executed."""


class PduClient:
    """Thin async client for the PDU endpoints the service depends on.

    ``power_on`` deliberately uses a short, caller-supplied timeout: a timeout
    means the acknowledgement was lost, not that the command failed. Callers
    must reconcile with the outlet and command status endpoints afterwards.
    """

    def __init__(
        self,
        base_url: str,
        default_timeout_s: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=default_timeout_s,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def power_on(
        self,
        outlet_id: str,
        command_id: str,
        ack_timeout_s: float,
        measure_peak: bool = False,
    ) -> dict:
        response = await self._client.post(
            f"/pdu/outlets/{outlet_id}/power-on",
            json={"command_id": command_id, "measure_peak": measure_peak},
            timeout=ack_timeout_s,
        )
        if response.status_code == 409:
            raise RecorderBusy(
                f"PDU refused command {command_id}: shared recorder is busy"
            )
        response.raise_for_status()
        return response.json()

    async def get_outlet(self, outlet_id: str) -> dict | None:
        response = await self._client.get(f"/pdu/outlets/{outlet_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def get_command(self, outlet_id: str, command_id: str) -> dict | None:
        response = await self._client.get(
            f"/pdu/outlets/{outlet_id}/commands/{command_id}"
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def get_measurement(self, command_id: str) -> dict | None:
        """Fetch the peak-measurement session for one command.

        Returns ``None`` when the PDU has no session for this command id;
        that is ambiguous (the command may not have arrived yet), not proof
        of anything.
        """
        response = await self._client.get(f"/pdu/measurements/{command_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()
