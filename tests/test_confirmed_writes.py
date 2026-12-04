"""Confirmed writes: several values per packet, settle time, resends and match rules.

A fake indoor unit stands in for the wire, so the real client does the write
tracking and retries: the unit acknowledges writes, applies them when told to,
and answers read requests through the real parser.
"""

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from pysamsungnasa.config import NasaConfig
from pysamsungnasa.device import NasaDevice
from pysamsungnasa.helpers import hex2bin
from pysamsungnasa.nasa_client import NasaClient
from pysamsungnasa.protocol.enum import AddressClass, DataType, InOperationMode, InOperationPower
from pysamsungnasa.protocol.factory.types import SendMessage
from pysamsungnasa.protocol.factory.messages.indoor import (
    InOperationModeMessage,
    InOperationPowerMessage,
    InWaterOutletTargetTemperature,
)
from pysamsungnasa.protocol.parser import NasaPacketParser

ADDRESS = "200000"


def decode_write(template: str) -> tuple[str, dict[int, bytes]]:
    """Return the destination and values of a packet built by build_message."""
    head, body = template.split("{CUR_PACK_NUM}")
    values, offset = {}, 2  # skip the message count
    while offset < len(body):
        message_id = int(body[offset : offset + 4], 16)
        size = {0: 1, 1: 2, 2: 4}[((message_id >> 8) & 0x06) >> 1]
        values[message_id] = bytes.fromhex(body[offset + 4 : offset + 4 + size * 2])
        offset += 4 + size * 2
    return head[6:12], values


class FakeUnit:
    """An indoor unit that ACKs writes and answers reads with its current values."""

    def __init__(self, client: NasaClient, parser: NasaPacketParser) -> None:
        self.client = client
        self.parser = parser
        self.values: dict[int, bytes] = {}
        self.writes: list[dict[int, bytes]] = []
        self.destinations: list[str] = []
        self.write_times: list[float] = []
        self.read_times: list[float] = []
        # One entry per write: whether the unit applies it. Missing = applies.
        self.applies: list[bool] = []
        # One entry per write: whether its ACK arrives. Missing = arrives.
        self.acks: list[bool] = []
        # Reads the unit lets pass before an applied write shows up.
        self.settle_reads = 0
        self.answers_reads = True
        self.outcome = "ack"
        self._pending: dict[int, bytes] = {}
        self._packet_number = 0

    async def send_command(self, message):
        destination, written = decode_write(message[0])
        index = len(self.writes)
        self.writes.append(written)
        self.destinations.append(destination)
        self.write_times.append(time.monotonic())
        if self.outcome == "ack" and (index >= len(self.applies) or self.applies[index]):
            if self.settle_reads:
                self._pending = dict(written)
            else:
                self.values.update(written)
        self._packet_number += 1
        if index >= len(self.acks) or self.acks[index]:
            asyncio.get_running_loop().call_soon(
                self.client._clear_pending_write, destination, [], self._packet_number, self.outcome
            )
        return self._packet_number

    async def nasa_read(self, msgs, destination):
        self.read_times.append(time.monotonic())
        if self._pending:
            if self.settle_reads:
                self.settle_reads -= 1
            else:
                self.values.update(self._pending)
                self._pending = {}
        if not self.answers_reads:
            return
        for message_id in msgs:
            payload = self.values[message_id]
            packet = ADDRESS + "80ff01" + "20" + "15" + "02" + "01" + f"{message_id:04x}" + payload.hex()
            await self.parser.parse_packet(hex2bin(packet))


@pytest.fixture
def unit_and_device():
    """A real client, device and parser wired to the fake unit."""
    config = NasaConfig(device_path="socket://localhost:8000", write_retry_interval=0.01)
    parser = NasaPacketParser(config=config)
    client = NasaClient(config=config)
    client._is_connected = True
    client.writer = MagicMock(**{"is_closing.return_value": False})
    unit = FakeUnit(client, parser)
    client.send_command = unit.send_command
    client.nasa_read = unit.nasa_read
    device = NasaDevice(
        address=ADDRESS, device_type=AddressClass.INDOOR, packet_parser=parser, config=config, client=client
    )
    unit.values = {
        InOperationPowerMessage.MESSAGE_ID: InOperationPowerMessage.to_bytes(InOperationPower.OFF),
        InOperationModeMessage.MESSAGE_ID: InOperationModeMessage.to_bytes(InOperationMode.AUTO),
        InWaterOutletTargetTemperature.MESSAGE_ID: InWaterOutletTargetTemperature.to_bytes(30.0),
    }
    return unit, device


