#!/usr/bin/env python3
"""exhibition CLI (P2-12): six operations with audit records.

  ingest-status    list sessions and their states (filesystem + optional live)
  validate SID     run the dataset validator, persist validation.json
  unpack SID       extract frames from chunk payloads into rgb/depth files
  convert SID      run the MCAP converter (+ self-verify)
  replay SID       ros2 bag play the derived MCAP (bounded, timeout)
  projection-test  run the depth projection verification tool

Every run appends a record to logs/tasks.jsonl and writes a full log to
logs/tasks/<task_id>.log carrying: version (CLI + repo git + tool sha256),
argv, exit code, duration, artifact hashes and the tool JSON report.
"""
import argparse
import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from exh_common import DATA_FRAME_HEADER

CLI_VERSION = "2.0.0"
ROOT = Path("/srv/exhibition")
SRC = ROOT / "src"
VENV_PY = ROOT / ".venv" / "bin" / "python"
LOGS = ROOT / "logs"
TASKS_DIR = LOGS / "tasks"
JOURNAL = LOGS / "tasks.jsonl"
ROS_ENV = ("source /opt/ros/jazzy/setup.bash; "
           "export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp "
           "export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST; ")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def git_head():
    try:
        p = subprocess.run(["git", "-C", str(ROOT), "rev-parse",
                            "--short", "HEAD"], capture_output=True,
                           text=True, timeout=5)
        return p.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def sha256_file(path, limit=None):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        if limit is not None:
            h.update(fh.read(limit))
        else:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    return h.hexdigest()


def tool_sha256(name):
    path = SRC / name
    return sha256_file(path) if path.exists() else None


def artifact(path, no_hash=False):
    p = Path(path)
    return {"path": str(p), "size": p.stat().st_size,
            "sha256": None if no_hash else sha256_file(p)}


def write_log(tid, text):
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    (TASKS_DIR / (tid + ".log")).write_text(text, encoding="utf-8")
    return str(TASKS_DIR / (tid + ".log"))


def finish_task(record, exit_code, report, artifacts):
    record["finished_at"] = now_iso()
    record["duration_s"] = round(time.time() - record["_t0"], 3)
    record.pop("_t0", None)
    record["exit_code"] = exit_code
    record["artifacts"] = artifacts
    record["report"] = report
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(JOURNAL, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False,
                            separators=(",", ":")) + "\n")


def run_tool(record, argv):
    """Run a tool subprocess, capture output, write the task log, parse JSON."""
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    try:
        report = json.loads(stdout)
    except Exception:
        report = {"parse_error": True, "stdout_tail": stdout[-2000:],
                  "stderr_tail": stderr[-2000:]}
    record["version"]["tool_sha256"] = tool_sha256(record["_tool_file"])
    record["log_path"] = write_log(record["id"],
                                   "ARGS: %s\n\n%s\n%s" % (argv, stdout,
                                                           stderr))
    return proc.returncode, report


def print_result(exit_code, report):
    print("TASK exit_code=%d" % exit_code)
    print(json.dumps(report, indent=2, ensure_ascii=False))


# ---- ingest-status --------------------------------------------------------

