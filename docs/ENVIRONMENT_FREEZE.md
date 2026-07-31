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
