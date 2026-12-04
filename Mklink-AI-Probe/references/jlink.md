# J-Link 调试器

本页说明用 SEGGER J-Link 代替 MKLink/HPMLink 下载器时的连接方式、可用功能和边界。
J-Link 与 MKLink 共用同一套上位机、CLI、MCP 和共享后台，但传输层完全不同。

## 环境要求

- 安装 SEGGER J-Link 软件包（提供 `libjlinkarm` / `JLink_x64.dll` 与 `JLinkExe`）。
- `pylink-square` 由 pyOCD 依赖自动安装；官方安装包已包含。
- 上位机会按以下顺序寻找 J-Link 动态库：`MKLINK_JLINK_LIB` / `JLINK_DLL_PATH`、
  `PATH` 中的 `JLinkExe` 所在目录、`/opt/SEGGER`、`$HOME/opt/JLink*`、
  Windows `Program Files/SEGGER/JLink*`、`/usr/local` 和系统库缓存。
- 找不到库时，设备列表不会出现 J-Link，也不会回退去打开任意串口。

可选环境变量：

| 变量 | 作用 |
| --- | --- |
| `MKLINK_JLINK_LIB` | 直接指定 J-Link 动态库文件 |
| `MKLINK_JLINK_DIR` | 指定 J-Link 安装目录 |
| `MKLINK_JLINK_PART` | 未从工程配置得到目标型号时使用的芯片型号 |
| `MKLINK_JLINK_DEVICE` | 直接覆盖 J-Link 设备名（如 `HPM6E6YxGNx`） |
| `MKLINK_JLINK_INTERFACE` | `JTAG` 或 `SWD` |
| `MKLINK_JLINK_SPEED_HZ` | 连接时的目标速度 |
| `MKLINK_DISABLE_JLINK` | 设为 `1` 时完全隐藏 J-Link（测试或只允许 MKLink 时使用） |

## 连接

1. 设备列表把 J-Link 显示为 `jlink:<序列号>`，例如 `jlink:174504245`。
   共享后台、别名、窗口切换和“释放下载器”都按这个身份工作。
2. 目标型号来自工程 `.mklink/config.json` 的 `mcu_key` / `target_part`、
   `.mklink/project_info.json` 的 `device`，或环境变量 `MKLINK_JLINK_PART`。
3. HPM 型号会转换成 SEGGER 设备名：`HPM6E6YIGN` → `HPM6E6YxGNx`，
   `HPM6750IVM` → `HPM6750xVMx`。没有型号时只按通用 `RISC-V` 连接，
   可读内存、RTT 和调试，但**不能烧录**（J-Link 需要精确设备选择 Flash 算法）。
4. 在线烧录页必须选择精确目标型号；探针列表中的 `jlink:` 条目可直接用于任务。
5. HPM JTAG 的 `0x1000563D` 只能说明是 HPM RISC-V，不能区分具体型号、Flash 容量
   或板级配置；不要用它代替 `target_part`。

## 可用功能

| 功能 | J-Link 行为 |
| --- | --- |
| 在线烧录（HPM） | 使用 J-Link 自带 Flash 算法，按镜像地址烧录并可选读回校验 |
| 在线烧录（ARM） | 走 pyOCD + J-Link 探针；以实际目标 Pack/算法为准 |
| 内存读写 | 通过 J-Link 直接访问，支持批量读和窗口写入 |
| RTT | J-Link RTT，可多通道读取和下行写入 |
| SuperWatch | 上位机定时采样目标内存，频率由主机周期决定 |
| 外设/SVD 采集 | 通过内存读取实现 |
| RISC-V 调试 | 暂停、继续、单步、GPR/PC/CSR 读取、GPR/PC 写入、8 个逻辑断点槽 |
| 复位 | 默认/硬件/软件复位；全片擦除以 J-Link 擦除为准 |

RTT 和 SuperWatch 可以同时运行；J-Link 的访问在同一个会话内串行化。

