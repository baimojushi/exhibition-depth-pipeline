#!/usr/bin/env python3
"""Checkerboard scale check on real expC samples (P1-07 freeze evidence).

Recover checkerboard square size from depth at detected corners, using
either the calibrated intrinsics (registered) or the SDK intrinsics.
Ground truth: squaresize = 24.9 mm (8x6 inner corners, 9x7 squares).
Undistortion NOT applied (both models treated equally, shows the raw gap).
"""
import json
import math
import numpy as np
from pathlib import Path

ROOT = Path("/srv/exhibition")
SRC_NPZ = ROOT / "samples" / "expC" / "round1"
SDK = {"fx": 566.16272, "fy": 565.49762, "cx": 339.375275, "cy": 232.385086}
CAL = {"fx": 586.1101407514651, "fy": 589.1822829466317,
       "cx": 330.82666252509676, "cy": 233.55812057879515}
TRUE_MM = 24.9
COLS, ROWS = 8, 6          # inner corner grid (8 wide x 6 tall)


def backproject(z, u, v, K):
    return ((u - K["cx"]) * z / K["fx"],
            (v - K["cy"]) * z / K["fy"], z)


def dist3(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def edges_for(pts3, valid_mask):
    """Horizontal + vertical neighbour pairs on the 8x6 corner grid.

    Only pairs where BOTH endpoints have valid depth contribute.
    """
    edges = []
    pts = pts3.reshape(ROWS, COLS, 3)
    m = valid_mask.reshape(ROWS, COLS)
    for r in range(ROWS):
        for c in range(COLS - 1):
            if m[r, c] and m[r, c + 1]:
                edges.append(dist3(pts[r, c], pts[r, c + 1]))
    for r in range(ROWS - 1):
        for c in range(COLS):
            if m[r, c] and m[r + 1, c]:
                edges.append(dist3(pts[r, c], pts[r + 1, c]))
    return edges


def run(round_dir, label):
    all_cal, all_sdk = [], []
    total_bad = 0
    for npz in sorted(round_dir.glob("f*.npz")):
        z = np.load(npz)
        d = z["depth"].astype(np.float64)
        corners = z["corners"]                      # (48, 2) px, (x, y)
        pts3_cal, pts3_sdk = [], []
        mask = []
        for (u, v) in corners:
            zv = d[int(round(v)), int(round(u))]
            if zv <= 0:
                pts3_cal.append((0.0, 0.0, 0.0))
                pts3_sdk.append((0.0, 0.0, 0.0))
                mask.append(False)
                total_bad += 1
                continue
            pts3_cal.append(backproject(zv, u, v, CAL))
            pts3_sdk.append(backproject(zv, u, v, SDK))
            mask.append(True)
        all_cal += edges_for(np.array(pts3_cal), np.array(mask))
        all_sdk += edges_for(np.array(pts3_sdk), np.array(mask))
    a = np.array(all_cal)
    b = np.array(all_sdk)
    return ({"label": label, "frames": len(list(round_dir.glob("f*.npz"))),
             "bad_corners": total_bad, "edges": len(a),
             "cal_mean_mm": round(a.mean(), 3),
             "cal_median_mm": round(np.median(a), 3),
             "cal_std_mm": round(a.std(), 3),
             "cal_bias_pct": round((a.mean() - TRUE_MM) / TRUE_MM * 100, 2),
             "sdk_mean_mm": round(b.mean(), 3),
             "sdk_median_mm": round(np.median(b), 3),
             "sdk_std_mm": round(b.std(), 3),
             "sdk_bias_pct": round((b.mean() - TRUE_MM) / TRUE_MM * 100, 2),
             "true_mm": TRUE_MM}), None, None


results = []
for rnd in ("round1", "round2", "round3"):
    r, err, fname = run(ROOT / "samples" / "expC" / rnd, rnd)
    if err:
        print("%s: skipped (%s depth<=0 at corners)" % (rnd, fname))
        continue
    results.append(r)
    print(json.dumps(r, indent=1))

if results:
    all_edges_cal = [x["cal_mean_mm"] for x in results]
    all_edges_sdk = [x["sdk_mean_mm"] for x in results]
    print("\nSUMMARY (3 rounds, %d frames total):"
          % sum(x["frames"] for x in results))
    print(" cal model mean square size: %.2f mm (+%.2f%% vs 24.9)"
          % (np.mean(all_edges_cal),
             (np.mean(all_edges_cal) - TRUE_MM) / TRUE_MM * 100))
    print(" sdk model mean square size: %.2f mm (+%.2f%% vs 24.9)"
          % (np.mean(all_edges_sdk),
             (np.mean(all_edges_sdk) - TRUE_MM) / TRUE_MM * 100))
