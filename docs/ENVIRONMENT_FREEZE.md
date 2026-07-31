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
| mcap | 1.4.0 | MCAP 容器写入/读取（P1-08；register_schema/register_channel/add_message API） |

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

## 9. P1-06/07/08 工具基线（2026-07-31）

| 工具 | 功能 | 验证结果 |
|---|---|---|
| src/validate_dataset.py | 会话校验：manifest/stats/文件/CRC32C 重算/帧结构/连续性/索引一致性 → JSON {status,total_frames,crc_errors,timestamp_regressions} | 150 帧 VALID；resume VALID+stats 差异 issue；字节翻转→INVALID crc_errors=1 |
| src/projection_verify.py | Depth 投影验证：A=SDK 参考 / B=注册模型 / C=朴素基线 三点云，逐像素对比（无 ICP） | 合成模式：registered_vs_sdk 4.9mm vs naive_vs_sdk 158mm（改善 32×）；session-frame 模式从真实 chunk 取帧 |
| src/convert_to_mcap.py | 会话 → rosbag2 兼容 .mcap（手写 ROS2 CDR，sensor_msgs/Image） | 150 帧×2 topic 230MB，1.3s；CDR 字段回读校验通过；depth_projection_mode=unresolved，CameraInfo 不冻结 |

- timestamp_regressions 当前为 0：chunk 帧格式（protocol v1）不含时间戳，真实 HP60CRAW1 样本（u64 ts_us/帧）接入后启用
- depth_projection mode 保持 "unresolved"，直到 P1-07 用真实 SDK 点云验证通过后才冻结（见 PROTOCOL.md MCAP 章节）

## 10. P1-09 ROS2 Jazzy 安装与回放 Smoke Test（2026-07-31）

- 安装：`ros-jazzy-ros-base` + `ros-jazzy-rosbag2` + `ros-jazzy-rosbag2-storage-mcap`（apt，TUNA 镜像源）
  - 源：`deb [arch=amd64] https://mirrors.tuna.tsinghua.edu.cn/ros2/ubuntu noble main`
  - **TUNA 的 ros.key 路径 404** → 改用 `apt-key adv --keyserver keyserver.ubuntu.com --recv-keys F42ED6FBAB17C654`（Open Robotics key）
- 回放验证（全部通过）：`ros2 bag info` 正确解析手写 MCAP（300 消息、双 topic sensor_msgs/Image、时长 9.93s）；`ros2 bag play --loop` + rclpy 订阅 15s 收到 219 对消息，字段/帧率全部正确

### 关键决策与坑（记录备查）

1. **CDR 必须用 XCDR2 布局**（Jazzy rclpy 默认）：string 长度字段**含 null 终止符**（"bgr8"→5）；string 对象**无尾部 padding**（下一成员自行对齐，is_bigendian 紧贴 encoding 的 null）；嵌套结构体成员（std_msgs/Header）前有 4 字节 member header `00 01 00 00`。手写 XCDR1 会致 rclpy "invalid data size"。
2. **FastDDS 在 WSL2 大消息传输失败**（614KB-921KB Image）：topic 能发现但订阅收不到（小消息正常）。解决：**运行 RMW 用 CycloneDDS**（`RMW_IMPLEMENTATION=rmw_cyclonedds_cpp`，已装 ros-jazzy-rmw-cyclonedds-cpp）。
3. **WSL2 DDS 发现**：默认 multicast 发现不稳定；本机回放/订阅设 `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST`。`ROS_LOCALHOST_ONLY` 已废弃（警告但仍 honored）。
4. 跨 RMW 无关的验证捷径：`rclpy.serialization.deserialize_message(raw, Image())` 可直接校验 MCAP 内 CDR 字节与 ROS2 type support 的一致性（无需 init 节点）。

## 11. P1-10 RTAB-Map 启动验证（2026-07-31）