HEAT_ON = {InOperationModeMessage: InOperationMode.HEAT, InOperationPowerMessage: InOperationPower.ON_STATE_1}


class TestWriteAttributesConfirmed:
    """NasaDevice.write_attributes_confirmed."""

    async def test_values_go_out_in_one_packet_and_are_verified(self, unit_and_device):
        unit, device = unit_and_device

        result = await device.write_attributes_confirmed(HEAT_ON, mode=DataType.REQUEST, verify=True)

        assert len(unit.writes) == 1
        assert set(unit.writes[0]) == {InOperationModeMessage.MESSAGE_ID, InOperationPowerMessage.MESSAGE_ID}
        assert result.outcome == "ack"
        assert result.verified is True
        assert result.device_value == {
            InOperationModeMessage: InOperationMode.HEAT,
            InOperationPowerMessage: InOperationPower.ON_STATE_1,
        }

    async def test_reads_again_while_the_unit_settles(self, unit_and_device):
        unit, device = unit_and_device
        unit.settle_reads = 1  # the first read-back still shows the old values

        result = await device.write_attributes_confirmed(HEAT_ON, verify=True, verify_attempts=2)

        assert result.verified is True
        assert len(unit.writes) == 1

    async def test_waits_before_reading_back(self, unit_and_device):
        unit, device = unit_and_device

        await device.write_attributes_confirmed(HEAT_ON, verify=True, verify_delay=0.05)

        assert unit.read_times[0] - unit.write_times[0] >= 0.05

    async def test_resends_when_the_unit_ignored_the_write(self, unit_and_device):
        unit, device = unit_and_device
        unit.applies = [False, True]

        result = await device.write_attributes_confirmed(HEAT_ON, verify=True, retries=1)

        assert len(unit.writes) == 2
        assert result.verified is True

    async def test_reports_unapplied_after_the_last_resend(self, unit_and_device):
        unit, device = unit_and_device
        unit.applies = [False, False]

        result = await device.write_attributes_confirmed(HEAT_ON, verify=True, retries=1)

        assert len(unit.writes) == 2
        assert result.outcome == "ack"
        assert result.verified is False
        assert result.device_value[InOperationPowerMessage] == InOperationPower.OFF

    async def test_unanswered_read_back_is_unverified_and_not_resent(self, unit_and_device):
        unit, device = unit_and_device
        unit.answers_reads = False

        result = await device.write_attributes_confirmed(HEAT_ON, verify=True, verify_timeout=0.05, retries=1)

        assert len(unit.writes) == 1
        assert result.verified is None

    async def test_rejected_write_is_not_resent(self, unit_and_device):
        unit, device = unit_and_device
        unit.outcome = "nack"

        result = await device.write_attributes_confirmed(HEAT_ON, verify=True, retries=1)

        assert len(unit.writes) == 1
        assert result.outcome == "nack"
        assert result.verified is None

    async def test_without_verify_only_reports_the_transport_outcome(self, unit_and_device):
        unit, device = unit_and_device

        result = await device.write_attributes_confirmed(HEAT_ON)

        assert result.outcome == "ack"
        assert result.verified is None
        assert unit.read_times == []


