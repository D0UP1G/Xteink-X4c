"""Binary chunked BLE GATT framing codec matching docs/protocol.md §1.2.3.

Wire layout (Little-Endian):
- Every chunk has a 5-byte base header: [flags:u8, msg_id:u16le, seq:u16le]
- First chunk (flags & FLAG_FIRST, seq == 0) adds 6 bytes:
  [total_len:u32le, crc16:u16le] followed by UTF-8 payload slice.
- Continuation chunks follow the 5-byte header directly with UTF-8 payload slice.
- Abort frames are exactly 5 bytes: [FLAG_ABORT, msg_id_lo, msg_id_hi, 0, 0].

Raw UTF-8 bytes are sliced blindly across chunk boundaries and decoded only after
full reassembly and CRC-16/CCITT-FALSE verification, preserving multi-byte Cyrillic.
"""

from __future__ import annotations

from enum import Enum
import struct
import time

# Custom 128-bit UUIDs (ASCII suffix "Xteink" = 587465696e6b)
BLE_SERVICE_UUID = "8f4e0001-6b7a-4c3e-9a1d-587465696e6b"
BLE_RX_CHAR_UUID = "8f4e0002-6b7a-4c3e-9a1d-587465696e6b"
BLE_TX_CHAR_UUID = "8f4e0003-6b7a-4c3e-9a1d-587465696e6b"
DEFAULT_BLE_NAME = "X4C-RPi-Hub"

FLAG_FIRST = 0x01
FLAG_LAST = 0x02
FLAG_ABORT = 0x04
_VALID_FLAGS_MASK = FLAG_FIRST | FLAG_LAST | FLAG_ABORT

HEADER_SIZE = 5
FIRST_PREFIX_SIZE = 6
FIRST_HEADER_SIZE = HEADER_SIZE + FIRST_PREFIX_SIZE  # 11

MIN_MTU = 23
MIN_CHUNK_LIMIT = 20
MAX_CHUNK_LIMIT = 244

MAX_WIRE_PAYLOAD_BYTES = 65535
MAX_REQUEST_BYTES = 32768
MAX_RESPONSE_BYTES = 49152

_BASE_HEADER_STRUCT = struct.Struct("<BHH")
_FIRST_HEADER_STRUCT = struct.Struct("<BHHIH")


class FeedStatus(str, Enum):
    NEED_MORE = "need_more"
    COMPLETE = "complete"
    ABORTED = "aborted"
    ERROR = "error"


