#!/usr/bin/env python3
"""Exhibition Ingest Service (P0-04).

Dual WebSocket server:
  /ws/control  - JSON control messages (hello, session_start, calibration,
                 frame, chunk_end, heartbeat, session_stop, disk_status)
  /ws/data     - binary chunk payloads, framed as [u32 chunk_index][payload]

Guarantees:
  * no chunk_ack before the full payload is durably written (.part -> fsync
    -> rename .bin)
  * duplicate chunk_index rejected (idempotent re-ack)
  * out-of-order chunk delivery accepted
  * CRC32C checked against the value carried by chunk_end
  * heartbeat timeout -> session INTERRUPTED
  * resume supported via session_start {resume: true}
"""
import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import struct
import time
from pathlib import Path

import websockets

from exh_common import (
    MSG_CALIBRATION,
    MSG_CHUNK_ACK,
    MSG_CHUNK_END,
    MSG_ERROR,
    MSG_FRAME,
    MSG_HEARTBEAT,
    MSG_HELLO,
    MSG_HELLO_ACK,
    MSG_SESSION_START,
    MSG_SESSION_START_ACK,
    MSG_SESSION_STOP,
    MSG_SESSION_STOP_ACK,
    STATE_CREATED,
    STATE_INTERRUPTED,
    STATE_RECEIVING,
    STATE_UPLOAD_COMPLETE,
    crc32c,
)

ROOT = Path("/srv/exhibition")
INCOMING = ROOT / "incoming"
SESSIONS = ROOT / "sessions"
LOGS = ROOT / "logs"
HEARTBEAT_TIMEOUT_S = 30.0
SCAN_INTERVAL_S = 5.0


class Session:
    def __init__(self, session_id, capture_config, resume=False):
        self.session_id = session_id
        self.config = capture_config
        self.calibration = None
        self.resume = resume
        self.state = STATE_CREATED
        self.received = {}            # chunk_index -> ChunkRecord
        self.expected = {}            # chunk_index -> dict (crc from chunk_end)
        self.last_activity = time.monotonic()
        self.ctrl_ws = None
        self.data_ws = None
        self.stats = {"frames": 0, "chunks": 0, "bytes": 0}
        self.incoming_dir = INCOMING / session_id
        self.session_dir = SESSIONS / session_id

    def touch(self):
        self.last_activity = time.monotonic()


class ChunkRecord:
    __slots__ = ("chunk_id", "index", "first_frame", "last_frame",
                 "frame_count", "crc_expected", "path", "size")


def parse_data_frame(raw):
    """Return (chunk_index, payload) from a data-channel message."""
    return struct.unpack("<I", raw[:4])[0], raw[4:]


