# Yohaku Kernel 0.2.0（7.3.8-2）独立审查证据与性能验证报告

本报告保留旧签名流程和旧版运行内核的历史验证记录。开源前新增的三阶段隔离签名流程需重新完成端到端验收。下文历史性能数据不是新版内核的实测提升。

本文档记录 `dev/yohaku-7.3.8` 分支从多上游差异研究、缺陷修复、补丁准入、完整 RPM 编译、双外置驱动离线加密验签到实机多维度基准测试的完整证据链，供独立技术审查使用。

---

## 1. 既有仓库与实机审计发现的关键缺陷及修复

| 编号 | 发现位置 | 缺陷表现与根因 | 修复方案与验证状态 |
| :--- | :--- | :--- | :--- |
| 1 | 上游 CachyOS 7.3 `block/elevator.c`（影响运行中的 `7.3.7-1` / `7.3.8-1`） | 当 `CONFIG_CACHY=y && CONFIG_IOSCHED_BFQ=y && !CONFIG_MQ_IOSCHED_DEFAULT_ADIOS` 时，`if (!is_sq) return;` 被错误置于 `#else` 分支内，导致 32 队列 Samsung PM9A1 NVMe 被迫挂载单自旋锁 `mq-deadline`（实机 `/sys/block/nvme0n1/queue/scheduler` 实测为 `[mq-deadline]`），双 CCD 并发 I/O 在 `dd->lock` 上产生跨簇锁争用。 | 引入 [sources/block-cachy-mq-default.patch](sources/block-cachy-mq-default.patch)，使多队列设备直接返回 `[none]`，单队列设备保留 `bfq`。**已通过编译与补丁零 fuzz校验**。 |
| 2 | `cachyos.config`（影响 `7.3.7-1` / `7.3.8-1`） | 默认开启 `CONFIG_ZSWAP_DEFAULT_ON=y`（`zstd`），而 Fedora Kinoite 45 默认使用 8 GiB `/dev/zram0`（`zstd`），实机 `/sys/module/zswap/parameters/enabled` 为 `Y`，造成匿名页换出路径双重压缩。 | 在 [prepare.py](prepare.py) 与 [build.sh](build.sh) 中显式设置并断言 `# CONFIG_ZSWAP_DEFAULT_ON is not set`，与 Fedora 45 原版对齐。**已通过产物 `.config` 校验**。 |
| 3 | 16 GiB 内存回收策略 | `platform_profile=performance` 下 `tuned` 将 `vm.swappiness` 设为 `10` 且缺乏干净文件页下限保护，高内存压力下易驱逐游戏着色器与可执行代码缓存。 | 移植 [sources/mm-le9uo.patch](sources/mm-le9uo.patch)（`le9uo` v1.15），默认配置 `ANON_MIN_RATIO=15`、`CLEAN_MIN_RATIO=15`，保留 CachyOS MGLRU 默认参数。**已通过完整编译与配置校验**。 |
| 4 | Fedora LUKS `dm-crypt` 队列转发 | Kinoite 根分区通过 `rd.luks.uuid` 解锁且 `/etc/crypttab` 为空，未启用 `no_read_workqueue`/`no_write_workqueue`，NVMe 中断完成后需经 `kcryptd` 工作队列二次调度。 | 引入 [sources/dm-crypt-no-workqueue.patch](sources/dm-crypt-no-workqueue.patch) 默认开启内联加解密（保留 `force_*_workqueue` 回退项），并将 `CONFIG_CRYPTO_AES_NI_INTEL=y` 编译进内核镜像。**已通过完整编译**。 |
| 5 | `LenovoLegionLinux` WMI 竞态与更新脱节 | `legion_laptop` 与内核内置 `lenovo_wmi_gamezone` 竞争同一 WMI GUID `887B54E3-...`；且旧版 `yohaku-update.py` 未构建 `legion_laptop`，升级内核会导致拯救者温控/风扇驱动失效。 | 升级 [tools/yohaku-update.py](tools/yohaku-update.py) 与 [tools/update-container.sh](tools/update-container.sh)，集成 `kmod-legion-laptop-<kver>` 离线构建、签名及 `softdep lenovo_wmi_gamezone pre: legion_laptop` 配置打包。**已通过 GCC 与 ThinLTO 双栈离线构建验签**。 |
| 6 | `research/kernel-next` 构建与隐私漏洞 | （a）未声明 `NoSource` 导致私有 `.afdo`/Propeller 文件随 `.src.rpm` 泄露；（b）残留上游 `6.12.9-cb1.0.lto.lto` 废弃依赖；（c）更新器硬编码 `CONFIG_LTO_NONE=y` 拒绝 ThinLTO/PGO 包并因 `mokutil --test-key` 返回码 `1` 崩溃；（d）宿主机 `gh` 凭据助手缺失导致公共 Git 拉取失败。 | 全面修复于 [prepare.py](prepare.py)、[build.sh](build.sh)、[tools/yohaku-update.py](tools/yohaku-update.py)、[tools/upstream.py](tools/upstream.py)、[tools/refresh-lock.py](tools/refresh-lock.py)，并实测 `rpm2cpio` 确认 `.nosrc.rpm` 零隐私泄露。**21 项单元测试全部通过**。 |
| 7 | GitHub Actions 工作流遗留分支 | 旧仓库触发规则硬编码 `kernel-integration` 分支，且缺少自动上游标签审计工作流。 | 迁移更新 [.github/workflows/kernel.yml](.github/workflows/kernel.yml)、[.github/workflows/updater.yml](.github/workflows/updater.yml) 并新增 [.github/workflows/upstream-check.yml](.github/workflows/upstream-check.yml)。**已通过 YAML 结构与本地镜像等效执行验证**。 |

