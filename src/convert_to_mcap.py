#!/usr/bin/env python3
"""MCAP conversion framework for exhibition sessions (P1-08).

Converts a stored capture session into a rosbag2-compatible .mcap file.

Topic draft (not frozen):
  /hp60c/rgb/image_raw    sensor_msgs/msg/Image  encoding=bgr8   step=width*3
  /hp60c/depth/image_raw  sensor_msgs/msg/Image  encoding=16UC1  step=width*2

CameraInfo is intentionally NOT produced: rgb_intrinsics /
depth_intrinsics / distortion / sdk_pointcloud_reference are recorded as
metadata.  depth_projection_mode is "registered" for sessions carrying a
real-device calibration (P1-07 expC freeze) and stays "unresolved" for
synthetic / simulator sessions.

The chunk payload carries no per-frame timestamps (protocol v1), so
timestamps are synthesized at i/fps and flagged timestamp_mode=synthetic.

Messages are serialized by hand in ROS2 CDR (XCDR1) layout, so the
converter has no ROS2 dependency; rosbag2 playback (P1-09) verifies the
schema interop.
"""
import argparse
import json
import struct
import sys
import time
from pathlib import Path

from mcap.writer import Writer

from exh_common import DATA_FRAME_HEADER

ROOT = Path("/srv/exhibition")

TOPIC_RGB = "/hp60c/rgb/image_raw"
TOPIC_DEPTH = "/hp60c/depth/image_raw"

IMG_MSG_TEXT = """std_msgs/Header header
uint32 height
uint32 width
string encoding
uint8 is_bigendian
uint32 step
uint8[] data
"""
SCHEMA_NAME = "sensor_msgs/msg/Image"


class CdrWriter:
    """ROS2 CDR serializer matching rclpy's XCDR2 byte layout.

    Observations from rclpy serialize_message() (Jazzy):
      * nested struct members carry a 4-byte member header (00 01 00 00
        for std_msgs/Header as Image member #1)
      * string length includes the null terminator
      * string objects are padded to a multiple of 4
      * Time/Duration and other primitives are plain aligned fields
    """

    def __init__(self):
        self.buf = bytearray()

    def _align(self, n):
        pad = (-len(self.buf)) % n
        if pad:
            self.buf += b"\x00" * pad

    def u8(self, v):
        self.buf.append(v & 0xFF)

    def u32(self, v):
        self._align(4)
        self.buf += struct.pack("<I", v)

    def i32(self, v):
        self._align(4)
        self.buf += struct.pack("<i", v)

    def xcdr_string(self, s):
        """XCDR2 string: u32 len(including null) + bytes + null.

        No trailing padding: the next member aligns itself (observed
        rclpy places is_bigendian right after the encoding string).
        """
        self._align(4)
        b = s.encode("utf-8") + b"\x00"
        self.buf += struct.pack("<I", len(b))
        self.buf += b

    def bytes_seq(self, b):
        self._align(4)
        self.buf += struct.pack("<I", len(b))
        self.buf += b


def serialize_image(sec, nanosec, frame_id, height, width,
                    encoding, step, data):
    w = CdrWriter()
    w.buf += b"\x00\x01\x00\x00"        # member header for std_msgs/Header
    w.i32(sec)
    w.u32(nanosec)
    w.xcdr_string(frame_id)
    w.u32(height)
    w.u32(width)
    w.xcdr_string(encoding)
    w.u8(0)                             # is_bigendian = false
    w.u32(step)
    w.bytes_seq(data)
    return bytes(w.buf)


def build_frame_index(session_id, width, height):
    """Scan all chunks and list frames as (frame_index, path, offset, len).

    Frames are then written in global frame-index order regardless of
    chunk arrival order (chunks may be delivered out of order).
    """
    incoming = ROOT / "incoming" / session_id / "chunks"
    frames = []
    for path in sorted(incoming.glob("chunk_*.bin")):
        data = path.read_bytes()
        off = 0
        n = len(data)
        while off + 8 <= n:
            (fidx, plen) = DATA_FRAME_HEADER.unpack_from(data, off)
            end = off + 8 + plen
            if end > n:
                break
            if plen == width * height * 3 + width * height * 2:
                frames.append((fidx, path, off + 8, plen))
            off = end
    frames.sort(key=lambda f: f[0])
    return frames


