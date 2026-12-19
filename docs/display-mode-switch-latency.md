# 显示模式切换延迟

## 基线与证据边界

实施起点为 `1ad5cd8c39bd93abb9657c0c25376d3fc23575d5`，提交后工作区干净，`Sources/`、`Package.swift` 与 `47d0a3f` 一致。已安装的 `/Applications/Extilume.app`（0.1.0，build 1）可执行文件与 `dist-dev/47d0a3f/Extilume.app` 中的副本经 `cmp` 确认一致。该副本用于只读快照采样（见 Git 提交 `1ad5cd8` 中该提案的 `design.md`），没有本次新增计时。现场对照前须另记含诊断的未优化构建及候选的源码、差异和实际运行映像。

## 显式切换路径

下表位置相对 `Sources/ExtilumeNative/`，以实施起点的符号为准。现有恢复计时未串联一次菜单请求。

| 阶段 | 调用与门禁 | 需要区分的时间 |
| --- | --- | --- |
| 菜单受理 | `MenuBarApplication.selectMode/retryApplication` 先显示进行中，`DisplayModeCoordinator.selectMode` 按可用模式、忙状态和偏好保存结果分流 | 动作入口、拒绝、已生效无操作、首次启动、重试。偏好和勾号不能证明效果 |
| 互切 | `finishHandoff` 检查旧代次，等待旧控制器退出恢复并清理 lease，失败不启动下一模式 | 旧模式退出至恢复、清理完成，计入总耗时，保留用户布局 C |
| 外屏主屏 | `PrimaryController.startApplication` 在串行队列处理旧责任后直接应用；`retryApplication` 核对请求并取消自动重应用；`performApplication` 检查来源、睡眠和退出 | 入队、开始、核验。Core 的 `PrimaryReapplicationScheduler.schedule` 的 1 秒合并针对自动事件 |
| 主屏事务 | `PrimaryController.apply` 比较目标，落盘后独立复核再写，写后读回；`refreshApplicationStatus` 再核对双屏和主屏 | 快照、提交、目标读回、状态发布及菜单渲染分别计时 |
| 仅外屏 | `InternalApplicationController.launch/handshakeAttempt` 校验 worker，已有 worker 可接收 reapply；`InternalApplicationWorker` 启动 GuardSession | 排队、启动、握手、helper 就绪。退出 watchdog 和 IPC 超时均为上界 |
| 受保护迁移 | `DisplayGuard` 建立保护，`translateProtectedInternalLayout` 在变化时经 `configureOrigins` 两次复核，读回目标后才进入 `performProtectedInternalDisable` | 分开记录保护、主屏迁移与内屏停用；复用 `InternalLifecycleTiming` 的硬件 witness、停用和恢复事件。当前故障、未决责任、身份或保护失败均不能绕过 |

`SnapshotWitness.freshSnapshot` 经独立进程执行 `stableSnapshot`。普通快照还用于 GuardRecovery、内屏恢复与退出核验、StableHelperLossCloseout、外屏验证与输入发现、批次门禁。原点提交也用于主屏恢复、owner／helper 恢复、外屏控制与验证、批次应用。区分应用与恢复作用域，保留批次额外验证；后台探测、自动重应用、第三模式和无操作均不作为显式切换成功样本。

## 验收状态

已完成普通外屏主屏首次选择的软件对照。物理点击至肉眼可见变化、同模式重试、互切、仅外屏及修复候选均未验证。

## 本地计时

仅在获准的诊断进程环境设置 `EXTILUME_SWITCH_TIMING=1`，子进程继承该值。默认关闭，无持久偏好。沿用标准输出，按行解析 JSON，筛选 `type=display-switch`。采集端须持续读取，避免管道背压。诊断有开销，现场须用相同采集方式并单列启用前后的差异。

