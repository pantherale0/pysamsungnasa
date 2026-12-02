"""Confirmed writes: several values per packet, settle time, resends and match rules.

A fake indoor unit stands in for the bus: it acknowledges writes, applies
them when told to, and answers read requests through the real parser.
"""

import asyncio
import time

import pytest

from pysamsungnasa.config import NasaConfig
from pysamsungnasa.device import NasaDevice
from pysamsungnasa.helpers import hex2bin
from pysamsungnasa.protocol.enum import AddressClass, DataType, InOperationMode, InOperationPower
from pysamsungnasa.protocol.factory.messages.indoor import (
    InOperationModeMessage,
    InOperationPowerMessage,
    InWaterOutletTargetTemperature,
)
from pysamsungnasa.protocol.parser import NasaPacketParser

ADDRESS = "200000"


class FakeUnit:
    """An indoor unit that ACKs writes and answers reads with its current values."""

    def __init__(self, parser: NasaPacketParser) -> None:
        self.parser = parser
        self.values: dict[int, bytes] = {}
        self.writes: list[dict[int, bytes]] = []
        self.write_times: list[float] = []
        self.read_times: list[float] = []
        # One entry per write: whether the unit applies it. Missing = applies.
        self.applies: list[bool] = []
        # Reads the unit lets pass before an applied write shows up.
        self.settle_reads = 0
        self.answers_reads = True
        self.outcome = "ack"
        self._pending: dict[int, bytes] = {}

    async def send_message(self, destination, request_type, messages, source=None, completion_future=None):
        written = {m.MESSAGE_ID: m.PAYLOAD for m in messages}
        index = len(self.writes)
        self.writes.append(written)
        self.write_times.append(time.monotonic())
        if self.outcome == "ack" and (index >= len(self.applies) or self.applies[index]):
            if self.settle_reads:
                self._pending = dict(written)
            else:
                self.values.update(written)
        if completion_future is not None:
            completion_future.set_result(self.outcome)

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
    """A real device and parser wired to the fake unit."""
    config = NasaConfig(device_path="socket://localhost:8000")
    parser = NasaPacketParser(config=config)
    unit = FakeUnit(parser)
    device = NasaDevice(
        address=ADDRESS, device_type=AddressClass.INDOOR, packet_parser=parser, config=config, client=unit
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

    @pytest.mark.parametrize(
        ("expected", "reported", "matches"),
        [
            (InOperationPower.ON_STATE_1, InOperationPower.ON_STATE_2, True),
            (InOperationPower.OFF, InOperationPower.OFF, True),
            (InOperationPower.OFF, InOperationPower.ON_STATE_1, False),
            (InOperationPower.ON_STATE_2, InOperationPower.OFF, False),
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