def convert_session(session_id, max_frames):
    session_dir = ROOT / "sessions" / session_id
    manifest = json.load(open(session_dir / "manifest.json"))
    cfg = manifest.get("capture_config", {})
    cal = manifest.get("calibration", {})
    width = int(cfg.get("width", 640))
    height = int(cfg.get("height", 480))
    fps = float(cfg.get("fps", 15.0))

    frames = build_frame_index(session_id, width, height)
    if max_frames:
        frames = frames[:max_frames]
    if not frames:
        raise LookupError("no frames found for session %s" % session_id)

    derived = session_dir / "derived"
    derived.mkdir(parents=True, exist_ok=True)
    out_path = derived / ("%s.mcap" % session_id)

    rgb_step = width * 3
    depth_step = width * 2
    rgb_len = width * height * 3

    # P1-07 freeze: depth projection mode is "registered" only when the
    # session carries a real-device calibration (expC checkerboard);
    # synthetic / simulator sessions stay "unresolved".
    calibrated = bool(cal.get("sdk_pointcloud_reference", False)) \
        and bool(cal.get("depth_intrinsics"))
    mode = "registered" if calibrated else "unresolved"
    camera_info = "calibrated:expC-3round-mean" if calibrated \
        else "draft-not-frozen"

    metadata = {
        "source_session": session_id,
        "source_state": str(manifest.get("state")),
        "depth_projection_mode": mode,
        "rgb_fmt": "bgr8",
        "depth_fmt": "16UC1",
        "fps": str(fps),
        "timestamp_mode": "synthetic",
        "camera_info": camera_info,
        "rgb_intrinsics_draft": json.dumps(cal.get("rgb_intrinsics", {}),
                                           separators=(",", ":")),
        "depth_intrinsics_draft": json.dumps(cal.get("depth_intrinsics", {}),
                                             separators=(",", ":")),
        "depth_intrinsics": json.dumps(cal.get("depth_intrinsics", {}),
                                       separators=(",", ":")),
        "distortion": json.dumps(cal.get("distortion", {}),
                                 separators=(",", ":")),
        "sdk_pointcloud_reference": str(calibrated).lower(),
        "converter_version": "p1-08",
    }

    t0 = time.monotonic()
    out_fh = open(out_path, "wb")
    writer = Writer(out_fh)
    writer.start(profile="ros2")
    schema_id = writer.register_schema(SCHEMA_NAME, "ros2msg",
                                       IMG_MSG_TEXT.encode())
    ch_rgb = writer.register_channel(TOPIC_RGB, "cdr", schema_id)
    ch_depth = writer.register_channel(TOPIC_DEPTH, "cdr", schema_id)
    writer.add_metadata("exhibition", metadata)
    n_rgb = n_depth = 0
    chunk_cache = {}

    def read_frame(fpath, offset, length):
        fh = chunk_cache.get(fpath)
        if fh is None:
            fh = open(fpath, "rb")
            chunk_cache[fpath] = fh
        fh.seek(offset)
        return fh.read(length)

    for i, (fidx, fpath, offset, plen) in enumerate(frames):
        payload = read_frame(fpath, offset, plen)
        rgb = payload[:rgb_len]
        depth = payload[rgb_len:]
        ts_ns = int(i / fps * 1e9)
        sec, nanosec = divmod(ts_ns, 1_000_000_000)
        writer.add_message(ch_rgb, ts_ns,
                           serialize_image(sec, nanosec, "hp60c_rgb",
                                           height, width, "bgr8",
                                           rgb_step, rgb),
                           ts_ns)
        writer.add_message(ch_depth, ts_ns,
                           serialize_image(sec, nanosec, "hp60c_depth",
                                           height, width, "16UC1",
                                           depth_step, depth),
                           ts_ns)
        n_rgb += 1
        n_depth += 1

    for fh in chunk_cache.values():
        fh.close()
    writer.finish()
    out_fh.close()

    return {
        "session_id": session_id,
        "output": str(out_path),
        "topics": [TOPIC_RGB, TOPIC_DEPTH],
        "schema": SCHEMA_NAME,
        "frames_written": {"rgb": n_rgb, "depth": n_depth},
        "bytes": out_path.stat().st_size,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "depth_projection_mode": mode,
        "camera_info": camera_info,
        "timestamp_mode": "synthetic",
    }


def verify_mcap(path):
    """Read the file back with the mcap library as a self-check."""
    from mcap.reader import make_reader
    with open(path, "rb") as fh:
        reader = make_reader(fh)
        schema_count = 0
        channel_count = 0
        message_count = 0
        topics = set()
        for schema, channel, message in reader.iter_messages():
            schema_count += 1
            channel_count += 1
            message_count += 1
            topics.add(channel.topic)
        md = list(reader.iter_metadata())
        return {
            "schemas_seen": schema_count,
            "channels_seen": channel_count,
            "messages_seen": message_count,
            "topics_seen": sorted(topics),
            "metadata_keys": sorted(md[0].metadata.keys()) if md else [],
        }


def main():
    ap = argparse.ArgumentParser(description="Convert session to MCAP")
    ap.add_argument("session_id")
    ap.add_argument("--max-frames", type=int, default=None,
                    help="limit frames for smoke tests")
    ap.add_argument("--verify", action="store_true",
                    help="self-verify the produced file by reading it back")
    ap.add_argument("--pretty", action="store_true")
    args = ap.parse_args()

    report = convert_session(args.session_id, args.max_frames)
    if args.verify:
        report["self_verify"] = verify_mcap(report["output"])
    if args.pretty:
        json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(json.dumps(report, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