- `continuousNs` 是同机跨进程可比的 `mach_continuous_time` 纳秒值，包含睡眠。按时间排序，不能按输出顺序推算先后。原点提交前后只取时间，返回后才打印两端标记。
- `request` 是为一次菜单动作临时生成的 UUID。主进程跨队列保留该值。以 `menu_action` 或 `retry_action` 为起点，后续各端点减去起点再除以 1,000,000 得到毫秒，总耗时保留排队和交接。物理点击与可见变化另用同一外部观察方法计时。
- `pid` 为事件进程，`peer` 为涉及的另一进程。沿同一请求的 `worker_spawned` 或 `worker_reapply_queued` 找到 worker，再由 `helper_spawned`、`protection_ready` 和 `witness_spawned` 找到子进程。退出交接看 `retiring_worker`。子进程和后台事件可无 request，只在同次采集、对应进程存活期和明确的命令时间窗内关联，不跨请求沿用 PID。并发来源不清、缺端点、进程重用或缺少读回时单列不可判定。
- `stage` 为固定阶段，`failure` 只记录已有错误分类，如 `channel-timeout`、`witness-timeout`、`witness-exit`。新增标记不输出原始错误、显示身份、目录、恢复记录或握手凭据。原始输出仅本地保留，对外只提供去除 PID 和请求标识的阶段耗时及结果。

| 端点 | 解释 |
| --- | --- |
| `primary_accepted` / `external_only_accepted` | 协调器已受理。重试另见 `retry`。拒绝、无操作、取消分别看 `rejected`、`no_op`、`cancelled` |
| `handoff_started` → `old_mode_restored` → `handoff_finished` | 旧模式退出恢复、责任清理。恢复失败或清理未完不算交接成功 |
| `primary_queued` → `primary_started` 或 `retry_queued` → `retry_started` | 主屏控制队列等待。写前独立复核从 `primary_prewrite_check` 开始 |
| `worker_queue` → `worker_queue_started` → `worker_spawned` → `worker_handshake_finished` | 区分启动排队与身份握手。另看 `worker_start_received` → `worker_session_started`，已有会话重试看 `worker_reapply_received` → `worker_reapply_started` |
| `helper_spawn_started` → `helper_spawned` → `helper_handshake_started` → `protection_ready` | 首次建立保护。复用 helper 时仍须验证保护就绪 |
| `display_witness_started` / `active_witness_started` / `hardware_witness_started` → `witness_spawned` → `witness_finished` 或 `witness_failed` | 普通、活动显示和硬件快照。结合既有 `internal-lifecycle` 的角色和阶段细分请求、回复、退出；嵌套时间不重复相加 |
| `origin_commit_started` → `origin_commit_returned` → `primary_readback` 或 `protected_primary_readback_verified` | 应用原点提交、返回、目标布局读回。恢复提交起点为 `restore_commit_started`。已经是目标布局时可无应用提交 |
| `disableStarted` → `disableFinished` → `internal_disable_readback_verified` | 前两项来自既有生命周期计时。停用事务返回后还须核对外屏独占、内屏 inactive 和保护 |
| `applied_published` / `incomplete_published` → `status_rendered` | 协调器发布及菜单渲染完成。仅有状态不能证明发生切换。失败、未完成、取消、无操作及人工救援不得计入成功样本 |

Debug 构建通过。当前 Command Line Tools 缺少 XCTest 模块，正式 `swift test` 未通过编译。使用 Swift 6 和项目已有隔离断言替代层执行 PrimaryApplication、DisplayModeCoordinator、InternalApplicationController、ProtectedInternalApplication、SnapshotWitness、InternalLifecycleTiming 六组同源测试，计时关闭和开启各 135 项通过。关闭时无新增输出，开启时检查了 186 条切换事件的字段。覆盖注入的 worker 握手、真实测试子进程的 witness 返回与超时、保护先行和取消；未验证实机完整跨进程时间线。Core 恢复记录、批次预算和保护协议格式未改。

## 2026-12-19 普通外屏主屏基线

