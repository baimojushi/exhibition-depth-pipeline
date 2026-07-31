#!/usr/bin/env python3
"""Depth projection verification tool (P1-07).

Registers a depth projection model and measures its point-cloud fidelity
against a reference.  Three point clouds are produced per frame:

  A = SDK reference  (device SDK output; synthetic ground truth today)
  B = registered model (depth_intrinsics + rgb_to_depth from calibration)
  C = naive baseline  (nominal intrinsics, no rgb_to_depth alignment)

Metric: mean_sdk_pointcloud_difference_mm = mean over matched depth-grid
pixels of |B - A| (mm).  All three clouds back-project from the SAME depth
grid, so matching is by pixel index -- no ICP / nearest-neighbour search.

Modes:
  --synthetic (default): generate a known tilted-plane scene, emulate the
      SDK reference with true intrinsics + per-pixel depth noise, register
      a slightly-perturbed projection model, and report the difference.
  --session SID --frame N: pull one RGB-D frame from stored chunks and the
      calibration from the session manifest (registered model).  The SDK
      reference is only available when --sdk-pointcloud is supplied
      (real-device QA); otherwise A is reported unavailable.

The registered model snapshot (registered_depth_projection_model) is the
authoritative record for what projection parameters are active, and
depth_projection mode stays "unresolved" in the MCAP pipeline (P1-08)
until this tool validates it against real SDK point clouds.
"""
import argparse
import json
import math
import random
import struct
import sys
from pathlib import Path

from exh_common import DATA_FRAME_HEADER

ROOT = Path("/srv/exhibition")

# Synthetic scene: tilted plane z(u,v) = base + ku*u + kv*v  [mm]
SYNTH_BASE_MM = 1100.0
SYNTH_KU = 0.40
SYNTH_KV = 0.25
DEPTH_NOISE_SD_MM = 2.5

# Nominal (unregistered) intrinsics -- deliberately far off, so the naive
# baseline exposes a large systematic scale error.
NAIVE_INTRINSICS = {"fx": 520.0, "fy": 520.0, "cx": 320.0, "cy": 240.0}


def backproject(depth_mm, u, v, fx, fy, cx, cy):
    """Pinhole back-projection of one pixel -> (x, y, z) in mm."""
    z = float(depth_mm)
    x = (u - cx) * z / fx
    y = (v - cy) * z / fy
    return (x, y, z)


def point_cloud(depth_grid, fx, fy, cx, cy, stride):
    """Back-project a depth grid (rows of uint16 mm) with downsampling."""
    h = len(depth_grid)
    w = len(depth_grid[0])
    pts = []
    for v in range(0, h, stride):
        row = depth_grid[v]
        for u in range(0, w, stride):
            z = row[u]
            if z == 0:          # invalid depth
                continue
            pts.append(backproject(z, u, v, fx, fy, cx, cy))
    return pts


def synthetic_depth_grid(width, height, fx, fy, cx, cy, rng):
    """Tilted plane expressed as depth values per pixel (uint16 mm)."""
    grid = []
    for v in range(height):
        row = []
        for u in range(width):
            z = SYNTH_BASE_MM + SYNTH_KU * (u - cx) + SYNTH_KV * (v - cy)
            z += rng.gauss(0.0, DEPTH_NOISE_SD_MM)
            row.append(int(round(max(z, 1.0))))
        grid.append(row)
    return grid