- 安装：`ros-jazzy-rtabmap` + `ros-jazzy-rtabmap-ros`（0.22.1-1noble，TUNA 镜像）
- Smoke test（通过）：`rgbd_odometry` + `rtabmap` 双节点 + 合成 bag（随机点阵墙匀速平移 2px/帧，倾斜平面深度 1100+0.4u+0.25v mm，60 帧 @15FPS），CycloneDDS + LOCALHOST
  - `/odom` ~6.5Hz，quality 541-720（std dev ≈5mm/30mrad），真实位姿 x≈1.10m
  - `/mapData`、`/map`（OccupancyGrid）均发布；local map 12→14、WM 14
  - 回环检测 + 图优化流程跑通（合成周期数据误报回环被 RGBD/OptimizeMaxError=3.0 拒绝，属预期）

### 关键决策与坑（记录备查）

1. **`rtabmap_slam` 包的 `rtabmap` 二进制只是 SLAM 核心，不自带里程计**，/odom 必须外部提供。单独跑 `rtabmap` 会一直 "no odometry is provided. Image is ignored"。正确拓扑 = `ros2 run rtabmap_odom rgbd_odometry` + `ros2 run rtabmap_slam rtabmap` 双进程（与 rtabmap_launch 的 nodelet 布线一致）。
2. **`wait_for_transform` 参数是 double（秒），不是 bool**：`:=false` 会直接 abort（InvalidParameterTypeException）。
3. **RTAB-Map 只用 rgb 的 camera_info**，depth 默认视为与 rgb 已配准（注册）。与我们 depth_projection_mode=unresolved 的工作流衔接：真实深度配准必须靠 P1-07 用真实 SDK 点云定标后注入。
4. **合成数据必须可被特征追踪**：随机点阵（salt-pepper 0.35 概率 235/40）可以；平滑棋盘渐变在部分帧只有 11-17 个 ORB 特征 → "Not enough features in images (old=858, new=16)"。
5. `ros2 bag play --loop` 每圈 /clock 跳变 → 里程计重启、TF buffer 清空：**真实回放要做地图用单遍播放**。
6. 地图数据 topic 是 `/mapData`（不是 `/rtabmap/mapData`）。

## 12. P1-11 Open3D 冒烟测试（2026-07-31）

- 安装：`/srv/exhibition/.venv/bin/pip install open3d`（TUNA 镜像，open3d 0.19.0，连带 numpy 2.5.1/scipy/matplotlib；对既有 venv 依赖 websockets/crc32c/mcap 无影响）
- Smoke test（通过，EXIT=0）：
  - **合成倾斜平面**（复用 P1-07 synthetic_depth_grid，σ=2.5mm）：点云 307200 pts（全像素有效）；平面拟合 RMSE **2.47mm**（≈噪声 σ）；法向量 (-0.1806,-0.1137,0.9770) vs 解析解 (-0.1845,-0.1153,0.9759)，**点积 0.99999**；平均深度 1.0997m
  - **真实 chunk 帧**（session 323ff0cd 第 30 帧，extract_frame 取出）：点云成功构建，14083 pts（随机噪声深度大部分 >3m 被默认 depth_trunc 丢弃，属预期）

### 关键决策与坑（记录备查）

1. **`create_from_color_and_depth` 默认 `depth_trunc=3.0m`、`depth_scale=1000.0`**：uint16 mm 深度直接用默认 depth_scale 即正确（mm→m）；若数据含 >3m 深度需显式调 depth_trunc。
2. Open3D 是 P1-07 depth_projection_model 定标后的点云消费路径；当前 depth_projection_mode=unresolved 时只做几何验证，不冻结投影参数。
3. venv python 复用 `/srv/exhibition/src`（sys.path 注入），synthetic_depth_grid / extract_frame 两个工具函数跨 P1-07/P1-11 共用。

## 13. P2-12 Exhibition CLI（2026-07-31）