macOS 27.3（26C62），开盖双屏扩展。内屏 1728×1117（3456×2234，120 Hz），外屏 1920×1080（3840×2160，模式报告 144 Hz）。起始 C 为内屏主屏，外屏原点 (1728, −545)。目标为外屏主屏，内屏原点 (−1728, 545)。固定同一连接、缩放和模式。先系统设置 5 次，再用含诊断的未优化 Release 各从新会话选择 5 次，无随机化。两组都用 AXPress 操作已展开菜单中的目标项，不含展开菜单或启动 App 的时间。

本地证据目录为 `.local/verification/switch-1ad5cd8.1saHTX/`。执行前冻结的 `plan.txt`、`1ad5cd8` 上的 `source.patch` 与新增 `SwitchTiming.swift`、签名验证通过的 `Extilume.app`、`panel.swift`、`measure.py` 和 `report.py` 留在本机。应用用独立偏好和状态目录启动，逐次核对进程路径、无已选模式、无旧责任。未覆盖日常安装。原始文件含本机信息，不随文档分发。

### 两组共同端点

单位均为 ms。以发出 AXPress 前的连续时钟为零点，CG 列为独立进程中上次仍是内屏至首次读到外屏的 `CGMainDisplayID()` 调用区间，AX 列为系统设置外屏“用作”控件读到“主显示器”的区间。两列均为软件观测，不能证明显示器首帧或物理点击时间。轮询间隔分别设为 2 和 15 ms，调用会阻塞，CG 实际区间最宽 58.92 ms，AX 最宽约 395 ms。各列分别统计上下端点，不把轮询间隔当作误差上限。

| 次序 | 系统 CG | 应用 CG | 系统 AX | 应用 AX |
| --- | ---: | ---: | ---: | ---: |
| 1 | 174.82–227.46 | 671.39–683.55 | 151.70–529.83 | 1111.55–1219.56 |
| 2 | 173.65–184.46 | 638.99–651.22 | 154.26–535.56 | 1080.28–1121.32 |
| 3 | 175.75–234.66 | 650.43–706.10 | 150.68–534.51 | 1098.25–1203.31 |
| 4 | 173.08–183.47 | 646.92–659.59 | 150.15–539.78 | 1136.54–1202.67 |
| 5 | 169.97–184.61 | 697.04–744.29 | 154.01–548.90 | 1150.74–1194.83 |
| 中位数 | 173.65–184.61 | 650.43–683.55 | 151.70–535.56 | 1111.55–1202.67 |
| 最大值 | 175.75–234.66 | 697.04–744.29 | 154.26–548.90 | 1150.74–1219.56 |

CG 中位数差约 466–510 ms，按两组区间交叉相减。每次切换、恢复均另由两次独立快照核对完整布局、身份和模式。首轮系统恢复时选内屏缩略图未生效，写前停止，改用已核实的外屏“扩展显示器”恢复。应用首轮首次展开菜单返回 AX 超时，未发出目标动作，核对无请求、无记录和 C 后重新定位菜单项。两次准备操作均未计入 10 个成功样本，无目标请求被拒绝或切换失败。每次应用正常退出后独立终验，5 个测试目录无未决责任。最后重启原日常应用，双屏、原恢复基准和已接管的外屏主屏均回读一致。

### 应用内分段

下表各列为阶段耗时。入口指 AXPress 至 `menu_action`，写前指菜单动作进入至原点提交开始，含排队和两次快照。提交为原生调用及其门禁耗时，读回为提交返回至目标核验，刷新为目标核验至菜单渲染。末列为从 AXPress 到菜单渲染的总时长。