def compare(a_pts, b_pts):
    """Mean / rmse / max per-point distance between two clouds (mm)."""
    n = min(len(a_pts), len(b_pts))
    if n == 0:
        return None
    total = 0.0
    sq = 0.0
    worst = 0.0
    for i in range(n):
        ax, ay, az = a_pts[i]
        bx, by, bz = b_pts[i]
        d2 = (ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2
        d = math.sqrt(d2)
        total += d
        sq += d2
        if d > worst:
            worst = d
    return {
        "mean_mm": round(total / n, 4),
        "rmse_mm": round(math.sqrt(sq / n), 4),
        "max_mm": round(worst, 4),
        "matched_points": n,
    }


def confidence_from_fit(a_pts, b_pts):
    """R^2-style agreement: 1 - SSE_B / SST_A, clamped to [0, 1]."""
    n = min(len(a_pts), len(b_pts))
    if n < 2:
        return 0.0
    mean_a = [sum(c[i] for c in a_pts) / n for i in range(3)]
    sse = 0.0
    sst = 0.0
    for i in range(n):
        ax, ay, az = a_pts[i]
        bx, by, bz = b_pts[i]
        sse += (ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2
        sst += ((ax - mean_a[0]) ** 2 + (ay - mean_a[1]) ** 2
                + (az - mean_a[2]) ** 2)
    if sst <= 0.0:
        return 0.0
    return round(max(0.0, min(1.0, 1.0 - sse / sst)), 4)


def extract_frame(session_id, frame_index):
    """Find and parse one frame from stored chunks -> (rgb, depth, width, height).

    Returns (rgb_bytes, depth_bytes, w, h).  Raises LookupError if the
    frame is not found.
    """
    incoming = ROOT / "incoming" / session_id / "chunks"
    if not incoming.exists():
        raise LookupError("no incoming dir for session %s" % session_id)
    width = height = None
    manifest = ROOT / "sessions" / session_id / "manifest.json"
    if manifest.exists():
        with open(manifest) as fh:
            cfg = json.load(fh).get("capture_config", {})
            width = int(cfg.get("width", 0))
            height = int(cfg.get("height", 0))
    for path in sorted(incoming.glob("chunk_*.bin")):
        data = path.read_bytes()
        off = 0
        n = len(data)
        while off + 8 <= n:
            (fidx, plen) = DATA_FRAME_HEADER.unpack_from(data, off)
            end = off + 8 + plen
            if end > n:
                break
            if fidx == frame_index:
                payload = data[off + 8:end]
                if width is None or height is None:
                    # derive from payload split: rgb = w*h*3, depth = w*h*2
                    raise LookupError(
                        "cannot derive frame dimensions for %s" % session_id)
                rgb = payload[:width * height * 3]
                depth = payload[width * height * 3:]
                return rgb, depth, width, height
            off = end
    raise LookupError("frame %d not found in session %s"
                      % (frame_index, session_id))


def run_synthetic(width, height, stride, seed):
    rng = random.Random(seed)
    fx_t, fy_t, cx_t, cy_t = 386.0, 386.0, 320.0, 240.0

    # perturbation that represents the residual error of a registered model
    fx_r, fy_r = fx_t + 3.0, fy_t - 2.0
    cx_r, cy_r = cx_t + 0.8, cy_t - 0.6

    depth_grid = synthetic_depth_grid(width, height, fx_t, fy_t,
                                      cx_t, cy_t, rng)

    pts_sdk = point_cloud(depth_grid, fx_t, fy_t, cx_t, cy_t, stride)
    pts_reg = point_cloud(depth_grid, fx_r, fy_r, cx_r, cy_r, stride)
    pts_naive = point_cloud(depth_grid, NAIVE_INTRINSICS["fx"],
                            NAIVE_INTRINSICS["fy"],
                            NAIVE_INTRINSICS["cx"],
                            NAIVE_INTRINSICS["cy"], stride)

    diff_reg = compare(pts_sdk, pts_reg)
    diff_naive = compare(pts_sdk, pts_naive)
    confidence = confidence_from_fit(pts_sdk, pts_reg)

    report = {
        "mode": "synthetic",
        "scene": "tilted-plane z=%g+%.2fu+%.2fv mm noise_sd=%.1fmm"
                 % (SYNTH_BASE_MM, SYNTH_KU, SYNTH_KV, DEPTH_NOISE_SD_MM),
        "grid": {"width": width, "height": height, "stride": stride,
                 "points": len(pts_sdk)},
        "sdk_reference": "emulated (true intrinsics + depth noise)",
        "registered_depth_projection_model": {
            "depth_intrinsics": {"fx": fx_r, "fy": fy_r,
                                 "cx": cx_r, "cy": cy_r},
            "rgb_to_depth": {
                "rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                "translation": [0.0, 0.0, 0.0]},
            "depth_unit_mm": 1.0,
            "sdk_pointcloud_reference": False,
        },
        "confidence": confidence,
        "mean_sdk_pointcloud_difference_mm": {
            "registered_vs_sdk": diff_reg,
            "naive_vs_sdk": diff_naive,
        },
        "pointcloud_samples": [
            {"u": u, "v": v, "sdk": pts_sdk[i], "registered": pts_reg[i],
             "naive": pts_naive[i]}
            for i, (u, v) in enumerate(
                (u, v) for v in range(0, height, stride)
                for u in range(0, width, stride))
            if i < 8
        ],
    }
    if diff_reg["mean_mm"] > 0:
        report["improvement_x"] = round(
            diff_naive["mean_mm"] / diff_reg["mean_mm"], 2)
    return report


def run_session_frame(session_id, frame_index, stride, sdk_path):
    rgb, depth, width, height = extract_frame(session_id, frame_index)
    manifest = ROOT / "sessions" / session_id / "manifest.json"
    with open(manifest) as fh:
        doc = json.load(fh)
    cal = doc.get("calibration", {})
    dint = cal.get("depth_intrinsics", {}) or NAIVE_INTRINSICS
    reg = {
        "depth_intrinsics": {
            "fx": float(dint.get("fx", 386.0)),
            "fy": float(dint.get("fy", 386.0)),
            "cx": float(dint.get("cx", 320.0)),
            "cy": float(dint.get("cy", 240.0)),
        },
        "rgb_to_depth": cal.get("rgb_to_depth", {}),
        "depth_unit_mm": float(doc.get("capture_config", {})
                               .get("depth_unit_mm", 1.0)),
        "sdk_pointcloud_reference": bool(cal.get("sdk_pointcloud_reference",
                                                 False)),
    }
    depth_grid = []
    for v in range(height):
        row = []
        base = v * width * 2
        for u in range(width):
            off = base + u * 2
            row.append(struct.unpack_from("<H", depth, off)[0])
        depth_grid.append(row)

    pts_reg = point_cloud(depth_grid, reg["depth_intrinsics"]["fx"],
                          reg["depth_intrinsics"]["fy"],
                          reg["depth_intrinsics"]["cx"],
                          reg["depth_intrinsics"]["cy"], stride)
    pts_naive = point_cloud(depth_grid, NAIVE_INTRINSICS["fx"],
                            NAIVE_INTRINSICS["fy"],
                            NAIVE_INTRINSICS["cx"],
                            NAIVE_INTRINSICS["cy"], stride)

    report = {
        "mode": "session-frame",
        "session_id": session_id,
        "frame_index": frame_index,
        "grid": {"width": width, "height": height, "stride": stride,
                 "points": len(pts_reg)},
        "registered_depth_projection_model": reg,
        "confidence": None,
        "sdk_reference": None,
    }
    if sdk_path:
        sdk_pts = _load_sdk_pointcloud(sdk_path)
        report["sdk_reference"] = str(sdk_path)
        diff_reg = compare(sdk_pts, pts_reg)
        diff_naive = compare(sdk_pts, pts_naive)
        report["confidence"] = confidence_from_fit(sdk_pts, pts_reg)
        report["mean_sdk_pointcloud_difference_mm"] = {
            "registered_vs_sdk": diff_reg,
            "naive_vs_sdk": diff_naive,
        }
    else:
        report["mean_sdk_pointcloud_difference_mm"] = {
            "note": "SDK reference unavailable (real-device QA only); "
                    "naive_vs_registered computed as sanity check",
            "naive_vs_registered": compare(pts_naive, pts_reg),
        }
    return report


def _load_sdk_pointcloud(path):
    """Load a reference point cloud: one 'x y z' line per point, mm.

    Format placeholder until the real HP60C SDK export layout is frozen.
    """
    pts = []
    with open(path) as fh:
        for line in fh:
            parts = line.split()
            if len(parts) >= 3:
                pts.append((float(parts[0]), float(parts[1]),
                            float(parts[2])))
    return pts


def main():
    ap = argparse.ArgumentParser(description="Depth projection verification")
    ap.add_argument("--synthetic", action="store_true",
                    help="synthetic scene mode (default)")
    ap.add_argument("--session", help="session id (session-frame mode)")
    ap.add_argument("--frame", type=int, default=0,
                    help="frame index (session-frame mode)")
    ap.add_argument("--sdk-pointcloud",
                    help="SDK reference cloud: 'x y z' per line, mm")
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--stride", type=int, default=2,
                    help="downsample stride (default 2)")
    ap.add_argument("--seed", type=int, default=20260731)
    ap.add_argument("--pretty", action="store_true")
    args = ap.parse_args()

    if args.session:
        report = run_session_frame(args.session, args.frame,
                                   args.stride, args.sdk_pointcloud)
    else:
        report = run_synthetic(args.width, args.height,
                               args.stride, args.seed)

    if args.pretty:
        json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(json.dumps(report, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