def cmd_ingest_status(args):
    tid = uuid.uuid4().hex[:12]
    record = {"id": tid, "command": "ingest-status", "argv": sys.argv[1:],
              "version": {"cli": CLI_VERSION, "repo_git": git_head()},
              "started_at": now_iso(), "_t0": time.time()}
    sessions = []
    sess_dir = ROOT / "sessions"
    inc_dir = ROOT / "incoming"
    if sess_dir.exists():
        for d in sorted(sess_dir.iterdir()):
            if not d.is_dir():
                continue
            sid = d.name
            info = {"session_id": sid}
            manifest = d / "manifest.json"
            if manifest.exists():
                m = json.loads(manifest.read_text())
                info["state"] = m.get("state", "?")
                info["capture_config"] = m.get("capture_config", {})
            else:
                info["state"] = "CREATED"
            chunks = inc_dir / sid / "chunks"
            bin_files = sorted(chunks.glob("chunk_*.bin")) \
                if chunks.exists() else []
            part_files = sorted(chunks.glob("chunk_*.part")) \
                if chunks.exists() else []
            info["chunks_bin"] = len(bin_files)
            info["chunks_part"] = len(part_files)
            info["chunk_bytes"] = sum(f.stat().st_size for f in bin_files)
            derived = d / "derived"
            mcaps = sorted(derived.glob("*.mcap")) if derived.exists() else []
            info["mcap"] = str(mcaps[0]) if mcaps else None
            info["mcap_size"] = mcaps[0].stat().st_size if mcaps else None
            info["validation"] = (d / "validation.json").exists()
            sessions.append(info)
    if inc_dir.exists():
        known = {s["session_id"] for s in sessions}
        for d in sorted(inc_dir.iterdir()):
            if not d.is_dir() or d.name in known:
                continue
            chunks = d / "chunks"
            part = len(list(chunks.glob("chunk_*.part"))) \
                if chunks.exists() else 0
            sessions.append({"session_id": d.name,
                             "state": "RECEIVING" if part else "INTERRUPTED",
                             "capture_config": {}, "chunks_bin": 0,
                             "chunks_part": part, "chunk_bytes": 0,
                             "mcap": None, "mcap_size": None,
                             "validation": False})
    report = {"sessions": sessions, "count": len(sessions)}
    if args.live:
        report["live"] = asyncio.run(_live_disk_status(args.ws))
    finish_task(record, 0, report, [])
    print_result(0, report)


async def _live_disk_status(ws_url):
    try:
        import websockets
        async with websockets.connect(ws_url, open_timeout=3,
                                      close_timeout=3) as ws:
            await ws.send(json.dumps(
                {"type": "disk_status", "protocol_version": 1, "seq": 0,
                 "timestamp_ms": int(time.time() * 1000)}))
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            return {"ok": True, "reply": reply}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


# ---- validate -------------------------------------------------------------

def cmd_validate(args):
    tid = uuid.uuid4().hex[:12]
    record = {"id": tid, "command": "validate", "argv": sys.argv[1:],
              "version": {"cli": CLI_VERSION, "repo_git": git_head()},
              "_tool_file": "validate_dataset.py",
              "started_at": now_iso(), "_t0": time.time()}
    argv = [str(VENV_PY), str(SRC / "validate_dataset.py"), args.session_id,
            "--pretty"]
    exit_code, report = run_tool(record, argv)
    artifacts = []
    if report and not report.get("parse_error"):
        out = ROOT / "sessions" / args.session_id / "validation.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, ensure_ascii=False))
        artifacts = [artifact(out)]
    finish_task(record, exit_code, report, artifacts)
    print_result(exit_code, report)
    sys.exit(exit_code)


# ---- unpack ---------------------------------------------------------------