class TestMatchRules:
    """BaseMessage.value_matches and per-message overrides."""

    async def test_any_on_state_confirms_power_on(self, unit_and_device):
        unit, device = unit_and_device
        unit.applies = [False]
        unit.values[InOperationPowerMessage.MESSAGE_ID] = InOperationPowerMessage.to_bytes(InOperationPower.ON_STATE_2)

        result = await device.write_attribute_confirmed(
            InOperationPowerMessage, InOperationPower.ON_STATE_1, verify=True
        )

        assert result.verified is True

    async def test_unrecognised_power_value_does_not_confirm_a_turn_on(self, unit_and_device):
        unit, device = unit_and_device
        unit.applies = [False, False]
        unit.values[InOperationPowerMessage.MESSAGE_ID] = bytes([0xFF])

        result = await device.write_attribute_confirmed(
            InOperationPowerMessage, InOperationPower.ON_STATE_1, verify=True, retries=1
        )

        assert result.verified is False
        assert len(unit.writes) == 2

    @pytest.mark.parametrize(
        ("expected", "reported", "matches"),
        [
            (InOperationPower.ON_STATE_1, InOperationPower.ON_STATE_2, True),
            (InOperationPower.OFF, InOperationPower.OFF, True),
            (InOperationPower.OFF, InOperationPower.ON_STATE_1, False),
            (InOperationPower.ON_STATE_2, InOperationPower.OFF, False),
            (InOperationPower.ON_STATE_1, None, False),
            (InOperationPower.OFF, None, False),
            (None, InOperationPower.ON_STATE_1, False),
        ],
    )
    def test_power_on_states_are_equivalent(self, expected, reported, matches):
        assert InOperationPowerMessage.value_matches(expected, reported) is matches

    @pytest.mark.parametrize(
        ("expected", "reported", "tolerance", "matches"),
        [
            (33.0, 33.0, 0.05, True),
            (33.0, 33.04, 0.05, True),
            (33.0, 33.1, 0.05, False),
            (33.0, 33.1, 0.2, True),
            (True, 1, 0.05, True),
            (True, False, 0.05, False),
            ("a", "a", 0.05, True),
            (1, None, 0.05, False),
        ],
    )
    def test_default_rule(self, expected, reported, tolerance, matches):
        assert InWaterOutletTargetTemperature.value_matches(expected, reported, tolerance=tolerance) is matches


class TestSupersededByANewerWrite:
    """A write that is still being verified must not overwrite a newer one."""

    TARGET = InWaterOutletTargetTemperature

    def written(self, unit):
        message_id = self.TARGET.MESSAGE_ID
        return [self.TARGET.parse_payload(w[message_id]).VALUE for w in unit.writes if message_id in w]

    async def older_write(self, device, **kwargs):
        task = asyncio.create_task(
            device.write_attribute_confirmed(self.TARGET, 33.0, verify=True, retries=1, **kwargs)
        )
        await asyncio.sleep(0.01)  # sent and acknowledged, now waiting to read back
        return task

    async def test_newer_confirmed_write_is_not_overwritten(self, unit_and_device):
        unit, device = unit_and_device
        older = await self.older_write(device, verify_delay=0.05)

        newer = await device.write_attribute_confirmed(self.TARGET, 35.0, verify=True)
        result = await older

        assert self.written(unit) == [33.0, 35.0]
        assert newer.verified is True
        assert result.outcome == "superseded"
        assert result.verified is None

    async def test_newer_plain_write_is_not_overwritten(self, unit_and_device):
        unit, device = unit_and_device
        older = await self.older_write(device, verify_delay=0.05)

        await device.write_attribute(self.TARGET, 35.0)
        result = await older

        assert self.written(unit) == [33.0, 35.0]
        assert result.outcome == "superseded"

    async def test_newer_write_during_the_read_back_stops_the_resend(self, unit_and_device):
        unit, device = unit_and_device
        answer = device._client.nasa_read
        newer = []

        async def write_while_reading(msgs, destination):
            if not newer:
                newer.append(True)
                await device.write_attribute(self.TARGET, 35.0)
            await answer(msgs, destination)

        device._client.nasa_read = write_while_reading

        result = await device.write_attribute_confirmed(self.TARGET, 33.0, verify=True, retries=1)

        assert self.written(unit) == [33.0, 35.0]
        assert result.outcome == "superseded"

    async def test_newer_write_to_one_of_several_values_stops_the_resend(self, unit_and_device):
        unit, device = unit_and_device
        unit.applies = [False]
        older = asyncio.create_task(
            device.write_attributes_confirmed(HEAT_ON, verify=True, verify_delay=0.05, retries=1)
        )
        await asyncio.sleep(0.01)

        await device.write_attribute(InOperationPowerMessage, InOperationPower.OFF)
        result = await older

        assert len(unit.writes) == 2
        assert result.outcome == "superseded"

    @pytest.mark.parametrize("destination", [None, "200001"])
    async def test_unrelated_write_does_not_stop_the_resend(self, unit_and_device, destination):
        unit, device = unit_and_device
        unit.applies = [False]
        older = await self.older_write(device, verify_delay=0.05)

        # Another message on this unit, or the same message on another unit.
        if destination is None:
            await device.write_attribute(InOperationPowerMessage, InOperationPower.ON_STATE_1)
        else:
            await device.write_attribute(self.TARGET, 35.0, destination=destination)
            unit.values[self.TARGET.MESSAGE_ID] = self.TARGET.to_bytes(30.0)
        result = await older

        assert self.written(unit)[-1] == 33.0
        assert result.outcome == "ack"
        assert result.verified is True