## 不支持或受限

| 功能 | 原因 |
| --- | --- |
| 目标供电/VCC 控制 | J-Link 不提供 MKLink 的供电通道 |
| 断电复位 | 需要可编程 VCC；J-Link 路径拒绝该复位方式 |
| 脱机烧录 | 依赖 MKLink 下载器固件和存储 |
| 下载器固件检查/升级 | J-Link 固件由 SEGGER 工具维护 |
| 串口助手、Modbus | J-Link 没有 UART/RS485 通道 |
| SystemView / RTOS Trace | 现有采集依赖 MKLink MUX 通道 |
| HPM OTP / USART ISP / 脱机 OTP | MKLink 专属路径 |
| 扇区/范围擦除 | J-Link DLL 只提供全片擦除；请在烧录任务中由 Flash 算法擦写 |
| ARM 的 MKLink HardFault/FPB 专用接口 | J-Link 路径按 pyOCD 目标能力提供，未实现同样的命令面 |

不支持的入口会返回明确原因，不会自动回退到串口、不会重放写/复位操作。

## 烧录语义

- 程序动作由 J-Link 的 `JLINK_DownloadFile` 执行：按设备 Flash 算法擦除所需扇区后写入。
- 校验动作由上位机按镜像段读回比较，不复用写入结果当校验结果。
- 镜像地址：HEX 使用文件内地址；BIN 使用页面/工程给出的基地址（HPM 默认 `0x80000000`）。
- 烧录完成后按“复位方式”执行一次复位并运行；若任务要求保持暂停，请使用连接后暂停模式。
- 烧录前会释放同一下载器的共享仪表盘会话，避免两个 J-Link 会话争用。
- 单独的“范围擦除”在 J-Link 路径会失败并提示改用全片擦除或直接烧录。

## 排障

- **列表没有 J-Link**：确认 SEGGER 软件已安装、USB 权限（Linux `99-jlink.rules`）正确；
  用 `JLinkExe` 能枚举到探针后再刷新。
- **找不到 Flash 算法/设备**：检查目标型号是否映射到 SEGGER 设备名；必要时用
  `MKLINK_JLINK_DEVICE` 显式指定。
- **连接目标失败**：核对 JTAG/SWD 接线、目标供电、`VTref`，以及是否被其他调试器占用。
- **RTT 找不到控制块**：先加载与板上程序一致的 ELF，确认程序已初始化 SEGGER RTT；
  动态搜索需要可信 RAM 图。
- **SuperWatch 采样变慢**：J-Link 由主机轮询，采样周期受上位机调度和 J-Link 访问速度限制；
  变量地址越集中越快。
- **J-Link 固件模块版本偏低**：例如 J-Link Pro V4 的 RISC-V 模块可能提示 `V0` 限制。
  可继续使用，但异常时先用 SEGGER 官方工具更新 J-Link 软件。

## 验证状态

- 已在 HPM6E6Y + J-Link Pro（JTAG，IDCODE `0x1000563D`）上验证：
  探针发现、连接、内存读写、RTT 多通道读取、1 kHz SuperWatch（约 500 样本/0.5 s）、
  RISC-V 暂停/继续/单步、PC/SP/RA/mstatus/mcause/dcsr 读取、GPR 写入与恢复、
  逻辑断点设置/查询/清除。
- 在线烧录已在同一目标上实机验证：经共享后台提交 `connect/program/verify/reset/disconnect`
  任务成功，`DFS-3M.hex` 的 521,256 字节由上位机独立回读全部一致；复位后 RTT 启动日志正常。
- MKLink 原有路径未修改行为；相关回归测试通过。J-Link 不支持的功能在入口处显式拒绝。
- 同一进程同时连接多台 J-Link 受 pylink/SEGGER DLL 多会话限制；本轮按单台验证，
  多台时请分窗口或分进程使用。
