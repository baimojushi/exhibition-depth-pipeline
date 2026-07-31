"""Shared constants and helpers for the exhibition ingest protocol."""
import hashlib
import json
import struct

PROTOCOL_VERSION = 1

# Control message types
MSG_HELLO = "hello"
MSG_HELLO_ACK = "hello_ack"
MSG_SESSION_START = "session_start"
MSG_SESSION_START_ACK = "session_start_ack"
MSG_CALIBRATION = "calibration"
MSG_FRAME = "frame"
MSG_CHUNK_END = "chunk_end"
MSG_CHUNK_ACK = "chunk_ack"
MSG_HEARTBEAT = "heartbeat"
MSG_SESSION_STOP = "session_stop"
MSG_SESSION_STOP_ACK = "session_stop_ack"
MSG_ERROR = "error"

# Session states
STATE_CREATED = "CREATED"
STATE_RECEIVING = "RECEIVING"
STATE_INTERRUPTED = "INTERRUPTED"
STATE_UPLOAD_COMPLETE = "UPLOAD_COMPLETE"
STATE_VALIDATING = "VALIDATING"
STATE_VALID = "VALID"
STATE_INVALID = "INVALID"

DEFAULT_WIDTH = 640
DEFAULT_HEIGHT = 480
DEFAULT_FPS = 15

# Binary data-channel frame: u32 frame_index | u32 payload_len | rgb | depth
DATA_FRAME_HEADER = struct.Struct("<II")


def make_msg(msg_type, seq, **fields):
    base = {"type": msg_type, "protocol_version": PROTOCOL_VERSION, "seq": seq}
    base.update(fields)
    return base


def dump_json(msg) -> str:
    return json.dumps(msg, separators=(",", ":"))


# ---- CRC32C (Castagnoli) -------------------------------------------------
# Prefer the C implementation (google-crc32c); fall back to a pure-python
# table-driven loop (slow, ~0.3 s/MB) when the wheel is unavailable.
try:
    import google_crc32c as _gcrc

    def crc32c(data: bytes) -> int:
        return _gcrc.value(data)
except ImportError:
    _CRC32C_TABLE = []
    for _i in range(256):
        _c = _i
        for _ in range(8):
            _c = (0x82F63B78 ^ (_c >> 1)) if (_c & 1) else (_c >> 1)
        _CRC32C_TABLE.append(_c)

    def crc32c(data: bytes, crc: int = 0) -> int:
        crc ^= 0xFFFFFFFF
        for byte in data:
            crc = _CRC32C_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
        return crc ^ 0xFFFFFFFF


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
