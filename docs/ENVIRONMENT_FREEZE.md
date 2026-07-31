# 服务器端环境冻结（P0-01 验收基线）

冻结日期：2026-07-31
服务器：DESKTOP-KC6MGC1（Tailscale 节点 t7920，100.91.183.72）

## 1. 主机

| 项 | 值 |
|---|---|
| Windows | Microsoft Windows 10 专业版 10.0.19045 (22H2) |
| 内核 WSL | wsl.exe 10.0.19041.3636（inbox 版本，非 Store 版） |
| WSL 内核 | 6.18.33.2-microsoft-standard-WSL2 |
| CPU 配额 | 48 处理器（Xeon Gold 5117 ×2，共 28C/56T） |
| 内存配额 | 48GB（.wslconfig memory=48GB） |
| Swap | 12GB（F:\WSL\wsl-swap.vhdx） |
| 磁盘 | C: 79.5GB 空 / D: 140.4GB 空 / E: 1516.5GB 空 / F: 294.2GB 空 |

## 2. 专用发行版 Exhibition-24.04

| 项 | 值 |
|---|---|
| 系统 | Ubuntu 24.04.4 LTS (Noble Numbat) |
| WSL 模式 | WSL2（Version=2） |
| vhdx 位置 | F:\WSL\Exhibition-24.04\ext4.vhdx（约 717MB，动态扩容） |
| 来源 | TUNA LXC 镜像 20260730_07:42 rootfs.tar.xz（SHA256 6d93867f...a1af7） |
| 默认用户 | baimo（uid=1001，NOPASSWD sudo） |
| systemd | 255.4-1ubuntu8.16，`is-system-running` = running |
| Python | 3.12.3 |
| Git | 2.43.0 |
| apt 源 | https://mirrors.tuna.tsinghua.edu.cn/ubuntu |
| pip 源 | https://pypi.tuna.tsinghua.edu.cn/simple |

## 3. 目录结构（/srv/exhibition，属主 baimo）

```
/srv/exhibition/
├─ incoming/     # 接收暂存（.part → .bin 原子重命名）
├─ sessions/     # 单个会话 <session_id>/
├─ workspace/    # 算法中间产物
├─ cache/        # 模型/工具缓存
├─ logs/         # 服务与任务日志
└─ docs/         # 冻结文档
```

单个会话布局（后续冻结）：
```
sessions/<session_id>/
├─ manifest.json
├─ capture_config.json
├─ calibration/calibration.json
├─ raw/chunks/            # chunk_xxxxxx.bin
├─ index/frames.sqlite
├─ derived/rgb|depth|mcap/
├─ reconstruction/
└─ qa/
```

## 4. 已记录的已知问题（部署期排障记录）

1. **wsl.exe 输出吞没**：`wsl --version/--status/--help/-l -v` 无输出（inbox WSL 不支持，退出码恒 0）。
   规避：输出重定向到文件再读取；`wsl -d <distro> -- cmd` 正常。
2. **systemd-firstboot 阻塞启动**：LXC rootfs 触发 First Boot Wizard 永久等待，阻塞 basic.target →
   sockets.target → dbus。修复：`systemctl mask systemd-firstboot.service` + `systemd-machine-id-setup`。
3. **dbus.socket 启用链接缺失**：distrobuilder 镜像无 Ubuntu 预设策略。修复：
   `ln -sf /usr/lib/systemd/system/dbus.socket /etc/systemd/system/sockets.target.wants/dbus.socket`。
4. **%TEMP% = D:\EXPRESS_programs_file\tmp**（非系统默认），Windows 侧临时文件都在此。
5. **首次 systemd 启动超 10s**：WSL WaitForBootProcess 报错但不致命，二次调用即正常。

## 5. 待冻结（后续任务）

- ROS 2 Jazzy + rosbag2 MCAP（P1-09）
- RTAB-Map（P1-10）
- Open3D（P1-11）
- 协议版本号（与 Capture Agent 协商）
- depth_projection mode（P1-07 验证后冻结）

## 6. P0-02 网络入口（Tailscale → WSL）

