#!/usr/bin/env python3
"""Probe the ASCC chunk format of capture_e2e (laptop capture tool)."""
import json
import struct
from pathlib import Path

ROOT = Path("/srv/exhibition")
src = ROOT / "samples" / "capture_e2e"
# copy from /mnt/e happened? if not, read via /mnt/e directly
if not src.exists():
    src = Path("/mnt/e/BaiduSyncdisk/工作目录/audit_output/capture_e2e")

p = sorted(src.glob("chunk_*.asc"))[0]
data = p.read_bytes()
print("file:", p.name, "size:", len(data))
print("hex head 64:", data[:64].hex())
print("ascii head:", data[:16])

# scan for plausible JPEG SOI (FFD8) and zstd magic (28 B5 2F FD) positions
soi = []
zstd = []
for i in range(min(len(data), 1 << 20)):
    if data[i:i + 2] == b"\xff\xd8":
        soi.append(i)
    if data[i:i + 4] == b"\x28\xb5\x2f\xfd":
        zstd.append(i)
print("JPEG SOI count:", len(soi), "first:", soi[:5])
print("zstd magic count:", len(zstd), "first:", zstd[:5])
if soi:
    print("first SOI offsets gap:", [b - a for a, b in zip(soi, soi[1:])][:10])

# try frame-count hypothesis: 44 frames per 2s chunk @ 21.93fps
frame_count = json.load(open(src / "manifest.json"))["chunks"][0]["frame_count"]
print("manifest frame_count:", frame_count)