- 新增 `src/exhibition_cli.py`（CLI_VERSION 2.0.0），六个子命令全部接入既有工具 CLI，无工具重写：
  - `ingest-status [--live]`：遍历 sessions/+incoming/ 列出各会话状态（manifest state、chunk bin/part 计数与字节、mcap 存在性、validation.json 存在性）；`--live` 额外经控制 WS 查询 ingest 服务的 disk_status
  - `validate SID`：跑 validate_dataset.py --pretty，把报告持久化为 sessions/<sid>/validation.json 工件
  - `unpack SID [--frame N] [--out DIR] [--no-hash]`：纯标准库按 DATA_FRAME_HEADER 解析 chunk_*.bin，写出 frame_%06d.rgb/.depth；--frame 只抽单帧，报告文件列表封顶 500 条
  - `convert SID [--max-frames N] [--verify]`：跑 convert_to_mcap.py，输出 mcap 计入工件
  - `replay SID [--timeout S] [--rate R] [--loop]`：bash -c 包装 source setup.bash + CycloneDDS env，`timeout` 包裹 `ros2 bag play`；exit 124 视为成功（超时预期）
  - `projection-test --synthetic|--session SID [--frame N] [--sdk-pointcloud PATH] [--width/--height/--stride/--seed]`：跑 projection_verify.py，sdk-pointcloud 计入工件
- **审计日志**：每次运行 append 一行 JSON 到 logs/tasks.jsonl（task id、command、argv、CLI 版本 + repo git short hash + 工具脚本 sha256、起止时间、duration_s、exit_code、工件 sha256、工具 JSON 报告）；详细 stdout/stderr 写入 logs/tasks/<id>.log。run_tool 只执行+记录，finish_task 每次调用只收尾一次（防止双写）。
- 冒烟测试全部通过（session 323ff0cd）：ingest-status exit0；validate → validation.json（VALID 150 帧）；unpack --frame 30 → rgb 921600B + depth 614400B（尺寸正确）；convert --verify → 300 messages 自检通过；replay --timeout 15 → 9.93s bag 自然播完 exit0（无需触发超时）；projection-test --synthetic → registered RMSE 5.63mm vs naive 170.07mm，improvement 31.99x，76800 pts。
- 关键决策与坑：
  1. `global` 与 argparse `default=ROOT` 冲突（SyntaxError: name used prior to global declaration）→ --root 默认值改 None，main() 里 `args.root.resolve() if args.root else ROOT` 再统一重算 SRC/VENV_PY/LOGS 等派生全局，顺带修复 VENV_PY 在 --root 下的陈旧问题。
  2. run_tool 新签名 `run_tool(record, argv)`，_tool_file 必须放在 record 顶层（validate/convert/projection 一致）；cmd_replay 的缺 mcap 分支也要 finish_task+print_result+exit 三件套，避免旧 draft 的 double-append。
  3. projection-test 子 parser 原无 --synthetic 参数（synthetic 是隐式默认），显式传会 unrecognized arguments → 补 store_true 参数。
  4. replay 对短 bag（< timeout）自然播完返回 0，expected_timeout=false，两种结局都按成功处理。

## 14. P1-07 真实设备定标冻结（2026-08-01）

- 真实样本来自采集笔记本审计导出 `E:\BaiduSyncdisk\工作目录\audit_output.zip`（两类：`expC/` 棋盘格定标 3 轮 × 18 帧，`capture_e2e/` 测试空间 146 chunk × 6692 帧），已解压于 `samples/expC/`（npz 原始样本与 sdk_clouds 不入库，round*/ 与 sdk_clouds/ 已在 .gitignore 排除；入库的是 build 脚本 + calibration_rounds.json + report_expC.md 定标证据）。
- 设备：HP60C，SN ASC60CF08000539，SDK v1.2.14.20240129；标定板 8×6 内角点、实测边长 24.9mm，3 轮独立标定全部 54 帧角点检测通过。