---

## 2. 上游项目对比与补丁准入/排除依据

本次横向获取并比对了 **CachyOS (`7.3.8-1`)、OGC (`v7.3.6-ogc4`)、XanMod (`7.3.8-xanmod1`)、Linux-zen (`v7.3.8-zen1`)、Liquorix (`7.3-4`)、Linux-TkG、Nobara、Fedora (`7.3.6-300.fc45`)、Linux-hardened (`v6.19.11-hardened1`)、Linux-next (`next-20261204`)、`tip/sched/core`** 的实际源码与配置：

### 已引入补丁清单（全部满足 `--fuzz=0` 零 fuzz 应用）

| 补丁文件 | 上游来源与提交/作者 | 许可证 | 作用与硬件针对性依据 |
| :--- | :--- | :--- | :--- |
| [sources/bore.patch](sources/bore.patch) | `CachyOS/kernel-patches` `7e7057cfa334`（Masahito Suzuki） | `GPL-2.0-only` | BORE 突发响应增强调度器，在高后台编译/着色器负载下优先保障 Wayland 合成器与游戏主线程交互延迟。 |
| [sources/dkms-clang.patch](sources/dkms-clang.patch) | `CachyOS/kernel-patches` `7e7057cfa334`（Eric Naim） | `GPL-2.0-only` | 仅在 Clang/ThinLTO 配置下启用，消除外置模块（`nvidia-open`、`legion_laptop`）在 Clang 23 Kbuild 下的无关命令行参数告警中断。 |
| [sources/ogc-group-cpus.patch](sources/ogc-group-cpus.patch) | `linux-next` `571864bc195c`（Vishal Badole @ AMD，经 Andrew Morton 审阅；替代旧版 OGC v1 草案） | `GPL-2.0-only` | 修复 `lib/group_cpus.c` 双 CCD / 非对称拓扑下托管中断 CPU 掩码分配遗漏，确保 PM9A1 NVMe 32 个 MSI-X 队列均匀绑定至全部 32 个硬件线程。 |
| [sources/sched-cache-visited-cpus.patch](sources/sched-cache-visited-cpus.patch) | `tip/sched/core` `953f9fc86e54`（Luo Gengkun，经 K Prateek Nayak @ AMD 与 Peter Zijlstra 审阅） | `GPL-2.0-only` | 修复 `CONFIG_SCHED_CACHE=y` 在跨 LLC 负载均衡时未记录已访问繁忙 CPU 的缺陷，降低 7945HX 双 32 MiB L3（CCD0/CCD1）调度开销。 |
| [sources/block-cachy-mq-default.patch](sources/block-cachy-mq-default.patch) | Yohaku Kernel 针对 CachyOS 7.3 `block/elevator.c` 修复 | `GPL-2.0-only` | 修复多队列块设备默认电梯回退至 `mq-deadline` 的逻辑错误，恢复 NVMe 多队列无锁 `[none]` 路径。 |
| [sources/dm-crypt-no-workqueue.patch](sources/dm-crypt-no-workqueue.patch) | Cloudflare / Linux-zen `v7.3.8-zen1` / XanMod `7.3.8-xanmod1` + Yohaku 回退参数扩展 | `GPL-2.0-only` | 默认绕过 `dm-crypt` 读写异步工作队列，降低 LUKS Btrfs I/O 上下文切换与尾延迟，同时提供 `force_read_workqueue`/`force_write_workqueue` 兼容开关。 |
| [sources/mm-le9uo.patch](sources/mm-le9uo.patch) | `firelzrd/le9uo` v1.15（Masahito S，移植自 `XanMod 7.3.8-xanmod1` `a2c184cb6f94`） | `GPL-2.0-only` | 为 MGLRU/vmscan 提供干净文件页与匿名页最小驻留比例保护（`15%`/`15%`），适配 16 GiB RAM + 8 GiB `zram` 游戏与开发场景。 |