def send_message_for(message_class, value) -> SendMessage:
    return SendMessage(MESSAGE_ID=message_class.MESSAGE_ID, PAYLOAD=message_class.to_bytes(value))


def other_device(device) -> NasaDevice:
    """A second device object on the same client, as for another address."""
    parser = NasaPacketParser(config=device.config)
    return NasaDevice("200001", AddressClass.INDOOR, parser, device.config, device._client)


async def newer_write(how, device, message_class, value):
    """Write to the unit by a route that does not go through ``device``."""
    if how == "other device":
        await other_device(device).write_attribute(message_class, value, destination=ADDRESS)
    else:
        await device._client.send_message(
            destination=ADDRESS, request_type=DataType.REQUEST, messages=[send_message_for(message_class, value)]
        )


async def run_retry_manager(client, seconds=1.3):
    """Let the client's retry manager make at least one pass."""
    task = asyncio.create_task(client._retry_manager())
    await asyncio.sleep(seconds)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class TestWriteOwnership:
    """The newest write owns each message of a unit, however it was sent."""

    @pytest.mark.parametrize("how", ["other device", "client"])
    async def test_lost_ack_is_not_retried_over_a_newer_overlapping_write(self, unit_and_device, how):
        unit, device = unit_and_device
        unit.acks = [False]
        older = asyncio.create_task(device.write_attributes_confirmed(HEAT_ON, mode=DataType.REQUEST))
        await asyncio.sleep(0.02)

        await newer_write(how, device, InOperationPowerMessage, InOperationPower.OFF)
        await run_retry_manager(device._client)
        result = await asyncio.wait_for(older, timeout=1)

        assert len(unit.writes) == 2
        assert unit.values[InOperationPowerMessage.MESSAGE_ID] == InOperationPowerMessage.to_bytes(InOperationPower.OFF)
        assert result.outcome == "superseded"
        assert device._client._pending_writes == {}

    async def test_lost_ack_is_retried_when_nothing_newer_was_written(self, unit_and_device):
        unit, device = unit_and_device
        unit.acks = [False]
        older = asyncio.create_task(device.write_attributes_confirmed(HEAT_ON))
        await asyncio.sleep(0.02)

        await run_retry_manager(device._client)

        assert (await older).outcome == "ack"
        assert len(unit.writes) == 2

    async def test_newer_write_during_a_retry_pass_stops_the_other_retry(self, unit_and_device):
        unit, device = unit_and_device
        unit.acks = [False, False]
        await device.write_attribute(InOperationModeMessage, InOperationMode.HEAT)
        await device.write_attribute(InOperationPowerMessage, InOperationPower.ON_STATE_1)
        send = unit.send_command

        async def switch_off_during_first_retry(message):
            number = await send(message)
            if len(unit.writes) == 3:
                await device.write_attribute(InOperationPowerMessage, InOperationPower.OFF)
            return number

        device._client.send_command = switch_off_during_first_retry
        await run_retry_manager(device._client)

        power = InOperationPowerMessage.MESSAGE_ID
        assert [w[power] for w in unit.writes if power in w] == [
            InOperationPowerMessage.to_bytes(InOperationPower.ON_STATE_1),
            InOperationPowerMessage.to_bytes(InOperationPower.OFF),
        ]

    async def test_newer_write_while_the_older_one_is_queuing(self, unit_and_device):
        unit, device = unit_and_device
        unit.acks = [False]
        send = unit.send_command

        async def switch_off_before_returning(message):
            number = await send(message)
            if len(unit.writes) == 1:
                await device.write_attribute(InOperationPowerMessage, InOperationPower.OFF)
            return number

        device._client.send_command = switch_off_before_returning
        result = await device.write_attributes_confirmed(HEAT_ON, timeout=1)

        assert result.outcome == "superseded"
        await asyncio.sleep(0)  # the newer write's ACK arrives
        assert device._client._pending_writes == {}

    async def test_newer_plain_write_does_not_hand_its_ack_to_the_older_write(self, unit_and_device):
        unit, device = unit_and_device
        unit.acks = [False]
        older = asyncio.create_task(device.write_attributes_confirmed(HEAT_ON, timeout=1))
        await asyncio.sleep(0.02)

        await device.write_attributes(
            {InOperationModeMessage: InOperationMode.COOL, InOperationPowerMessage: InOperationPower.OFF}
        )

        assert (await older).outcome == "superseded"

    @pytest.mark.parametrize("how", ["other device", "client"])
    async def test_write_by_another_route_stops_the_resend(self, unit_and_device, how):
        unit, device = unit_and_device
        unit.applies = [False]
        older = asyncio.create_task(
            device.write_attributes_confirmed(HEAT_ON, verify=True, verify_delay=0.05, retries=1)
        )
        await asyncio.sleep(0.01)

        await newer_write(how, device, InOperationPowerMessage, InOperationPower.OFF)
        result = await older

        assert len(unit.writes) == 2
        assert result.outcome == "superseded"


