"""FSV 5021 decodes both the standard and the whole-degree high-byte form."""

import pytest

from pysamsungnasa.protocol.factory.messages.indoor import InFsv5021


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # Standard 0.1°C scaling.
        (b"\x00\x00", 0.0),
        (b"\x00\x32", 5.0),
        (b"\x01\x90", 40.0),
        # Whole degrees in the high byte (seen on an EHS mono with C-Kit).
        (b"\x05\x00", 5.0),
        (b"\x01\x00", 1.0),
        (b"\x28\x00", 40.0),
        # 0xFFFF stays "unavailable".
        (b"\xff\xff", None),
    ],
)
def test_fsv5021_payload_forms(payload, expected):
    """The offset reads as whole degrees whichever form the unit sends."""
    message = InFsv5021.parse_payload(payload)
    assert message.VALUE == expected
    assert message.RAW_PAYLOAD == payload


def test_fsv5021_out_of_range_high_byte_is_left_alone():
    """A high byte above the 0-40°C range is not reinterpreted."""
    assert InFsv5021.parse_payload(b"\x50\x00").VALUE == pytest.approx(2048.0)
