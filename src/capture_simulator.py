#!/usr/bin/env python3
"""Capture simulator: synthetic RGB-D capture client for the exhibition ingest
service.  Generates 15 FPS 640x480 BGR8 + uint16 depth frames, groups them
into chunks, and supports fault injection (connection drop, duplicate chunk,
bad CRC, out-of-order chunks).  Can optionally replay frames from a real
HP60C sample file when one becomes available.
"""
import argparse
import asyncio
import json
import os
import random
import struct
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import websockets  # noqa: E402

from exh_common import (  # noqa: E402
    DATA_FRAME_HEADER,
    MSG_CALIBRATION,
    MSG_CHUNK_ACK,
    MSG_CHUNK_END,
    MSG_FRAME,
    MSG_HEARTBEAT,
    MSG_HELLO,
    MSG_SESSION_START,
    MSG_SESSION_STOP,
    MSG_SESSION_STOP_ACK,
    crc32c,
    dump_json,
    make_msg,
)

RANDOM = random.Random(20260731)


def synthetic_frame(width, height, frame_index):
    """BGR8 noise + uint16 depth (mm), deterministic per frame index."""
    rgb = bytes(
        RANDOM.getrandbits(8)
        for _ in range(width * height * 3)
    )
    depth = struct.pack(
        "<%dH" % (width * height),
        *[500 + RANDOM.randrange(4500) for _ in range(width * height)],
    )
    return rgb, depth


class RealSampleReader:
    """Placeholder reader for a real HP60C sample file.

    Expected layout (documented, not yet produced):
      magic  'HP60CRAW1'
      u32 width, u32 height, u16 depth_unit_um
      then repeated frames: u64 ts_us, rgb (w*h*3), depth (w*h*2)
    """

    def __init__(self, path):
        self.path = path
        self._fh = open(path, "rb")
        magic = self._fh.read(8)
        if magic != b"HP60CRAW1":
            raise ValueError("not an HP60C sample file: %s" % path)
        (self.width, self.height, self.depth_unit_um) = struct.unpack(
            "<IIH", self._fh.read(10)
        )
        self._next_index = 0

    def next_frame(self):
        hdr = self._fh.read(8)
        if len(hdr) != 8:
            return None
        (ts_us, ) = struct.unpack("<Q", hdr)
        rgb = self._fh.read(self.width * self.height * 3)
        depth = self._fh.read(self.width * self.height * 2)
        idx = self._next_index
        self._next_index += 1
        return idx, ts_us, rgb, depth

    def close(self):
        self._fh.close()