class IngestServer:
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.sessions = {}
        INCOMING.mkdir(parents=True, exist_ok=True)
        SESSIONS.mkdir(parents=True, exist_ok=True)
        LOGS.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ control
    async def handle_control(self, ws, path):
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    await self._send_error(ws, "bad_json", "invalid JSON")
                    continue
                await self._dispatch_control(ws, msg)
        except websockets.exceptions.ConnectionClosed:
            pass

    async def _dispatch_control(self, ws, msg):
        mtype = msg.get("type")
        if mtype == MSG_HELLO:
            await ws.send(json.dumps({
                "type": MSG_HELLO_ACK, "protocol_version": 1,
                "server_time_ms": int(time.time() * 1000),
                "device_id": msg.get("device_id", ""),
            }))
        elif mtype == MSG_SESSION_START:
            await self._on_session_start(ws, msg)
        elif mtype == MSG_CALIBRATION:
            sid = msg.get("session_id")
            sess = self.sessions.get(sid)
            if sess:
                sess.calibration = msg
                sess.touch()
        elif mtype == MSG_FRAME:
            sid = msg.get("session_id")
            sess = self.sessions.get(sid)
            if sess:
                sess.stats["frames"] += 1
                sess.touch()
        elif mtype == MSG_CHUNK_END:
            await self._on_chunk_end(ws, msg)
        elif mtype == MSG_HEARTBEAT:
            sid = msg.get("session_id")
            sess = self.sessions.get(sid)
            if sess:
                sess.touch()
            await ws.send(json.dumps({"type": MSG_HEARTBEAT, "seq": msg.get("seq", 0)}))
        elif mtype == MSG_SESSION_STOP:
            await self._on_session_stop(ws, msg)
        elif mtype == "disk_status":
            usage = shutil.disk_usage(INCOMING)
            await ws.send(json.dumps({
                "type": "disk_status", "path": str(INCOMING),
                "total": usage.total, "used": usage.used, "free": usage.free,
            }))
        else:
            await self._send_error(ws, "unknown_message", mtype or "?")

    async def _on_session_start(self, ws, msg):
        sid = msg.get("session_id")
        resume = bool(msg.get("resume"))
        config = msg.get("capture_config", {})
        sess = self.sessions.get(sid)
        if sess is None:
            sess = Session(sid, config, resume=resume)
            self.sessions[sid] = sess
            sess.incoming_dir.mkdir(parents=True, exist_ok=True)
            (sess.incoming_dir / "chunks").mkdir(parents=True, exist_ok=True)
            sess.session_dir.mkdir(parents=True, exist_ok=True)
            (sess.session_dir / "index").mkdir(parents=True, exist_ok=True)
            sess.state = STATE_RECEIVING
        sess.ctrl_ws = ws
        sess.touch()
        received = sorted(sess.received.keys())
        await ws.send(json.dumps({
            "type": MSG_SESSION_START_ACK, "session_id": sid,
            "resume": resume, "state": sess.state,
            "received_chunks": received,
        }))

    async def _on_chunk_end(self, ws, msg):
        sid = msg.get("session_id")
        sess = self.sessions.get(sid)
        if sess is None:
            await self._send_error(ws, "no_session", sid or "?")
            return
        idx = msg.get("chunk_index")
        try:
            crc = int(msg.get("crc32c"), 16)
        except (TypeError, ValueError):
            crc = None
        record = sess.expected.get(idx)
        if record is None:
            record = {
                "chunk_id": msg.get("chunk_id"),
                "first_frame": msg.get("first_frame"),
                "last_frame": msg.get("last_frame"),
                "frame_count": msg.get("frame_count"),
                "crc_expected": crc,
            }
            sess.expected[idx] = record
        else:
            record["crc_expected"] = crc
        sess.touch()

    # --------------------------------------------------------------- data
    async def handle_data(self, ws, path):
        query = path.split("?", 1)[1] if "?" in path else ""
        sid = None
        for pair in query.split("&"):
            if pair.startswith("session_id="):
                sid = pair.split("=", 1)[1]
        if sid is None:
            await ws.close(code=4401, reason="missing session_id")
            return
        sess = self.sessions.get(sid)
        if sess is None:
            await ws.close(code=4404, reason="unknown session")
            return
        sess.data_ws = ws
        sess.touch()
        try:
            async for raw in ws:
                if isinstance(raw, str):
                    continue
                idx, payload = parse_data_frame(raw)
                await self._commit_chunk(sess, idx, payload)
        except websockets.exceptions.ConnectionClosed:
            pass

    async def _commit_chunk(self, sess, idx, payload):
        # wait for chunk_end metadata (crc) if it has not arrived yet
        for _ in range(200):
            if sess.expected.get(idx) is not None:
                break
            await asyncio.sleep(0.01)
        rec = sess.expected.get(idx)

        # idempotent: already committed chunk -> re-ack, no rewrite
        if idx in sess.received:
            await self._ack(sess, idx, "dup")
            return

        crc = crc32c(payload)
        crc_ok = rec is None or rec["crc_expected"] is None or crc == rec["crc_expected"]

        chunk_path = sess.incoming_dir / "chunks" / ("chunk_%06d" % idx)
        part_path = chunk_path.with_suffix(".part")
        bin_path = chunk_path.with_suffix(".bin")
        # atomic write: .part -> fsync -> rename .bin
        with open(part_path, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part_path, bin_path)

        record = ChunkRecord()
        record.chunk_id = rec["chunk_id"] if rec else None
        record.index = idx
        record.first_frame = rec["first_frame"] if rec else None
        record.last_frame = rec["last_frame"] if rec else None
        record.frame_count = rec["frame_count"] if rec else None
        record.crc_expected = rec["crc_expected"] if rec else crc
        record.path = str(bin_path)
        record.size = len(payload)
        sess.received[idx] = record
        sess.stats["chunks"] += 1
        sess.stats["bytes"] += len(payload)

        self._index_chunk(sess, record, crc_ok)
        await self._ack(sess, idx, "ok" if crc_ok else "crc_mismatch")

    def _index_chunk(self, sess, record, crc_ok):
        conn = sqlite3.connect(sess.session_dir / "index" / "chunks.sqlite")
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS chunks ("
                " chunk_index INTEGER PRIMARY KEY, chunk_id TEXT,"
                " first_frame INTEGER, last_frame INTEGER, frame_count INTEGER,"
                " crc32c INTEGER, crc_ok INTEGER, size_bytes INTEGER, path TEXT)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO chunks VALUES (?,?,?,?,?,?,?,?,?)",
                (record.index, record.chunk_id, record.first_frame,
                 record.last_frame, record.frame_count,
                 record.crc_expected, 1 if crc_ok else 0,
                 record.size, record.path),
            )
            conn.commit()
        finally:
            conn.close()

    async def _ack(self, sess, idx, status):
        if sess.ctrl_ws is not None:
            await sess.ctrl_ws.send(json.dumps({
                "type": MSG_CHUNK_ACK, "chunk_index": idx,
                "accepted": status != "crc_mismatch", "status": status,
                "crc_ok": status == "ok",
            }))

    async def _on_session_stop(self, ws, msg):
        sid = msg.get("session_id")
        sess = self.sessions.get(sid)
        if sess is None:
            await self._send_error(ws, "no_session", sid or "?")
            return
        sess.state = STATE_UPLOAD_COMPLETE
        sess.touch()
        manifest = {
            "session_id": sid,
            "state": sess.state,
            "capture_config": sess.config,
            "calibration": sess.calibration,
            "stats": sess.stats,
            "chunks": [
                {"chunk_index": r.index, "chunk_id": r.chunk_id,
                 "first_frame": r.first_frame, "last_frame": r.last_frame,
                 "frame_count": r.frame_count, "size_bytes": r.size}
                for r in sorted(sess.received.values(), key=lambda x: x.index)
            ],
            "stopped_at_ms": int(time.time() * 1000),
        }
        with open(sess.session_dir / "manifest.json", "w") as fh:
            json.dump(manifest, fh, indent=2)
        await ws.send(json.dumps({
            "type": MSG_SESSION_STOP_ACK, "session_id": sid,
            "state": sess.state, "chunks": len(sess.received),
        }))

    async def _send_error(self, ws, code, message):
        await ws.send(json.dumps({
            "type": MSG_ERROR, "code": code, "message": str(message),
        }))

    # ---------------------------------------------------- timeout monitor
    async def _timeout_monitor(self):
        while True:
            await asyncio.sleep(SCAN_INTERVAL_S)
            now = time.monotonic()
            for sid, sess in list(self.sessions.items()):
                if (sess.state in (STATE_RECEIVING, STATE_CREATED)
                        and now - sess.last_activity > HEARTBEAT_TIMEOUT_S):
                    sess.state = STATE_INTERRUPTED
                    print("session %s INTERRUPTED (heartbeat timeout)" % sid)
                    for ws in (sess.ctrl_ws, sess.data_ws):
                        if ws is not None:
                            try:
                                await ws.close(code=4001, reason="heartbeat timeout")
                            except Exception:
                                pass

    async def route(self, ws):
        path = ws.request.path
        if path.startswith("/ws/data"):
            await self.handle_data(ws, path)
        else:
            await self.handle_control(ws, path)

    async def serve(self):
        print("ingest service listening on %s:%d" % (self.host, self.port))
        monitor = asyncio.create_task(self._timeout_monitor())
        async with websockets.serve(self.route, self.host, self.port,
                                    max_size=None):
            await asyncio.Future()


def main():
    ap = argparse.ArgumentParser(description="Exhibition ingest service")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    server = IngestServer(args.host, args.port)
    try:
        asyncio.run(server.serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