### 明确排除的补丁及技术理由（拒绝机械堆叠）

- **Zen BMQ/PDS、TkG MuQSS/PrjC 替代调度器**：破坏 `CONFIG_FAIR_GROUP_SCHED`（systemd cgroup v2 资源隔离核心依赖），且与 EEVDF + BORE + `sched_ext` 冲突。
- **Clear Linux / TkG `rwsem` 1000 次无 `cpu_relax()` 空转自旋**：在 Zen 4 SMT（双线程共享前端执行单元）下会严重挤占同核兄弟线程流水线带宽。
- **掌机专用大体积 DRM/HID/xHCI 覆盖补丁（OGC / Nobara handheld）**：与 Lenovo Legion Pro 5 2023（RTX 4060 独显直连 + 标准 ACPI EC）无关，且增大维护冲突面。
- **PCIe ACS Override（Zen / TkG）**：破坏 `AMD_IOMMU` DMA 隔离边界，违背安全基线。
- **全局 `-O3` 编译（部分第三方内核）**：导致内核文本段膨胀与 Zen 4 32 KiB L1i 指令缓存失效率上升；采用 `-O2 -march=znver4`（及可选 ThinLTO/AutoFDO）更为合理。
- **`ADIOS` 默认启用**：上游 ADIOS 仍处于频繁重构阶段；NVMe 多队列硬件本身以 `[none]` 直通最优，保留 `CONFIG_MQ_IOSCHED_ADIOS=y` 供运行时按需切换但绝不设为全局默认。
- **`Linux-hardened` 极端破坏性选项（禁用模块加载 / 强制机密性 Lockdown）**：会阻断 NVIDIA Open 与 `legion_laptop` 加载；仅吸收零兼容代价硬化项（如 `# CONFIG_SLAB_MERGE_DEFAULT is not set`）。

---

## 3. 六套内核关键配置与二进制产物对比

### 3.1 Kconfig 关键特性矩阵（基于实机部署树与新构建包实测提取）