async def run_simulator(args):
    ctrl_uri = "ws://%s:%d/ws/control" % (args.host, args.port)
    data_uri = "ws://%s:%d/ws/data" % (args.host, args.port)
    width, height = args.width, args.height
    fps = args.fps
    chunk_frames = args.chunk_frames

    reader = None
    if args.real_sample:
        reader = RealSampleReader(args.real_sample)
        width, height = reader.width, reader.height
    else:
        reader = None

    seq = 0

    def next_seq():
        nonlocal seq
        seq += 1
        return seq

    async def connect_with_retry(uri):
        while True:
            try:
                return await websockets.connect(uri, max_size=None)
            except OSError as exc:
                print("connect %s failed: %s (retry in 2s)" % (uri, exc))
                await asyncio.sleep(2)

    ctrl = await connect_with_retry(ctrl_uri)
    data = await connect_with_retry(data_uri)
    print("connected control+data")

    # HELLO
    await ctrl.send(dump_json(make_msg(MSG_HELLO, next_seq(),
                                       device_id=args.device_id,
                                       sdk_version="simulator-0.1")))
    reply = json.loads(await ctrl.recv())
    print("hello_ack:", reply)
    if reply["type"] != MSG_HELLO_ACK:
        print("unexpected reply:", reply)
        return 1

    # SESSION_START
    await ctrl.send(dump_json(make_msg(MSG_SESSION_START, next_seq(),
                                       session_id=str(uuid.uuid4()),
                                       resume=False,
                                       capture_config={
                                           "width": width,
                                           "height": height,
                                           "rgb_fmt": "bgr8",
                                           "depth_fmt": "uint16",
                                           "fps": fps,
                                           "depth_unit_mm": 1.0,
                                       })))
    reply = json.loads(await ctrl.recv())
    print("session_start_ack:", reply)
    if reply["type"] != MSG_SESSION_START_ACK:
        print("unexpected reply:", reply)
        return 1
    session_id = reply["session_id"]

    # CALIBRATION
    calib = {
        "type": MSG_CALIBRATION,
        "protocol_version": 1,
        "seq": next_seq(),
        "rgb_intrinsics": {"fx": 386.0, "fy": 386.0, "cx": 320.0, "cy": 240.0},
        "depth_intrinsics": {"fx": 386.0, "fy": 386.0, "cx": 320.0, "cy": 240.0},
        "rgb_to_depth": {"rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                         "translation": [0.0, 0.0, 0.0]},
        "sdk_pointcloud_reference": False,
        "calibration_hash": "sim-camera-default",
    }
    await ctrl.send(dump_json(calib))
    print("calibration sent")

    # capture loop
    frame_index = 0
    chunk_index = 0
    chunk_payload = bytearray()
    chunk_frames_first = 0
    sent_chunks = []
    last_heartbeat = time.monotonic()
    stop_reason = "normal"

    def make_chunk(chunk_payload_bytes, first_frame, last_frame, count, crc):
        return make_msg(
            MSG_CHUNK_END, next_seq(),
            chunk_index=chunk_index,
            chunk_id=str(uuid.uuid4()),
            first_frame=first_frame,
            last_frame=last_frame,
            frame_count=count,
            crc32c="%08x" % crc,
        )

    async def send_chunk(payload_bytes, first_frame, last_frame, count,
                         bad_crc=False, reorder_delay=0.0):
        nonlocal chunk_index
        if reorder_delay:
            await asyncio.sleep(reorder_delay)
        crc = crc32c(payload_bytes)
        if bad_crc:
            crc ^= 0xDEADBEEF
        msg = make_chunk(payload_bytes, first_frame, last_frame, count, crc)
        await ctrl.send(dump_json(msg))
        await data.send(payload_bytes)
        reply = json.loads(await ctrl.recv())
        print("chunk %d -> %s (crc_ok=%s)" % (
            chunk_index, reply.get("type"),
            reply.get("crc_ok", "?")))
        if reply["type"] != MSG_CHUNK_ACK:
            print("chunk rejected:", reply)
        chunk_index += 1

    while True:
        if args.drop_connection is not None and frame_index == args.drop_connection:
            print("FAULT: dropping connection at frame %d" % frame_index)
            await ctrl.close()
            await data.close()
            return 0

        if frame_index >= args.total_frames:
            break

        if reader is not None:
            nxt = reader.next_frame()
            if nxt is None:
                break
            idx, ts_us, rgb, depth = nxt
        else:
            idx = frame_index
            ts_us = int(time.time() * 1_000_000)
            rgb, depth = synthetic_frame(width, height, idx)

        rgb_bytes, depth_bytes = len(rgb), len(depth)
        payload = bytearray()
        payload += DATA_FRAME_HEADER.pack(idx, rgb_bytes + depth_bytes)
        payload += rgb
        payload += depth
        chunk_payload += payload
        if len(sent_chunks) == 0:
            chunk_frames_first = idx

        await ctrl.send(dump_json(make_msg(
            MSG_FRAME, next_seq(),
            frame_index=idx,
            device_timestamp_us=ts_us,
            rgb_bytes=rgb_bytes,
            depth_bytes=depth_bytes,
            crc32c_rgb="%08x" % crc32c(rgb),
            crc32c_depth="%08x" % crc32c(depth),
        )))
        await data.send(bytes(payload))
        frame_index += 1

        # heartbeat
        now = time.monotonic()
        if now - last_heartbeat >= args.heartbeat_s:
            await ctrl.send(dump_json(make_msg(MSG_HEARTBEAT, next_seq())))
            last_heartbeat = now

        # chunk boundary
        if frame_index % chunk_frames == 0 and len(chunk_payload) > 0:
            payload_bytes = bytes(chunk_payload)
            chunk_payload.clear()
            sent_chunks.append(payload_bytes)
            last_frame = frame_index - 1

            if args.crc_error is not None and chunk_index == args.crc_error:
                print("FAULT: sending chunk %d with corrupted CRC" % chunk_index)
                await send_chunk(payload_bytes, chunk_frames_first,
                                 last_frame, chunk_frames, bad_crc=True)
            elif args.duplicate_chunk is not None and chunk_index == args.duplicate_chunk:
                print("FAULT: duplicating chunk %d" % chunk_index)
                await send_chunk(payload_bytes, chunk_frames_first,
                                 last_frame, chunk_frames)
                await send_chunk(payload_bytes, chunk_frames_first,
                                 last_frame, chunk_frames)
            elif args.reorder and chunk_index == 0:
                # hold this chunk, send it after the next one
                pass
            else:
                await send_chunk(payload_bytes, chunk_frames_first,
                                 last_frame, chunk_frames)

        await asyncio.sleep(1.0 / fps)

    # out-of-order flush: send held chunk 0 after chunk 1
    if args.reorder and len(sent_chunks) >= 2:
        held = sent_chunks[0]
        print("FAULT: reordered chunk 0 delivered last")
        await send_chunk(held, 0, chunk_frames - 1, chunk_frames)

    # SESSION_STOP
    await ctrl.send(dump_json(make_msg(
        MSG_SESSION_STOP, next_seq(),
        reason=stop_reason,
        stats={"frames_sent": frame_index, "chunks_sent": len(sent_chunks)},
    )))
    reply = json.loads(await ctrl.recv())
    print("session_stop_ack:", reply)
    if reply["type"] != MSG_SESSION_STOP_ACK:
        print("unexpected reply:", reply)
        return 1

    await ctrl.close()
    await data.close()
    if reader:
        reader.close()
    print("simulator done: frames=%d chunks=%d session=%s"
          % (frame_index, len(sent_chunks), session_id))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Exhibition capture simulator")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--fps", type=float, default=15.0)
    ap.add_argument("--total-frames", type=int, default=150)
    ap.add_argument("--chunk-frames", type=int, default=30)
    ap.add_argument("--heartbeat-s", type=float, default=5.0)
    ap.add_argument("--device-id", default="sim-01")
    ap.add_argument("--real-sample", default=None,
                    help="path to HP60C sample file (optional)")
    ap.add_argument("--drop-connection", type=int, default=None,
                    help="drop connection after N frames (fault injection)")
    ap.add_argument("--duplicate-chunk", type=int, default=None,
                    help="duplicate chunk N (fault injection)")
    ap.add_argument("--crc-error", type=int, default=None,
                    help="corrupt CRC of chunk N (fault injection)")
    ap.add_argument("--reorder", action="store_true",
                    help="deliver chunk 0 after chunk 1 (fault injection)")
    args = ap.parse_args()
    try:
        rc = asyncio.run(run_simulator(args))
    except KeyboardInterrupt:
        rc = 130
    sys.exit(rc)


if __name__ == "__main__":
    main()
