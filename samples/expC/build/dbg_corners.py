#!/usr/bin/env python3
"""Debug: which frames have invalid depth at checkerboard corners."""
import numpy as np
from pathlib import Path

ROOT = Path("/srv/exhibition")
for rnd in ("round1", "round2", "round3"):
    d = ROOT / "samples" / "expC" / rnd
    for npz in sorted(d.glob("f*.npz")):
        z = np.load(npz)
        dep = z["depth"].astype(np.float64)
        corners = z["corners"]
        bad = 0
        vals = []
        for (u, v) in corners:
            zv = dep[int(round(v)), int(round(u))]
            if zv <= 0:
                bad += 1
            else:
                vals.append(zv)
        if bad:
            print("%s/%s: bad=%d/48 depth_range=%s"
                  % (rnd, npz.stem, bad,
                     (min(vals), max(vals)) if vals else "-"))
        else:
            print("%s/%s: all valid, depth %d..%d"
                  % (rnd, npz.stem, min(vals), max(vals)))