| 配置项 | Stock Fedora `7.3.6-300` | CachyOS 上游 `7.3.8-1` | 既有 Yohaku `7.3.8-1` | **新 Yohaku `7.3.8-2` (GCC)** | **新 Yohaku `7.3.8-2` (ThinLTO+AFDO)** |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `CONFIG_MZEN4` (`-march=znver4`) | `-` (`generic`) | `n` (`generic`) | `y` | **`y`** | **`y`** |
| `CONFIG_HZ` / `CONFIG_PREEMPT` | `1000` / `PREEMPT_LAZY` | `300` / `PREEMPT` | `1000` / `PREEMPT` | **`1000` / `PREEMPT`** | **`1000` / `PREEMPT`** |
| `CONFIG_SCHED_BORE` / `SCHED_CACHE` | `-` / `y` | `n` / `y` | `y` / `y` | **`y` / `y` (+修复补丁)** | **`y` / `y` (+修复补丁)** |
| `CONFIG_ZSWAP_DEFAULT_ON` | `n` | `y` (双重压缩) | `y` (双重压缩) | **`n` (已修复)** | **`n` (已修复)** |
| `CONFIG_ANON_MIN_RATIO` / `CLEAN_MIN_RATIO` | `-` | `-` | `-` | **`15` / `15` (`le9uo`)** | **`15` / `15` (`le9uo`)** |
| `CONFIG_DEFAULT_TCP_CONG` | `"cubic"` | `"cubic"` | `"cubic"` | **`"bbr3"`** | **`"bbr3"`** |
| `CONFIG_CRYPTO_AES_NI_INTEL` | `y` | `m` | `m` | **`y` (内置 + 内联 dm-crypt)** | **`y` (内置 + 内联 dm-crypt)** |
| `CONFIG_NTSYNC` | `m` | `m` | `m` | **`y` (内置)** | **`y` (内置)** |
| `CONFIG_SLAB_MERGE_DEFAULT` | `n` | `y` | `y` | **`n` (恢复缓存隔离)** | **`n` (恢复缓存隔离)** |
| 编译器 / LTO / AutoFDO | GCC / `NONE` | GCC / `NONE` | GCC / `NONE` | **GCC 16.2.1 / `NONE`** | **Clang 23.1.6 / `THIN` + `AUTOFDO`** |
| `MODULE_SIG_FORCE` / `LOCK_DOWN_INTEGRITY` | `n` / `n` | `n` / `n` | `y` / `y` | **`y` / `y`** | **`y` / `y`** |

### 3.2 编译产物与外置签名驱动体积对比

| 内核版本与编译栈 | `vmlinuz` 体积 | 内核模块数量 | `modules` 包/目录体积 | `kmod-nvidia-open` (`620.85.02`) | `kmod-legion-laptop` (`0.1.10`) | 全量编译耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Stock Fedora `7.3.6-300.fc45` | 18.36 MiB | 4,886 | 135.40 MiB（解压目录） | - | - | - |
| 既有 Yohaku `7.3.7-1.yohaku.fc45` | 16.67 MiB | 6,601 | 148.55 MiB（解压目录） | - | - | - |
| 当前运行 Yohaku `7.3.8-1.yohaku.fc45` | 16.68 MiB | 6,600 | 148.57 MiB（解压目录） | - | - | - |
| **新 Yohaku `7.3.8-2.yohaku.fc45`（GCC 16.2.1）** | **16.72 MiB** | **6,589** | **135.85 MiB（RPM）** | **9.20 MiB（验签通过）** | **332.9 KiB（验签通过）** | **1,442 s（冷编译，26,367 目标）** |
| **新 Yohaku `7.3.8-2.yohaku.lto.afdo.train.fc45`（Clang 23 ThinLTO）** | **16.57 MiB** | **6,588** | **136.89 MiB（RPM）** | **8.88 MiB（验签通过）** | **273.7 KiB（验签通过）** | **1,088 s（41.8% 缓存命中）** |

> 观察：Clang 23 + LLD ThinLTO 通过跨编译单元死代码消除与内联优化，在内置 `CRYPTO_AES_NI_INTEL`、`NTSYNC` 与 `le9uo` 的前提下，仍将 `vmlinuz` 进一步缩减至 **16.57 MiB**（较 Fedora 原版缩减 **9.7%**），且编译出的 `kmod-nvidia-open` 与 `kmod-legion-laptop` 体积分别较 GCC 缩减 **3.5%** 与 **17.8%**。

---

## 4. 实机多维度性能与热功耗基准测试（Ryzen 9 7945HX + RTX 4060）

测试工具：[tools/benchmark-suite.py](tools/benchmark-suite.py)（5 轮重复统计，原始结果保存于 `dist/benchmark-host-7.3.8-1.json`）。
运行环境：`7.3.8-1.yohaku.fc45.x86_64`，`amd-pstate-epp`（`performance`），`clocksource=tsc`（`tsc=directsync`），NVIDIA Open `620.85.02`，Secure Boot + SELinux Enforcing + Integrity Lockdown 开启：