def cmd_unpack(args):
    tid = uuid.uuid4().hex[:12]
    record = {"id": tid, "command": "unpack", "argv": sys.argv[1:],
              "version": {"cli": CLI_VERSION, "repo_git": git_head()},
              "started_at": now_iso(), "_t0": time.time()}
    sid = args.session_id
    chunks = ROOT / "incoming" / sid / "chunks"
    manifest = ROOT / "sessions" / sid / "manifest.json"
    width, height = 640, 480
    if manifest.exists():
        cfg = json.loads(manifest.read_text()).get("capture_config", {})
        width = int(cfg.get("width", width))
        height = int(cfg.get("height", height))
    if not chunks.exists() or not list(chunks.glob("chunk_*.bin")):
        report = {"error": "no committed chunks for %s" % sid}
        finish_task(record, 1, report, [])
        print_result(1, report)
        sys.exit(1)
    out_dir = Path(args.out) if args.out else \
        ROOT / "sessions" / sid / "unpack"
    out_dir.mkdir(parents=True, exist_ok=True)
    payload_len = width * height * 3 + width * height * 2
    files_written, frames_written = [], 0
    for chunk in sorted(chunks.glob("chunk_*.bin")):
        data = chunk.read_bytes()
        off = 0
        n = len(data)
        while off + 8 <= n:
            fidx, plen = DATA_FRAME_HEADER.unpack_from(data, off)
            end = off + 8 + plen
            if end > n or plen != payload_len:
                break
            if args.frame is None or fidx == args.frame:
                payload = data[off + 8:end]
                rgb = payload[:width * height * 3]
                depth = payload[width * height * 3:]
                base = "frame_%06d" % fidx
                for suffix, blob in ((".rgb", rgb), (".depth", depth)):
                    p = out_dir / (base + suffix)
                    p.write_bytes(blob)
                    files_written.append(p)
                frames_written += 1
            off = end
    if args.frame is not None and frames_written == 0:
        report = {"error": "frame %d not found in %s" % (args.frame, sid)}
        finish_task(record, 1, report, [])
        print_result(1, report)
        sys.exit(1)
    cap = 500
    files_meta = [artifact(p, no_hash=args.no_hash)
                  for p in files_written[:cap]]
    report = {"session_id": sid, "width": width, "height": height,
              "frame_wanted": args.frame or "all",
              "frames_written": frames_written,
              "files_written": len(files_written),
              "out_dir": str(out_dir),
              "total_bytes": sum(p.stat().st_size
                                 for p in files_written),
              "files": files_meta,
              "files_truncated": len(files_written) > cap}
    finish_task(record, 0, report, files_meta)
    print_result(0, report)
    sys.exit(0)


# ---- convert --------------------------------------------------------------

def cmd_convert(args):
    tid = uuid.uuid4().hex[:12]
    record = {"id": tid, "command": "convert", "argv": sys.argv[1:],
              "version": {"cli": CLI_VERSION, "repo_git": git_head()},
              "_tool_file": "convert_to_mcap.py",
              "started_at": now_iso(), "_t0": time.time()}
    argv = [str(VENV_PY), str(SRC / "convert_to_mcap.py"), args.session_id,
            "--pretty"]
    if args.max_frames:
        argv += ["--max-frames", str(args.max_frames)]
    if args.verify:
        argv += ["--verify"]
    exit_code, report = run_tool(record, argv)
    artifacts = []
    out = report.get("output") if report else None
    if out and Path(out).exists():
        artifacts = [artifact(out)]
    finish_task(record, exit_code, report, artifacts)
    print_result(exit_code, report)
    sys.exit(exit_code)


# ---- replay ---------------------------------------------------------------

def cmd_replay(args):
    tid = uuid.uuid4().hex[:12]
    record = {"id": tid, "command": "replay", "argv": sys.argv[1:],
              "version": {"cli": CLI_VERSION, "repo_git": git_head()},
              "started_at": now_iso(), "_t0": time.time()}
    sid = args.session_id
    mcap = ROOT / "sessions" / sid / "derived" / ("%s.mcap" % sid)
    if not mcap.exists():
        report = {"error": "no derived mcap for %s" % sid}
        finish_task(record, 1, report, [])
        print_result(1, report)
        sys.exit(1)
    cmd = ROS_ENV + "timeout %ds ros2 bag play %s --rate %s" \
        % (args.timeout, mcap, args.rate)
    if args.loop:
        cmd += " --loop"
    t0 = time.time()
    proc = subprocess.run(["bash", "-c", cmd], capture_output=True,
                          text=True, timeout=args.timeout + 30)
    dur = round(time.time() - t0, 3)
    exit_code = proc.returncode
    log_path = write_log(tid, "CMD: %s\n\n%s\n%s" % (cmd, proc.stdout,
                                                     proc.stderr))
    report = {"session_id": sid, "mcap": str(mcap),
              "replay_seconds": args.timeout, "rate": args.rate,
              "loop": args.loop, "elapsed_s": dur,
              "expected_timeout": exit_code == 124,
              "ros2_bag_play_exit": exit_code,
              "log_tail": (proc.stderr or "")[-800:]}
    record["log_path"] = log_path
    finish_task(record, exit_code, report, [artifact(mcap)])
    print_result(0 if exit_code == 124 else exit_code, report)
    sys.exit(0 if exit_code == 124 else exit_code)


