#!/usr/bin/env python3
"""Build a server-format session from real expC calibration samples (P1-07).

expC npz: rgb(640*480 uint8) + depth(480x640 uint16 mm) + corners(48x2)
          + ts. 18 frames per round, checkerboard 8x6 @ 24.9mm.

Output:
  sessions/expc-real-001/manifest.json   (capture_config + registered calibration)
  incoming/expc-real-001/chunks/chunk_000000000001.bin  (18 frames, server wire fmt)
  samples/expC/sdk_clouds/fNN.xyz       (SDK-intrinsics backprojection, stride 2,
                                         same pixel order as projection_verify.point_cloud)
"""
import json
import numpy as np
import struct
from pathlib import Path

ROOT = Path("/srv/exhibition")
SRC_NPZ = ROOT / "samples" / "expC" / "round1"
SID = "expc-real-001"
SDK = {"fx": 566.16272, "fy": 565.49762, "cx": 339.375275, "cy": 232.385086}
CAL = {"fx": 586.1101407514651, "fy": 589.1822829466317,
       "cx": 330.82666252509676, "cy": 233.55812057879515,
       "k1": -0.024973032947054875, "k2": 0.5291373674805723,
       "p1": -0.0002828959063888672, "p2": 5.764265621229121e-05,
       "k3": -1.3719052095131998}
STRIDE = 2

chunks_dir = ROOT / "incoming" / SID / "chunks"
chunks_dir.mkdir(parents=True, exist_ok=True)
sdk_dir = ROOT / "samples" / "expC" / "sdk_clouds"
sdk_dir.mkdir(parents=True, exist_ok=True)

buf = bytearray()
for i in range(18):
    name = "f%02d.npz" % i
    z = np.load(SRC_NPZ / name)
    rgb = z["rgb"].astype(np.uint8).tobytes()
    depth = z["depth"].astype("<u2").tobytes()
    assert len(rgb) == 640 * 480 * 3 and len(depth) == 640 * 480 * 2, name
    payload = rgb + depth
    buf += struct.pack("<II", i, len(payload)) + payload

    # SDK reference cloud: SDK intrinsics backprojection, stride 2,
    # v-major / u-minor, skipping invalid (z==0) -- matches point_cloud().
    d = z["depth"].astype(np.float64)
    lines = []
    for v in range(0, 480, STRIDE):
        for u in range(0, 640, STRIDE):
            zv = d[v, u]
            if zv <= 0.0:
                continue
            x = (u - SDK["cx"]) * zv / SDK["fx"]
            y = (v - SDK["cy"]) * zv / SDK["fy"]
            lines.append("%.4f %.4f %.4f" % (x, y, zv))
    (sdk_dir / (name.replace(".npz", ".xyz"))).write_text(
        "\n".join(lines) + "\n")

(chunks_dir / "chunk_000000000001.bin").write_bytes(bytes(buf))

manifest = {
    "session_id": SID,
    "state": "UPLOAD_COMPLETE",
    "capture_config": {
        "width": 640, "height": 480, "rgb_fmt": "bgr8",
        "depth_fmt": "uint16", "fps": 15.0, "depth_unit_mm": 1.0,
    },
    "calibration": {
        "depth_intrinsics": {"fx": CAL["fx"], "fy": CAL["fy"],
                             "cx": CAL["cx"], "cy": CAL["cy"]},
        "distortion": {"k1": CAL["k1"], "k2": CAL["k2"],
                       "p1": CAL["p1"], "p2": CAL["p2"], "k3": CAL["k3"]},
        "rgb_to_depth": {"rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                         "translation": [0.0, 0.0, 0.0]},
        "sdk_pointcloud_reference": True,
        "source": "expC checkerboard calibration, 3-round mean "
                  "(squaresize 24.9mm, HP60C SN ASC60CF08000539)",
    },
    "sample_source": "expC/round1 real device frames",
}
(ROOT / "sessions" / SID / "manifest.json").parent.mkdir(parents=True,
                                                        exist_ok=True)
(ROOT / "sessions" / SID / "manifest.json").write_text(
    json.dumps(manifest, indent=2))

print("chunk bytes:", len(buf), "frames: 18")
print("manifest:", ROOT / "sessions" / SID / "manifest.json")
print("sdk clouds: 18 (f00.xyz .. f17.xyz)")