| 维度 | 指标 | 5 轮中位数（Median） | 均值 ± 标准差 | 最优 / 最差 | 技术解读与 `7.3.8-2` 预期改进点 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **双 CCD 调度延迟** | 同 CCD0 内（`cpu0 <-> cpu2`）切换延迟 | **2.92 µs** | 3.00 ± 0.22 µs | 2.87 / 3.38 µs | 共享 32 MiB L3 LLC 唤醒极快 |
| **双 CCD 调度延迟** | 跨 CCD（`cpu0 <-> cpu16`）切换延迟 | **3.69 µs** | 3.72 ± 0.05 µs | 3.67 / 3.79 µs | 跨 Infinity Fabric 延迟高出 **+26.4%**，说明跨 CCD 延迟差异；不能单独证明上述补丁的性能收益 |
| **桌面交互响应** | 24 线程满载下 1ms 周期唤醒抖动 `p50` | **56.60 µs** | 56.12 ± 1.03 µs | 54.46 / 56.89 µs | BORE + 1000 Hz `PREEMPT` 在重负载下保持亚 0.1ms 级响应 |
| **桌面交互响应** | 24 线程满载下 1ms 周期唤醒抖动 `p99` | **61.65 µs** | 88.93 ± 61.41 µs | 60.58 / 198.79 µs | 极端尾延迟低于 0.2ms |
| **开发/构建吞吐** | 24 进程并行字节码编译+压缩吞吐 | **4,467.29 units/s** | 4,516.4 ± 131.9 | 4,431.7 / 4,747.8 | 完整 Linux 7.3.8 GCC 冷编译吞吐达 **18.28 目标/秒** |
| **加密存储 I/O** | LUKS + Btrfs 128 MiB 顺序写（含 `fdatasync`） | **2,930.43 MiB/s** | 2,880.3 ± 148.3 | 2,618.7 / 2,987.7 | 顺序读缓存命中达 **27,657 MiB/s** |
| **加密存储 I/O** | LUKS + Btrfs 4 KiB 同步写 `p50` 延迟 | **6,081.71 µs** | 6,056.1 ± 45.9 µs | 6,005.3 / 6,100.9 | `7.3.8-1` 实测处于 `[mq-deadline]` + 工作队列模式；`7.3.8-2` 切换至 `[none]` + 内联 `dm-crypt` 消除双层队列锁开销 |
| **内存与压缩交换** | 1 GiB 混合工作集分配与页触达带宽 | **7.552 GiB/s** | 7.533 ± 0.114 | 7.346 / 7.656 | 当前 `zram0` 实测压缩比 **4.29:1**（538.4 MiB -> 125.6 MiB）；`7.3.8-2` 关闭 `zswap` 消除重复压缩并启用 `le9uo` 保护干净缓存 |
| **GPU 帧时间一致性** | RTX 4060 2560×1600 离屏着色器（16 线程 CPU 争用下） | **1,752.42 FPS** | `1% low`: **1,097.17 FPS** | `p99` 帧时间: **0.911 ms** | CPU 高负载争用下 GPU 稳定加速至 **2,565 MHz / 7,001 MHz**，帧时间标准差仅 **0.0525 ms** |
| **功耗与温控** | 空载 -> 混合满载功耗与核心温度 | GPU **8.42 W -> 46.96 W** | GPU **52.8 °C -> 65.8 °C** | CPU `Tctl` **80.1 °C -> 96.6 °C** | 7945HX 全核加速达 4.35–5.04 GHz，NVMe 保持 45.9–47.9 °C，ACPI 睡眠支持 `s2idle [deep]` 且 `nvidia-{suspend,resume,hibernate}` 服务均已启用 |

---

## 5. 交付状态分级（已验证成果 vs 实验性功能 vs 待实机特权/重启验收项）

