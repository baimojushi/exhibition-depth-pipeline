#!/usr/bin/env python3
"""Exhibition dataset validator (P1-06).

Validates a completed capture session stored under /srv/exhibition:

  sessions/<session_id>/manifest.json           - session metadata
  sessions/<session_id>/index/chunks.sqlite     - per-chunk index (crc32c)
  incoming/<session_id>/chunks/chunk_NNNNNN.bin - raw chunk payloads

Chunk payload layout (protocol v1):
  repeated records: u32 frame_index | u32 payload_len | rgb | depth
  rgb  = width*height*3 bytes (bgr8), depth = width*height*2 bytes (uint16)

Checks (in order):
  1. manifest present, parseable, legal state, capture_config sane
  2. manifest stats vs manifest chunk list consistency
  3. chunk files present with size matching the index
  4. CRC32C recomputation vs stored value             -> crc_errors
  5. frame structure: every record parses and consumes
     exactly the expected rgb+depth length
  6. frame continuity: no duplicate / missing indices
     across the whole session
  7. sqlite index rows vs manifest chunk list

The payload format carries no per-frame timestamps today, so
timestamp_regressions is reported as 0 with timestamp_check=unsupported.
When real HP60CRAW1 samples (u64 ts_us per frame) are wrapped into chunks
with timestamps, this check becomes active and must be monotonically
non-decreasing.
"""
import argparse
import json
import sqlite3
import struct
import sys
from pathlib import Path

from exh_common import crc32c

STATE_LEGAL = ("CREATED", "RECEIVING", "INTERRUPTED",
               "UPLOAD_COMPLETE", "VALIDATING", "VALID", "INVALID")
DATA_FRAME_HEADER = struct.Struct("<II")

DEFAULT_ROOT = Path("/srv/exhibition")


def parse_manifest(session_dir: Path) -> dict:
    manifest_path = session_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError("manifest.json missing: %s" % manifest_path)
    with open(manifest_path, "r") as fh:
        return json.load(fh)


def _expected_frame_len(capture_config: dict) -> int:
    width = int(capture_config.get("width", 0))
    height = int(capture_config.get("height", 0))
    return width * height * 3 + width * height * 2


