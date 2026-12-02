"""Tests for message subscriptions on a device and across all devices."""

from unittest.mock import Mock, patch

import pytest

from pysamsungnasa.helpers import hex2bin
from pysamsungnasa.nasa import SamsungNasa
from pysamsungnasa.protocol.factory.messages.indoor import (
    InOperationModeMessage,
    InOperationPowerMessage,
)


def _packet(source: str, message_id: int) -> bytes:
    """Build a one-message packet from source; 0x40xx messages carry one byte."""
    return hex2bin(source + "80FF01" + "80" + "15" + "01" + "01" + f"{message_id:04x}" + "01")


@pytest.fixture
def nasa():
    """A SamsungNasa with two indoor units and no real connection."""
    with patch("pysamsungnasa.nasa.NasaClient"):
        nasa = SamsungNasa(config={"device_path": "socket://localhost:8000"})
    nasa._add_device("200001")
    nasa._add_device("200002")
    return nasa


class TestDeviceSubscribeMessage:
    """NasaDevice.subscribe_message / unsubscribe_message."""

    @pytest.mark.asyncio
    async def test_called_only_for_its_message(self, nasa):
        """A subscriber hears its own message, not the device's other messages."""
        device = nasa.devices["200001"]
        callback = Mock()
        device.subscribe_message(InOperationPowerMessage, callback)

        await nasa.parser.parse_packet(_packet("200001", InOperationModeMessage.MESSAGE_ID))
        callback.assert_not_called()

        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))
        callback.assert_called_once()
        assert callback.call_args.args == (device,)
        assert callback.call_args.kwargs["messageNumber"] == InOperationPowerMessage.MESSAGE_ID

    @pytest.mark.asyncio
    async def test_not_called_for_other_devices(self, nasa):
        """A device subscription ignores the same message from another device."""
        callback = Mock()
        nasa.devices["200001"].subscribe_message(InOperationPowerMessage, callback)

        await nasa.parser.parse_packet(_packet("200002", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_returned_function_unsubscribes(self, nasa):
        """subscribe_message returns a function that ends the subscription."""
        callback = Mock()
        unsubscribe = nasa.devices["200001"].subscribe_message(InOperationPowerMessage, callback)

        unsubscribe()
        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_unsubscribe_message(self, nasa):
        """unsubscribe_message ends the subscription."""
        device = nasa.devices["200001"]
        callback = Mock()
        device.subscribe_message(InOperationPowerMessage, callback)

        device.unsubscribe_message(InOperationPowerMessage, callback)
        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_not_called()

    def test_unsubscribe_unknown_callback_is_ignored(self, nasa):
        """Unsubscribing a callback that was never subscribed does nothing."""
        nasa.devices["200001"].unsubscribe_message(InOperationPowerMessage, Mock())

    @pytest.mark.asyncio
    async def test_subscribing_twice_calls_once(self, nasa):
        """The same callback subscribed twice is called once per packet."""
        device = nasa.devices["200001"]
        callback = Mock()
        device.subscribe_message(InOperationPowerMessage, callback)
        device.subscribe_message(InOperationPowerMessage, callback)

        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_called_once()

    @pytest.mark.parametrize("message", [0x4000, "0x4000", InOperationPowerMessage(value=None)])
    def test_only_message_classes(self, nasa, message):
        """Only message classes can be subscribed to, not raw IDs or instances."""
        with pytest.raises(TypeError):
            nasa.devices["200001"].subscribe_message(message, Mock())


class TestClientSubscribeMessage:
    """SamsungNasa.subscribe_message / unsubscribe_message, for any device."""

    @pytest.mark.asyncio
    async def test_called_for_every_device(self, nasa):
        """A client subscriber hears the message from any device, with its source."""
        callback = Mock()
        nasa.subscribe_message(InOperationPowerMessage, callback)

        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))
        await nasa.parser.parse_packet(_packet("200002", InOperationPowerMessage.MESSAGE_ID))
        await nasa.parser.parse_packet(_packet("200001", InOperationModeMessage.MESSAGE_ID))

        assert [c.kwargs["source"] for c in callback.call_args_list] == ["200001", "200002"]
        assert all(c.kwargs["messageNumber"] == InOperationPowerMessage.MESSAGE_ID for c in callback.call_args_list)

    @pytest.mark.asyncio
    async def test_called_for_unknown_devices(self, nasa):
        """A client subscriber also hears devices the library has not added."""
        callback = Mock()
        nasa.subscribe_message(InOperationPowerMessage, callback)

        await nasa.parser.parse_packet(_packet("200003", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_called_once()
        assert callback.call_args.kwargs["source"] == "200003"

    @pytest.mark.asyncio
    async def test_returned_function_unsubscribes(self, nasa):
        """subscribe_message returns a function that ends the subscription."""
        callback = Mock()
        unsubscribe = nasa.subscribe_message(InOperationPowerMessage, callback)

        unsubscribe()
        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_unsubscribe_message(self, nasa):
        """unsubscribe_message ends the subscription."""
        callback = Mock()
        nasa.subscribe_message(InOperationPowerMessage, callback)

        nasa.unsubscribe_message(InOperationPowerMessage, callback)
        await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))

        callback.assert_not_called()

    @pytest.mark.parametrize("message", [0x4000, "0x4000", InOperationPowerMessage(value=None)])
    def test_only_message_classes(self, nasa, message):
        """Only message classes can be subscribed to, not raw IDs or instances."""
        with pytest.raises(TypeError):
            nasa.subscribe_message(message, Mock())

    @pytest.mark.asyncio
    async def test_failing_subscriber_does_not_stop_others(self, nasa):
        """An exception in one subscriber is logged; later subscribers and messages still run."""
        failing = Mock(side_effect=RuntimeError("boom"))
        later = Mock()
        nasa.subscribe_message(InOperationPowerMessage, failing)
        nasa.subscribe_message(InOperationPowerMessage, later)
        mode_callback = Mock()
        nasa.subscribe_message(InOperationModeMessage, mode_callback)
        # 0x40xx messages carry one byte: id 4000 = 01, id 4001 = 01.
        packet = hex2bin("200001" + "80FF01" + "80" + "15" + "01" + "02" + "400001" + "400101")

        await nasa.parser.parse_packet(packet)

        later.assert_called_once()
        mode_callback.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["device", "client"])
async def test_unsubscribing_during_a_callback_skips_no_one(nasa, scope):
    """A callback that unsubscribes itself does not make the next subscriber miss the packet."""
    target = nasa.devices["200001"] if scope == "device" else nasa
    later = Mock()

    def once(*_args, **_kwargs):
        target.unsubscribe_message(InOperationPowerMessage, once)

    target.subscribe_message(InOperationPowerMessage, once)
    target.subscribe_message(InOperationPowerMessage, later)

    await nasa.parser.parse_packet(_packet("200001", InOperationPowerMessage.MESSAGE_ID))

    later.assert_called_once()