- 方案：Win10 19045 无 WSL 镜像网络 → netsh portproxy 转发（已选定）
- portproxy 规则：`0.0.0.0:8765 → <WSL IP>:8765`（WSL IP 重启后变化，当前 172.29.87.38）
- 防火墙规则：`Exhibition WSL Ingest 8765`（TCP 入站放行，所有配置文件）
- 持久化：计划任务 `\Exhibition\WSLPortProxyRefresh`（每 5 分钟，交互登录用户 root，RunLevel Highest）
  - 脚本：`C:\ProgramData\Exhibition\wsl-portproxy-refresh.ps1`（检测 vmmem 存活 → 解析 WSL IP → 幂等重写 portproxy）
- 验收：localhost:8765 → 200（本机）；100.91.183.72:8765 → 200（本机经 Tailscale IP）
- 已知问题：计划任务注册曾出现"SUCCESS 但查询不到"（Task Scheduler 延迟刷新）；普通 shell 手动 /Run 最高权限任务 Access denied（正常权限隔离）

## 7. P0-03/P0-04 协议 v1 与 Ingest Service（基线）

- 协议版本：`exh_common.PROTOCOL_VERSION = 1`（src/exh_common.py 常量，与 Capture Agent 协商的唯一权威来源）
- 双 WebSocket 单端口（8765）：
  - `/ws/control` — JSON 控制消息（hello / session_start / calibration / frame / chunk_end / heartbeat / session_stop / disk_status）
  - `/ws/data?session_id=` — 二进制 `[u32 chunk_index][payload]`（小端）
- 会话状态机：`CREATED → RECEIVING → INTERRUPTED → UPLOAD_COMPLETE →(VALIDATING → VALID/INVALID)`
- 原子落盘保证：`.part` 写入 → fsync → `os.replace` 重命名 `.bin` → **之后**才发 chunk_ack；CRC32C 校验不过则 ack `crc_mismatch` 且不落盘
- 去重/乱序：重复 chunk_index 幂等 re-ack（status=dup）；乱序 chunk 按 index 排序后写入
- 断线续传：`session_start {resume:true}` → 服务端回 `received_chunks[]` → 客户端跳过已收 chunk
- CRC32C（Castagnoli 0x1EDC6F41）：优先 `google-crc32c` C 扩展，缺省回退纯 Python 表实现（仅用于开发调试）
- 心跳超时：30s 无 heartbeat/frame → INTERRUPTED；chunk_end 元数据最多等待 2s（允许 data 先行）

### venv 依赖（/srv/exhibition/.venv，PEP 668 隔离）

| 包 | 版本 | 用途 |
|---|---|---|
| websockets | 17.0.1 | 双 WebSocket 服务（serve handler 单参数 + ws.request.path 分流） |
| google-crc32c | 1.8.0 | CRC32C 硬件加速（64MB ≈ 0.013s；纯 Python 表驱动 1MB ≈ 0.28s，已弃用） |

### systemd 服务

- unit：`/etc/systemd/system/exhibition-ingest.service`（仓库内副本 deploy/exhibition-ingest.service）
- Type=simple、User=baimo、WorkingDirectory=/srv/exhibition、Restart=on-failure、append 日志到 /srv/exhibition/logs/ingest.log
- 状态：`enabled` + active (running) since 21:23:31（`systemctl --user` 不可用，走系统服务）

## 8. P0-05 功能测试结果（2026-07-31，全部通过）

| 场景 | 注入 | 结果 |
|---|---|---|
| 正常 | 150 帧 / 5 chunk | 全部 chunk_ack accepted，5×46080240B .bin 落盘，manifest state=UPLOAD_COMPLETE chunks=5 frames=150 |
| CRC 错 | chunk1 载荷 CRC 翻转 | chunk_ack crc_ok=false（crc_mismatch），不落盘 |
| 重复 | chunk1 发送两次 | 第二次 ack status=dup，幂等 |
| 乱序 | 顺序 1→2→0 | 全部 accepted，按 index 排序落盘 |
| 断线续传 | drop at 35 → resume | 跳过 chunk0，补 1/2 → UPLOAD_COMPLETE（resume-test-001，3 chunk 完整） |

- 索引：`sessions/<id>/index/chunks.sqlite`（列 chunk_index/chunk_id/first_frame/last_frame/frame_count/crc32c/crc_ok/size_bytes/path）
- 数据目录验证：5×.bin 的 SQLite crc_ok 全 1；disk_status 端点返回 {total, used, free} 正常
- 已知坑（记录备查）：websockets 17 handler 单参数签名；pkill -f 自伤用 `[i]ngest_service.py`；客户端 recv_type() 过滤心跳应答防消息错位