| 次序 | 入口 | 排队 | 初始快照 | 写前快照 | 写前合计 | 提交 | 读回 | 刷新 | 总时长 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 344.80 | 0.08 | 171.75 | 150.14 | 328.80 | 165.59 | 196.65 | 148.56 | 1184.41 |
| 2 | 342.93 | 0.02 | 157.21 | 138.59 | 298.47 | 144.32 | 222.97 | 153.26 | 1161.95 |
| 3 | 345.74 | 0.02 | 153.16 | 147.89 | 303.61 | 148.13 | 229.04 | 154.18 | 1180.70 |
| 4 | 343.27 | 0.02 | 156.29 | 147.57 | 306.87 | 150.91 | 218.29 | 156.85 | 1176.18 |
| 5 | 348.49 | 0.05 | 182.32 | 157.29 | 348.93 | 156.34 | 218.34 | 155.17 | 1227.27 |
| 中位数 | 344.80 | 0.02 | 157.21 | 147.89 | 306.87 | 150.91 | 218.34 | 154.18 | 1180.70 |
| 最大值 | 348.49 | 0.08 | 182.32 | 157.29 | 348.93 | 165.59 | 229.04 | 156.85 | 1227.27 |

逐次计算占总时长的比例再取中位数，入口 29.19%、两个写前快照 25.83%、写前其余 0.26%、提交 12.74%、读回 18.56%、刷新 13.06%。各项独立取中位数，不能直接相加。AXPress 至应用确认目标中位数 1026.51 ms，最大 1072.10 ms。CG 主屏已可在提交返回前被观察到，不能把后续读回和刷新时间都归入主屏变化前的等待。

诊断成本仅做局部估算。用 Debug 模块、行缓冲和本地文件输出，30 批各 25 个合成标记，中位 0.34 ms、最大 2.71 ms。实测每次关联 27 个标记。此检查未覆盖诊断对系统调度的影响，也没有在关闭诊断后重复真实切换，未从结果中扣减。

### 瓶颈与候选判断

从 AXPress 到开始提交的中位数为 650.14 ms，最大 697.42 ms。入口前的 344.80 ms 可能包含辅助功能调用与菜单事件分发。若改用物理点击同步录像和入口标记后该段显著缩短，就不能把这段差值归给日常点击。当前没有证据支持改动菜单行为。应用内排队最大仅 0.08 ms，可排除本组请求等待了自动重应用的 1 秒合并窗口。首次选择没有旧模式恢复或仅外屏保护握手，这一结论不外推到互切。

从菜单动作进入到开始提交，两次独立快照合计中位数 303.86 ms，最大 339.61 ms，占写前时间的比例逐次为 97.90%、99.11%、99.16%、99.02%、97.33%，中位数 99.02%。每次 `stableSnapshot` 至少等待一次 100 ms 再比较。扣除两次名义等待，剩余约 104 ms 包括进程启动、读取、身份核验、调度与退出，尚未分离。首份快照确定恢复基准，第二份在落盘后确认配置仍然匹配，不能合并或用缓存替代。

可检验的假设是 `SnapshotWitness.waitForExit` 在子进程已退出后仍等待下一次轮询。若两次各多等一个 10 ms 周期，及时唤醒预期仅节省约 20 ms，低于本次最宽 CG 观测区间。若首次检查已退出，或等待主要发生在退出前，则该假设不成立。

用同一 Release 的 `--display-snapshot` 补测 20 次只读请求（本地 `exit_check.py`）。Python 接收并解码响应后立即检查，20 次均尚未退出，从首次检查前到 kqueue 通知退出的中位数 1.04 ms、最大 2.40 ms，最终均正常退出。若 Swift 父进程也在相同时点检查，按名义轮询周期估计两次共可减少约 18 ms。两端解码和校验时序不同，此估算不能证明实际收益。轮询不足以解释主要差距，也没有证据支持缩短稳定观察窗口，故不进入候选实现和性能验收。

任何候选均须保留独立新鲜读回、稳定性和硬件身份比较、恢复 C 落盘与写前复核、旧代次拒绝和重复请求互斥、睡眠与退出取消、进程正常退出核验及原超时预算。涉及仅外屏时还须保留当前会话故障与未决恢复准入、独立保护先行和停用前核验。成功状态只能在目标读回后发布。