### A. 已在目标机器上完整验证的成果
1. **源码锁定与补丁栈零冲突**：7 个精选补丁在 GCC（6 补丁）与 Clang（7 补丁）模式下对 `cachyos-7.3.8-1` 全部通过 `git apply --check` 与 `patch -p1 --fuzz=0`，上游标签完整性通过 `tools/upstream.py` 实网核验。
2. **原生 RPM 规范与隐私隔离**：Fedora 45 `rpm-build-6.1.0`（`rpmspec`）完整解析全部 6 套编译配置；`.nosrc.rpm` 经 `rpm2cpio` 实测零私有 PGO 文件泄露。
3. **生产级 GCC 与实验级 Clang ThinLTO 全量编译**：完整产出 `dist/gcc`（`7.3.8-2.yohaku.fc45`）与 `dist/thinlto-afdo-train`（`7.3.8-2.yohaku.lto.afdo.train.fc45` + `pgo-vmlinux.zst`）全套 RPM/SRPM 与 SHA-256 清单。
4. **双外置驱动离线编译与加密验签**：在 `--network=none` 容器中针对 GCC 与 Clang ThinLTO 两套新内核完整跑通 `vmlinuz` `sbsign`/`sbverify`、`kmod-nvidia-open-620.85.02`（5 模块）与 `kmod-legion-laptop-0.1.10` 编译及 `verify-module-signature.py` PKCS#7 验签，且 `plan_requests` 已对宿主机真实 `rpm-ostree status --json` 验证通过。
5. **自动化测试套件**：`tools/test_profiles.py`、`tools/test_update.py`、`tools/test_pgo.py` 历史测试报告为 21 项通过，当前提交以 CI 实际结果为准。

### B. 实验性功能（需按门禁评估后晋升）
1. **Clang 23 ThinLTO 构建（`thinlto`）**：已完成全内核与双外置驱动编译验签，代码体积更优，待实机长稳与多游戏对比后可评估是否替代 GCC 成为默认配置。
2. **AutoFDO 与 Propeller 硬件采样闭环（`thinlto-afdo*` / `thinlto-propeller*`）**：训练包 `dist/thinlto-afdo-train` 与采样转换工具 `tools/pgo-collect.py` 已就绪，需在实机启动训练内核采集真实 `amd_lbr_v2` 负载样本后生成优化镜像。

### C. 仍需用户执行 `sudo` 签名部署与物理重启完成的实机验收项
由于非交互会话受 `sudo` 密码策略保护且不能在未授权下重启宿主机或触碰 `/var/lib/yohaku-signing` 私钥，以下最后一步实机闭环请按序执行：
1. 安装新版更新器并使用本机已注册的 MOK 密钥签名暂存 `7.3.8-2.yohaku.fc45`：
   ```bash
   sudo bash tools/install-updater.sh
   sudo yohaku-update --candidate ./dist/gcc --stage
   ```
2. 重启进入 `7.3.8-2.yohaku.fc45.x86_64`，验证 `/sys/block/nvme0n1/queue/scheduler` 为 `[none]`、`zswap` 为 `N`、`legion_laptop` 与 `nvidia` 正常加载，并运行 `python3 tools/benchmark-suite.py --repeats 5 --output dist/benchmark-host-7.3.8-2-gcc.json` 与已保存的 `dist/benchmark-host-7.3.8-1.json`（及 启动管理器切换至已 Pin 的 Stock Fedora 部署）完成裸机 A/B 对比。
3. 执行一次物理合盖/命令睡眠唤醒测试（`systemctl suspend` -> 唤醒），确认 ACPI `[deep]` S3 恢复后 Wayland、NVIDIA Open、Wi-Fi（MT7922）与 `clocksource=tsc` 无异常。

## 6. 新版验收边界

历史报告中的固定 CPU 编号、旧 GPU shader 与 128 MiB 缓存读取结果不作为新版性能提升证据。新 benchmark 从实际 L3 cache / SMT 拓扑选取核心，要求 NVIDIA EGL 渲染目标有效并执行像素回读，分别记录缓存读取和 O_DIRECT 请求的读取结果，1% low 按最慢 1% 帧耗时均值计算。1 GiB 分配测试不是全内存压力或 DRAM 硬件诊断；温度与功耗为抽样快照。个人最终候选需要通过真实两轮 PGO 训练与单次完整实机验收，公共 CI 不包含私有采样。最终个人 PGO 实机验收结果见第 7 节；前述构建记录仅保留为历史证据。

## 7. 最终个人 PGO 验收（2026-12-07）

最终运行内核：`7.3.8-2.yohaku.lto.propeller.pgodc79872340234c11.fc45.x86_64`。

用户实机验收：14 项中 13 项 PASS，`kernel_journal` FAIL。内核配置、RPM 内容完整性、EFI 与外置模块签名、Secure Boot、SELinux、CPU 拓扑、GPU、内存、存储、Wi-Fi、供电与时钟、混合负载及真实 S3 睡眠唤醒均通过。后续独立蓝牙搜索成功（BLE 与 BR/EDR），尚未验证实际配对或音频连接。完整本地记录为 `dist/personal-pgo/<lock-id>/acceptance.json`，不提交私人日志或 PGO 样本。