class TestSupersededResultOrdering:
    """A superseded write says so, whatever the read-back would have shown."""

    async def write_while_reading(self, unit, device, **kwargs):
        answer = device._client.nasa_read

        async def read(msgs, destination):
            await device.write_attribute(InWaterOutletTargetTemperature, 35.0)
            # The unit has not caught up yet: it still reports the older value.
            unit.values[InWaterOutletTargetTemperature.MESSAGE_ID] = InWaterOutletTargetTemperature.to_bytes(33.0)
            await answer(msgs, destination)

        device._client.nasa_read = read
        return await device.write_attribute_confirmed(InWaterOutletTargetTemperature, 33.0, verify=True, **kwargs)

    async def test_matching_read_back(self, unit_and_device):
        result = await self.write_while_reading(*unit_and_device)

        assert result.outcome == "superseded"
        assert result.verified is None

    async def test_unanswered_read_back(self, unit_and_device):
        unit, device = unit_and_device
        unit.answers_reads = False

        result = await self.write_while_reading(unit, device, verify_timeout=0.05)

        assert result.outcome == "superseded"
        assert result.verified is None

    async def test_superseded_while_settling_does_not_read(self, unit_and_device):
        unit, device = unit_and_device
        older = asyncio.create_task(
            device.write_attribute_confirmed(InWaterOutletTargetTemperature, 33.0, verify=True, verify_delay=0.05)
        )
        await asyncio.sleep(0.01)

        await device.write_attribute(InWaterOutletTargetTemperature, 35.0)

        assert (await older).outcome == "superseded"
        assert unit.read_times == []


class TestDestinationOverride:
    """Read-backs come from this device, so they cannot verify another one."""

    @pytest.mark.parametrize("method", ["write_attribute_confirmed", "write_attributes_confirmed"])
    async def test_verify_with_another_destination_is_rejected_before_sending(self, unit_and_device, method):
        unit, device = unit_and_device
        args = (InWaterOutletTargetTemperature, 35.0)
        if method == "write_attributes_confirmed":
            args = ({InWaterOutletTargetTemperature: 35.0},)

        with pytest.raises(ValueError, match="destination"):
            await getattr(device, method)(*args, verify=True, destination="200001")

        assert unit.writes == []
        assert unit.read_times == []

    async def test_verify_with_own_address_as_destination(self, unit_and_device):
        unit, device = unit_and_device

        result = await device.write_attribute_confirmed(
            InWaterOutletTargetTemperature, 35.0, verify=True, destination=ADDRESS
        )

        assert result.verified is True

    async def test_another_destination_without_verify_is_still_sent(self, unit_and_device):
        unit, device = unit_and_device

        result = await device.write_attribute_confirmed(InWaterOutletTargetTemperature, 35.0, destination="200001")

        assert result.outcome == "ack"
        assert unit.destinations == ["200001"]


class TestWriteAttributeConfirmed:
    """The single-value write_attribute_confirmed gains the same options."""

    async def test_resends_and_reads_again(self, unit_and_device):
        unit, device = unit_and_device
        unit.applies = [False, True]
        unit.settle_reads = 1

        result = await device.write_attribute_confirmed(
            InWaterOutletTargetTemperature, 35.0, verify=True, verify_attempts=2, retries=1
        )

        assert len(unit.writes) == 2
        assert result.verified is True
        assert result.device_value == 35.0