### 定标结论（与笔记本 report_expC.md 一致，服务器端复现）

1. **SDK 内参是忽略畸变的近似标称值**（不是已去畸变模型）：SDK fx=566.16 比实测标定均值 586.11 偏小 **3.52%**，fy 偏小 4.19%；标定恢复 k1=-0.0250±0.0041（边缘桶形畸变约 -2.5%），3 轮稳定、轮内 RMS 0.12~0.35px。
2. **棋盘边长恢复（服务器端 54 帧复现）**：标定模型 25.16mm（**+1.05%**）vs SDK 模型 26.01mm（**+4.45%**），真值 24.9mm → 标定内参物理尺度正确，SDK 内参 X/Y 系统性偏大 ~4.5%（Z=depth 本身正确）。
3. **冻结参数（3 轮均值）**：fx=586.1101, fy=589.1823, cx=330.8267, cy=233.5581, k1=-0.02497, k2=+0.52914, p1≈-0.00028, p2≈0.00006, k3=-1.37191（k2/k3 高阶项相互抵消，有效畸变 k1 主导；p1/p2≈0 无切向畸变）。

### P1-07 真实样本验证结果（sessions/expc-real-001，18 帧）

- 构建：`samples/expC/build/build_expc_session.py` 把 round1 npz 转服务器会话格式（manifest 带 calibration + incoming chunk bin），并生成 SDK 参考点云（SDK 内参反投影，stride 2、跳过 z=0、v-major/u-minor 与 point_cloud() 逐像素同序）。
- `projection-test --session expc-real-001 --frame 0 --sdk-pointcloud samples/expC/sdk_clouds/f00.xyz`：
  - registered（标定内参）vs SDK：**mean 27.0mm / rmse 36.3mm / max 77.6mm**
  - naive（fx=520）vs SDK：**mean 38.2mm / rmse 42.6mm / max 118.5mm**
  - confidence 0.9983；注册模型比 naive 更接近 SDK，两者差异本质是两套内参的尺度差（registered 物理正确、SDK 偏大 4.5%）。

### depth_projection_mode 冻结

- `convert_to_mcap.py`：`depth_projection_mode` 不再硬编码 unresolved —— 当 manifest 含 `sdk_pointcloud_reference=true` 且 `depth_intrinsics` 时冻结为 **`registered`**（camera_info=`calibrated:expC-3round-mean`，metadata 写入 depth_intrinsics + distortion）；模拟/未定标会话保持 **`unresolved`**（draft-not-frozen）。
- 双向验证：expc-real-001 → registered ✓；323ff0cd（模拟）→ unresolved ✓。
- 语义：服务器对真实设备会话生成**物理精确**点云（毫米级 X/Y，棋盘验证 +1.05%）；与 SDK 点云的 27mm 差异为两模型系统性差，不是误差。

### 关键决策与坑（记录备查）

1. **npz 角点处 depth 存在空洞**（54 帧中 41 帧全有效，round3/f09 达 16/48 无效）：棋盘边长统计按 6×8 网格掩码只取两端有效的邻边，避免整帧丢弃。
2. **SDK 参考点云必须与 point_cloud() 逐像素同序**（v-major/u-minor、同 stride、跳过 z=0），否则 compare() 按索引配对全部错位。
3. **expC 样本走服务器会话结构**（sessions/expc-real-001 + incoming/expc-real-001/chunks）即可被 P2-12 CLI 与 P1-07 工具直接消费，无需新工具；样本在 sessions/、incoming/（gitignore）不入库，构建脚本入库可复现。
4. **capture_e2e（测试空间）是笔记本 ASCC 格式**（"ASCC" 魔数 + version1 + 帧计数 44/2s；rgb 为 JPEG85、depth 为 zstd3，但 SOI/zstd 魔数计数与帧数不匹配，需笔记本 capture 工具格式文档或导出的服务器协议格式才能解析）——列为后续端到端验证项，不影响本次定标冻结。