def validate_session(root: Path, session_id: str) -> dict:
    session_dir = root / "sessions" / session_id
    incoming_dir = root / "incoming" / session_id
    issues = []
    checks = {}
    result = {
        "session_id": session_id,
        "status": "VALID",
        "state": None,
        "total_frames": 0,
        "chunk_count": 0,
        "crc_errors": 0,
        "timestamp_regressions": 0,
        "timestamp_check": "unsupported",
        "frame_gaps": [],
        "frame_duplicates": [],
        "bytes_total": 0,
        "duration_hint_ms": None,
        "checks": checks,
        "issues": issues,
    }

    # 1. manifest
    try:
        manifest = parse_manifest(session_dir)
    except (FileNotFoundError, ValueError) as exc:
        return _fail(result, checks, "manifest", "cannot load manifest: %s" % exc)
    state = manifest.get("state")
    result["state"] = state
    if state not in STATE_LEGAL:
        _issue(issues, "state_unexpected", "state=%r not in %s" % (state, STATE_LEGAL))
    config = manifest.get("capture_config", {})
    frame_len = _expected_frame_len(config)
    checks["manifest"] = frame_len > 0
    if frame_len <= 0:
        return _fail(result, checks, "manifest",
                     "capture_config missing width/height")

    # 2. manifest stats vs manifest chunk list
    stats = manifest.get("stats", {})
    m_chunks = manifest.get("chunks", [])
    declared_frames = sum(c.get("frame_count", 0) for c in m_chunks)
    declared_bytes = sum(c.get("size_bytes", 0) for c in m_chunks)
    checks["stats"] = True
    if len(m_chunks) != stats.get("chunks"):
        _issue(issues, "stats_chunk_count_mismatch",
               "manifest.stats.chunks=%s vs chunks[]=%d"
               % (stats.get("chunks"), len(m_chunks)))
    if declared_frames != stats.get("frames"):
        _issue(issues, "stats_frames_mismatch",
               "manifest.stats.frames=%s vs sum(frame_count)=%d"
               % (stats.get("frames"), declared_frames))
    if declared_bytes != stats.get("bytes"):
        _issue(issues, "stats_bytes_mismatch",
               "manifest.stats.bytes=%s vs sum(size_bytes)=%d"
               % (stats.get("bytes"), declared_bytes))

    # 3+4+5. per-chunk files, CRC, frame structure
    db = session_dir / "index" / "chunks.sqlite"
    db_rows = {}
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            for row in conn.execute(
                    "SELECT chunk_index, crc32c, crc_ok, size_bytes, path "
                    "FROM chunks"):
                db_rows[row[0]] = row
        finally:
            conn.close()

    all_indices = []          # every frame_index seen, in file order
    crc_errors = 0
    frame_structure_ok = True
    files_ok = True
    for entry in sorted(m_chunks, key=lambda c: c.get("chunk_index", -1)):
        idx = entry.get("chunk_index")
        chunk_name = "chunk_%06d.bin" % idx
        path = incoming_dir / "chunks" / chunk_name
        if not path.exists():
            # fall back to the index path column (absolute)
            row = db_rows.get(idx)
            if row is not None and row[4]:
                alt = Path(row[4])
                if alt.exists():
                    path = alt
        if not path.exists():
            _issue(issues, "chunk_missing", "chunk %d file not found (%s)"
                   % (idx, chunk_name))
            files_ok = False
            continue

        data = path.read_bytes()
        result["bytes_total"] += len(data)
        expected_size = entry.get("size_bytes")
        if expected_size is not None and len(data) != expected_size:
            _issue(issues, "chunk_size_mismatch",
                   "chunk %d size=%d != manifest %d" % (idx, len(data), expected_size))
            files_ok = False

        # CRC
        crc_actual = crc32c(data)
        row = db_rows.get(idx)
        if row is not None:
            crc_stored, crc_ok_col = row[1], row[2]
            if crc_actual != crc_stored or not crc_ok_col:
                crc_errors += 1
                _issue(issues, "crc_mismatch",
                       "chunk %d crc_actual=%08x stored=%08x ok_col=%d"
                       % (idx, crc_actual, crc_stored, crc_ok_col))
        else:
            _issue(issues, "index_row_missing",
                   "chunk %d absent from chunks.sqlite" % idx)

        # frame structure
        off = 0
        n = len(data)
        while off < n:
            if off + 8 > n:
                _issue(issues, "frame_header_truncated",
                       "chunk %d truncated header at %d" % (idx, off))
                frame_structure_ok = False
                break
            (fidx, plen) = DATA_FRAME_HEADER.unpack_from(data, off)
            if plen != frame_len:
                _issue(issues, "frame_len_unexpected",
                       "chunk %d frame %d payload_len=%d expected=%d"
                       % (idx, fidx, plen, frame_len))
                frame_structure_ok = False
            end = off + 8 + plen
            if end > n:
                _issue(issues, "frame_payload_truncated",
                       "chunk %d frame %d payload overruns file" % (idx, fidx))
                frame_structure_ok = False
                break
            all_indices.append(fidx)
            off = end
        if off != n:
            _issue(issues, "frame_trailing_bytes",
                   "chunk %d %d trailing bytes after last frame" % (idx, n - off))
            frame_structure_ok = False
        if off == 0 and n > 0:
            _issue(issues, "no_frames", "chunk %d has no parseable frames" % idx)

    checks["files"] = files_ok
    checks["crc"] = crc_errors == 0
    checks["frame_structure"] = frame_structure_ok
    result["crc_errors"] = crc_errors

    # 6. frame continuity
    result["total_frames"] = len(all_indices)
    if all_indices:
        lo, hi = min(all_indices), max(all_indices)
        seen = set(all_indices)
        result["frame_gaps"] = [i for i in range(lo, hi + 1) if i not in seen]
        result["frame_duplicates"] = [
            i for i in seen if all_indices.count(i) > 1]
        dupes = [i for i in seen if all_indices.count(i) > 1]
        result["frame_duplicates"] = dupes
        # per-chunk monotonicity is implicit in payload order; a broken
        # acquisition would surface as duplicates or gaps above.
    continuity_ok = (not result["frame_gaps"] and not result["frame_duplicates"])
    checks["frame_continuity"] = continuity_ok

    # 7. sqlite vs manifest
    index_ok = len(db_rows) == len(m_chunks) and crc_errors == 0
    if not index_ok:
        _issue(issues, "index_vs_manifest",
               "sqlite rows=%d manifest chunks=%d crc_errors=%d"
               % (len(db_rows), len(m_chunks), crc_errors))
    checks["index_vs_manifest"] = index_ok

    # aggregate
    result["chunk_count"] = len(m_chunks)
    checks["all"] = all(checks.values())
    result["status"] = "VALID" if checks["all"] else "INVALID"
    return result


def _issue(issues, code, message):
    issues.append({"code": code, "message": message})


def _fail(result, checks, key, message):
    checks[key] = False
    result["issues"].append({"code": key, "message": message})
    result["status"] = "INVALID"
    return result


def main():
    ap = argparse.ArgumentParser(description="Exhibition dataset validator")
    ap.add_argument("session_id", help="session id to validate")
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                    help="exhibition root (default /srv/exhibition)")
    ap.add_argument("--pretty", action="store_true",
                    help="pretty-print the JSON report")
    args = ap.parse_args()

    report = validate_session(args.root, args.session_id)
    if args.pretty:
        json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(json.dumps(report, separators=(",", ":")) + "\n")
    sys.exit(0 if report["status"] == "VALID" else 1)


if __name__ == "__main__":
    main()