# ---- projection-test ------------------------------------------------------

def cmd_projection(args):
    tid = uuid.uuid4().hex[:12]
    record = {"id": tid, "command": "projection-test", "argv": sys.argv[1:],
              "version": {"cli": CLI_VERSION, "repo_git": git_head()},
              "_tool_file": "projection_verify.py",
              "started_at": now_iso(), "_t0": time.time()}
    argv = [str(VENV_PY), str(SRC / "projection_verify.py"), "--pretty"]
    if args.session:
        argv += ["--session", args.session, "--frame", str(args.frame)]
        if args.sdk_pointcloud:
            argv += ["--sdk-pointcloud", args.sdk_pointcloud]
    else:
        argv += ["--synthetic", "--width", str(args.width),
                 "--height", str(args.height), "--stride",
                 str(args.stride), "--seed", str(args.seed)]
    exit_code, report = run_tool(record, argv)
    artifacts = []
    if args.sdk_pointcloud:
        artifacts = [artifact(args.sdk_pointcloud)]
    finish_task(record, exit_code, report, artifacts)
    print_result(exit_code, report)
    sys.exit(exit_code)


# ---- main -----------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        prog="exhibition",
        description="Exhibition dataset CLI (P2-12), audit-journaled")
    ap.add_argument("--root", type=Path, default=None,
                    help="exhibition root (default /srv/exhibition)")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ingest-status", help="list sessions and states")
    p.add_argument("--live", action="store_true",
                   help="also query running ingest service disk_status")
    p.add_argument("--ws", default="ws://127.0.0.1:8765/ws/control",
                   help="ingest service control endpoint")
    p.set_defaults(func=cmd_ingest_status)

    p = sub.add_parser("validate", help="validate a session")
    p.add_argument("session_id")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("unpack", help="extract frames from chunks")
    p.add_argument("session_id")
    p.add_argument("--frame", type=int, default=None,
                   help="extract only this frame index")
    p.add_argument("--out", default=None,
                   help="output dir (default sessions/<sid>/unpack)")
    p.add_argument("--no-hash", action="store_true",
                   help="skip per-file sha256 (bulk unpack)")
    p.set_defaults(func=cmd_unpack)

    p = sub.add_parser("convert", help="convert session to MCAP")
    p.add_argument("session_id")
    p.add_argument("--max-frames", type=int, default=None)
    p.add_argument("--verify", action="store_true",
                   help="self-verify the produced MCAP")
    p.set_defaults(func=cmd_convert)

    p = sub.add_parser("replay", help="ros2 bag play the derived MCAP")
    p.add_argument("session_id")
    p.add_argument("--timeout", type=int, default=25,
                   help="play seconds (default 25)")
    p.add_argument("--rate", type=float, default=1.0)
    p.add_argument("--loop", action="store_true")
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("projection-test",
                       help="depth projection verification")
    p.add_argument("--synthetic", action="store_true",
                   help="synthetic depth-grid mode (default when "
                        "--session absent)")
    p.add_argument("--session", help="session-frame mode")
    p.add_argument("--frame", type=int, default=0)
    p.add_argument("--sdk-pointcloud",
                   help="SDK reference cloud path (x y z mm per line)")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    p.add_argument("--stride", type=int, default=2)
    p.add_argument("--seed", type=int, default=20260731)
    p.set_defaults(func=cmd_projection)

    args = ap.parse_args()
    global ROOT, SRC, VENV_PY, LOGS, TASKS_DIR, JOURNAL
    ROOT = args.root.resolve() if args.root else ROOT
    SRC = ROOT / "src"
    VENV_PY = ROOT / ".venv" / "bin" / "python"
    LOGS = ROOT / "logs"
    TASKS_DIR = LOGS / "tasks"
    JOURNAL = LOGS / "tasks.jsonl"
    args.func(args)


if __name__ == "__main__":
    main()