def crc16_ccitt(data: bytes | bytearray | memoryview) -> int:
    """CRC-16/CCITT-FALSE (poly=0x1021, init=0xFFFF, no reflection, xorout=0)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def clamp_chunk_limit(negotiated_mtu: int) -> int:
    """Return max ATT payload bytes per BLE write/notify PDU: clamp(mtu - 3, 20, 244)."""
    return max(MIN_CHUNK_LIMIT, min(MAX_CHUNK_LIMIT, int(negotiated_mtu) - 3))


def encode_abort(msg_id: int) -> bytes:
    """Encode a 5-byte abort frame for an in-flight message."""
    if not (1 <= msg_id <= 65535):
        raise ValueError(f"msg_id must be in 1..65535, got {msg_id}")
    return _BASE_HEADER_STRUCT.pack(FLAG_ABORT, msg_id, 0)


def encode_frames(
    msg_id: int,
    payload: bytes | str,
    negotiated_mtu: int = 247,
    *,
    max_payload_bytes: int = MAX_WIRE_PAYLOAD_BYTES,
) -> list[bytes]:
    """Slice a UTF-8 JSON payload into binary GATT chunks matching protocol.md §1.2.3."""
    if not (1 <= msg_id <= 65535):
        raise ValueError(f"msg_id must be in 1..65535, got {msg_id}")

    raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    total_len = len(raw)
    effective_max = min(int(max_payload_bytes), MAX_WIRE_PAYLOAD_BYTES)
    if total_len == 0 or total_len > effective_max:
        raise ValueError(f"payload length {total_len} out of bounds (1..{effective_max})")

    chunk_limit = clamp_chunk_limit(negotiated_mtu)
    first_data_cap = chunk_limit - FIRST_HEADER_SIZE
    cont_data_cap = chunk_limit - HEADER_SIZE
    crc = crc16_ccitt(raw)

    chunks: list[bytes] = []
    offset = 0
    seq = 0

    while offset < total_len:
        if seq == 0:
            take = min(total_len - offset, first_data_cap)
            flags = FLAG_FIRST
            if offset + take == total_len:
                flags |= FLAG_LAST
            header = _FIRST_HEADER_STRUCT.pack(flags, msg_id, seq, total_len, crc)
            chunks.append(header + raw[offset : offset + take])
        else:
            take = min(total_len - offset, cont_data_cap)
            flags = FLAG_LAST if (offset + take == total_len) else 0
            header = _BASE_HEADER_STRUCT.pack(flags, msg_id, seq)
            chunks.append(header + raw[offset : offset + take])
        offset += take
        seq += 1
        if seq > 65535:
            raise ValueError("sequence counter overflow")

    return chunks


class FrameReassembler:
    """Stateful single-link reassembler for chunked BLE GATT messages."""

    def __init__(
        self,
        max_payload_bytes: int = MAX_REQUEST_BYTES,
        *,
        timeout_sec: float | None = None,
    ) -> None:
        self.max_payload_bytes = min(int(max_payload_bytes), MAX_WIRE_PAYLOAD_BYTES)
        self.timeout_sec = timeout_sec
        self._buffer = bytearray()
        self._payload = b""
        self._active_msg_id = 0
        self._expected_seq = 0
        self._expected_len = 0
        self._expected_crc = 0
        self._in_progress = False
        self._last_activity = 0.0
        self._error = ""

    @property
    def message_id(self) -> int:
        return self._active_msg_id

    @property
    def payload(self) -> bytes:
        return self._payload

    @property
    def error_reason(self) -> str:
        return self._error

    @property
    def in_progress(self) -> bool:
        return self._in_progress

    def reset(self) -> None:
        """Clear any in-flight reassembly state."""
        self._buffer.clear()
        self._payload = b""
        self._active_msg_id = 0
        self._expected_seq = 0
        self._expected_len = 0
        self._expected_crc = 0
        self._in_progress = False
        self._last_activity = 0.0
        self._error = ""

    def _fail(self, reason: str, msg_id: int | None = None) -> FeedStatus:
        keep_id = self._active_msg_id if msg_id is None else msg_id
        self._buffer.clear()
        self._payload = b""
        self._in_progress = False
        self._expected_seq = 0
        self._expected_len = 0
        self._expected_crc = 0
        self._last_activity = 0.0
        self._active_msg_id = keep_id
        self._error = reason
        return FeedStatus.ERROR

    def feed_chunk(self, data: bytes | bytearray | memoryview) -> FeedStatus:
        """Feed one raw ATT write/notify chunk and return the updated reassembly status."""
        chunk = bytes(data)
        if len(chunk) < HEADER_SIZE:
            return self._fail("frame too short", msg_id=0)

        flags, msg_id, seq = _BASE_HEADER_STRUCT.unpack_from(chunk, 0)
        if flags & ~_VALID_FLAGS_MASK:
            return self._fail("reserved flag bits set", msg_id=msg_id)

        if flags & FLAG_ABORT:
            if flags != FLAG_ABORT or seq != 0 or len(chunk) != HEADER_SIZE:
                return self._fail("malformed abort frame", msg_id=msg_id)
            self.reset()
            self._active_msg_id = msg_id
            return FeedStatus.ABORTED

        now = time.monotonic()

        if flags & FLAG_FIRST:
            # A new FLAG_FIRST always resets any incomplete prior transfer on this link.
            self.reset()
            self._active_msg_id = msg_id
            if not (1 <= msg_id <= 65535):
                return self._fail("invalid msg_id", msg_id=msg_id)
            if seq != 0:
                return self._fail("first chunk must have seq=0", msg_id=msg_id)
            if len(chunk) < FIRST_HEADER_SIZE:
                return self._fail("first chunk shorter than 11 bytes", msg_id=msg_id)

            _, _, _, total_len, crc16 = _FIRST_HEADER_STRUCT.unpack_from(chunk, 0)
            if total_len == 0 or total_len > self.max_payload_bytes:
                return self._fail(f"total_len {total_len} out of bounds", msg_id=msg_id)

            slice_bytes = chunk[FIRST_HEADER_SIZE:]
            if len(slice_bytes) > total_len:
                return self._fail("payload overflow in first chunk", msg_id=msg_id)

            self._expected_len = total_len
            self._expected_crc = crc16
            self._buffer.extend(slice_bytes)
            self._expected_seq = 1
            self._in_progress = True
            self._last_activity = now

            if flags & FLAG_LAST:
                return self._finalize()
            return FeedStatus.NEED_MORE

        # Continuation chunk
        if not self._in_progress:
            return self._fail("unexpected continuation frame", msg_id=msg_id)

        if self.timeout_sec is not None and (now - self._last_activity) > self.timeout_sec:
            return self._fail("frame reassembly timed out", msg_id=msg_id)

        if msg_id != self._active_msg_id:
            return self._fail("msg_id mismatch in continuation frame", msg_id=msg_id)
        if seq != self._expected_seq:
            return self._fail(f"seq mismatch: expected {self._expected_seq}, got {seq}", msg_id=msg_id)

        slice_bytes = chunk[HEADER_SIZE:]
        if len(self._buffer) + len(slice_bytes) > self._expected_len:
            return self._fail("payload overflow in continuation chunk", msg_id=msg_id)

        self._buffer.extend(slice_bytes)
        self._expected_seq += 1
        self._last_activity = now

        if flags & FLAG_LAST:
            return self._finalize()
        return FeedStatus.NEED_MORE

    def _finalize(self) -> FeedStatus:
        if len(self._buffer) != self._expected_len:
            return self._fail(
                f"length mismatch: expected {self._expected_len}, got {len(self._buffer)}",
                msg_id=self._active_msg_id,
            )
        actual_crc = crc16_ccitt(self._buffer)
        if actual_crc != self._expected_crc:
            return self._fail(
                f"crc16 mismatch: expected 0x{self._expected_crc:04X}, got 0x{actual_crc:04X}",
                msg_id=self._active_msg_id,
            )
        self._payload = bytes(self._buffer)
        self._buffer.clear()
        self._in_progress = False
        self._last_activity = 0.0
        self._error = ""
        return FeedStatus.COMPLETE


class BleFrameCodec:
    """Convenience namespace bundling protocol constants and framing helpers."""

    SERVICE_UUID = BLE_SERVICE_UUID
    RX_CHAR_UUID = BLE_RX_CHAR_UUID
    TX_CHAR_UUID = BLE_TX_CHAR_UUID
    DEFAULT_NAME = DEFAULT_BLE_NAME

    FLAG_FIRST = FLAG_FIRST
    FLAG_LAST = FLAG_LAST
    FLAG_ABORT = FLAG_ABORT

    MAX_REQUEST_BYTES = MAX_REQUEST_BYTES
    MAX_RESPONSE_BYTES = MAX_RESPONSE_BYTES

    crc16_ccitt = staticmethod(crc16_ccitt)
    clamp_chunk_limit = staticmethod(clamp_chunk_limit)
    encode_abort = staticmethod(encode_abort)
    encode_frames = staticmethod(encode_frames)
    Reassembler = FrameReassembler