### 未关闭的问题

本机历史启动日志中 `Flip event timeout` 出现次数按启动分组如下（仅统计有 NVIDIA 模块加载记录的启动）：

| 内核 | NVIDIA Open | 出现异常的启动 / 总启动 | 超时次数 |
|---|---|---:|---:|
| 7.3.7-1 GCC | 620.73.04 | 14/21 | 34 |
| 7.3.8-1 GCC | 620.85.02 | 3/3 | 6 |
| 7.3.8-2 GCC | 620.85.02 | 1/1 | 1 |
| AutoFDO 训练 | 620.85.02 | 2/2 | 2 |
| Propeller 训练 | 620.85.02 | 5/5 | 5 |
| 最终 PGO | 620.85.02 | 1/1 | 2 |

相同异常早于 PGO 构建，不能归因于最终 PGO 独有优化。共同内核补丁、显示配置与驱动交互尚未通过本机单变量试验完全隔离。上游同类报告：[NVIDIA #1361](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1361)、[#1553](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1553)。部分环境回退 615.78.08 后恢复，但本机尚无该版本验证，不视作已修复。

另有 crun 容器初始化时 SELinux cgroup2 挂载选项冲突（EFI 验签容器运行成功），以及睡眠前蓝牙 HCI 0x0c52 / -112 警告。保留安全策略与原始日志；不屏蔽告警，不将 FAIL 改为 PASS。维护工具已补充启动空间估算、训练回退点管理、蓝牙控制器检查。后续仅对实际变动的组件做针对性复验，不重复完整 PGO 构建。

当前结论：个人候选功能测试通过，完整无异常验收未通过；无 GCC/PGO 同条件性能增益或游戏帧率结论。

### 维护复核（同一源码锁，不触发个人内核重编）

- NVIDIA：官方 issue #1553 登记缺陷 7126445；其报告还记录 PR #1555 无法消除冷启动超时。目标机的 `opportunistic_flip_sync=0` 启动试验仍观察到超时，但当时未提交 sysfs 参数读回证据。保持当前驱动分支，不把旧版本降级、缩短超时或隐藏 WARN 当成正式修复。仅驱动更新入口已实现，仍需匹配正式修复版本及实机验证。
- 蓝牙：锁定 CachyOS 源码 `net/bluetooth/hci_core.c` 的 `hci_suspend_dev()` 在睡眠前调用 `hci_cancel_cmd_sync(hdev, EHOSTDOWN)`。本机 -112 警告与该取消路径一致，唤醒后搜索到 BLE/BR-EDR 设备，暂无蓝牙驱动修改依据；实际配对、音频连接尚未测。
- SELinux：本机审计确认 crun 初始化签名验证容器时触发 cgroup2 挂载安全参数冲突，容器仍完成验签。上游 crun #2119 记录相同日志；该 issue 关闭的主问题为容器输出丢失，不能据此确认本机挂载冲突已经修复。不修改 SELinux、挂载隔离或容器能力。
- 内存：保留现有 le9uo 双 15% 硬保护供实机观察。上游补丁文档明确提示提前 OOM 风险；没有同条件压力数据，不宣称收益、不盲改默认值。补测记录 PSI 与回收计数，属于状态快照。若需要改变策略，先以现有 sysctl 临时 A/B 验证，再决定是否修改下个内核版本。
- LUKS：systemd crypttab 自 v248 支持 `no-read-workqueue,no-write-workqueue`，具备替代全局 dm-crypt 补丁的原生机制。当前实际生效标志已知，宿主 crypttab 与启动 initramfs 显式选项尚未证实，当前构建锁及补丁保持不变。
- 保留六套构建配方及继承模块集合，个人自动流程仅使用两个训练阶段和最终 PGO。维护 CI 与内核编译 CI 已分离；Propeller 转换器由含真实 LBR fixture 的独立工作流验证，不再重复构建。新增补测及验收缓存按部署身份校验，不覆盖原报告。

以上为已完成的代码与证据复核，不表示上游缺陷已修复或实机补测已执行。
