# Yohaku Kernel

面向 **Lenovo Legion Pro 5 2023（AMD Ryzen 9 7945HX + NVIDIA GeForce RTX 4060）** 与 **Fedora Kinoite 45（Atomic / `rpm-ostree`）** 打造的定制 Linux 内核体系，兼顾游戏帧时间稳定性、桌面低延迟响应、编译吞吐、能耗控制、安全强制与原子可回滚性。

当前 R5 完整优化源码候选：Linux `7.3.8`，RPM release `5`，目标 `7.3.8-5.yohaku.pgo.fc45.x86_64`。上游锁定 CachyOS `cachyos-7.3.8-1`（`6cbeb8c5e34e49a3b4c59e9c9e80cc45d7e0d5a7`），继承 R4.1 的十个有效补丁。普通 Fedora 本地 Clang/ThinLTO/AutoFDO/Propeller 三阶段构建、签名及部署预览见 [R5.md](R5.md)。R5 尚未完成实机编译和验收，R4.1 GCC 保留为回退。

---

## 核心架构与精选优化

所有源码快照与补丁均在 [sources.lock.json](sources.lock.json) 中按 Git Blob SHA-1 精确锁定，由 [prepare.py](prepare.py) 在构建前执行零 fuzz（`--fuzz=0`）预检：

- **CPU 微架构与双 CCD 调度（Ryzen 9 7945HX Zen 4 16C/32T）**：
  - `CONFIG_MZEN4=y` 启用内核原生 `-march=znver4` 代码生成；`1000 Hz` 时钟滴答 + `PREEMPT` 全抢占动态调度。
  - **EEVDF + BORE 调度器**（[sources/bore.patch](sources/bore.patch)）+ `CONFIG_SCHED_CLASS_EXT=y`（`sched_ext`）+ `CONFIG_SCHED_MC_PRIO=y`（AMD CPPC Preferred Core 优先级感知）。
  - **双 CCD L3 缓存局部性修复**（[sources/sched-cache-visited-cpus.patch](sources/sched-cache-visited-cpus.patch)，源自 `tip/sched/core` `953f9fc86e54`）：消除 `CONFIG_SCHED_CACHE=y` 在跨 CCD 负载均衡时重复扫描繁忙 LLC CPU 的缺陷。
  - **AMD 双 CCD 托管中断分组修复**（[sources/ogc-group-cpus.patch](sources/ogc-group-cpus.patch)，源自 AMD / `linux-next` `571864bc195c`）：修复 `lib/group_cpus.c` 在非对称 NUMA/CCD 拓扑下将 NVMe 等 MSI-X 队列漏分配或跨簇错配的问题。
- **内存管理（16 GiB DDR5 + Fedora `zram0`）**：
  - 禁用 `CONFIG_ZSWAP_DEFAULT_ON`（消除此前 `zswap` + Fedora `zram0` 双重 `zstd` 压缩的 CPU 与内存开销），启用 **MGLRU**（`CONFIG_LRU_GEN_ENABLED=y`）与 `TRANSPARENT_HUGEPAGE_ALWAYS=y`。
  - **le9uo v1.15 工作集保护**（[sources/mm-le9uo.patch](sources/mm-le9uo.patch)，源自 `firelzrd/le9uo` / `XanMod 7.3.8-xanmod1`）：默认 `anon_min_ratio=15`、`clean_min_ratio=15`，用于保护匿名页与干净文件页；双硬阈值在内存压力下有提前 OOM 风险，尚无实机 A/B 数据。
- **存储、LUKS 全盘加密与网络**：
  - **多队列 NVMe 默认电梯修复**（[sources/block-cachy-mq-default.patch](sources/block-cachy-mq-default.patch)）：修复 CachyOS 7.3 `block/elevator.c` 将 32 队列 NVMe 错误挂载单自旋锁 `mq-deadline` 的性能回归，恢复多队列 NVMe 无锁 `[none]` 直通，单队列设备保持 `bfq`。
  - **LUKS `dm-crypt` 内联加解密**（[sources/dm-crypt-no-workqueue.patch](sources/dm-crypt-no-workqueue.patch) + `CONFIG_CRYPTO_AES_NI_INTEL=y` 内置）：默认启用 `no_read_workqueue` / `no_write_workqueue`（提供 `force_*_workqueue` 回退挂载项），旨在减少工作队列开销；下一版本评估以原生按卷参数替代全局补丁，前提是验证根卷启动配置。
  - **TCP BBRv3**：默认启用 `CONFIG_DEFAULT_BBR3=y`（`bbr3`），实机默认 qdisc 为 `fq_codel`；内置 `CONFIG_NTSYNC=y`（无需手动配置 `modules-load.d` 即可加速 Wine/Proton 同步原语）。
- **安全边界与外置驱动兼容**：
  - 强制保留 **UEFI Secure Boot**、`CONFIG_MODULE_SIG_FORCE=y`、`CONFIG_LOCK_DOWN_KERNEL_FORCE_INTEGRITY=y`、**SELinux Enforcing**、`CONFIG_AMD_IOMMU=y`、`FS_VERITY=y` 及禁用 `SLAB_MERGE_DEFAULT`（独立硬化缓存隔离）。
  - 离线容器更新器原生支持 **NVIDIA Open（`akmod-nvidia-open`）** 与 **LenovoLegionLinux（`legion_laptop`）** 双外置模块同步编译、独立离线 MOK 签名、PKCS#7 逐模块验签，并内置 `softdep lenovo_wmi_gamezone pre: legion_laptop` 消除 WMI GameZone 抢占竞态。

---

## 历史 R3 普通 Fedora 实机修复候选

新增 AMD ACP rev 0x62 / HDA 同步睡眠恢复候选补丁，锁定原作者与来源。旧 Release 2 的实机结果不适用于 Release 3。部署检查、故障复现及验收门禁见 [FEDORA.md](FEDORA.md)。

## 快速审计与本地编译

R5 完整版请使用 [R5.md](R5.md) 的本机 PGO 工作流。下方 GCC 命令仅供回退配方或基础审计参考，不生成最终 PGO 版本。

源码与规范预检（无需容器或 root 权限）：

```bash
python3 prepare.py --topdir ./audit-gcc --profile gcc
python3 prepare.py --topdir ./audit-lto --profile thinlto
python3 -m unittest discover -s tools -p 'test_*.py' -v
```

在隔离的 Fedora 45 容器中执行完整 RPM 编译（切勿直接在 Kinoite 宿主机运行）：

```bash
podman run --rm -v "$PWD:/work:Z" -w /work registry.fedoraproject.org/fedora:45 bash -lc '
  dnf -y install git python3 rpm-build rpmdevtools dnf5-plugins cpio zstd findutils diffutils patch curl
  bash build.sh gcc /work/dist/gcc
'
```

支持的编译配置（`profile`）：
- `gcc`：默认生产候选配置（`kernel-yohaku`，GCC 16 + `-march=znver4`）。
- `thinlto`：实验性 Clang 23 + LLD ThinLTO 配置（`kernel-yohaku-lto`）。
- `thinlto-afdo-train` / `thinlto-afdo` / `thinlto-propeller-train` / `thinlto-propeller`：基于 Zen 4 `amd_lbr_v2` 硬件分支采样的 AutoFDO 与 Propeller 编译流水线（详见 [NEXT.md](NEXT.md)）。

---

## 文档索引与许可证

- [UPDATE.md](UPDATE.md)：Fedora Kinoite 原子更新、双外置驱动离线签名、回滚流程与 7945HX `tsc=directsync` 说明。
- [NEXT.md](NEXT.md)：Clang ThinLTO / AutoFDO / Propeller 编译流水线、`yohaku-pgo-collect` 采样与验收门禁。
- [EVIDENCE.md](EVIDENCE.md)：完整补丁溯源与取舍依据、6 套内核配置差异矩阵、实机基准测试数据及验证状态分级报告。
- [sources.lock.json](sources.lock.json)：上游仓库、提交哈希、原始作者与许可证锁定清单。

内核补丁保留各自上游 `GPL-2.0-only` 许可与作者署名；RPM 打包规范衍生自 CachyOS（`GPL-3.0-only`）；本仓库构建与更新工具采用 `GPL-3.0-or-later`（详见 [licenses/](licenses/)）。

## 支持范围与发布状态

本项目针对 Fedora Kinoite 45、x86_64 Zen 4、Lenovo Legion Pro 5 2023 和 NVIDIA Open 驱动环境开发。其他 CPU、发行版、显卡和设备未经验证。GCC 为默认候选，ThinLTO、AutoFDO 和 Propeller 仍为实验配置。当前更新器仅支持已安装 Yohaku 内核且满足 UPDATE.md 前置条件的系统，不能用于 Fedora 原版内核的首次自动安装。首次安装须独立准备已签名的完整内核及驱动包、保留原系统回退部署；在首次安装流程通过验收前不提供通用安装命令。

公开源码不代表正式发布。只有当前提交的 CI 完整构建通过、目标设备签名部署及重启验收完成后，才创建正式版本标签和 Release。CI 候选 RPM 为未进行用户 MOK 签名的构建产物，禁止直接当作已验收的安装包使用。性能数据与验证边界见 EVIDENCE.md。

## 个人最终优化与实机验收

历史 Release 2 个人最终候选已使用真实 LBR 样本完成 Zen 4 + ThinLTO + AutoFDO + Propeller 构建并启动。14 项实机检查中 13 项通过，内核日志检查未通过；历史记录显示 NVIDIA 翻转超时早于 PGO 构建。GCC 保留为回退。私有样本不上传公共 CI。详见 [EVIDENCE.md](EVIDENCE.md) 第 7 节及 [NEXT.md](NEXT.md) 独立补测入口。完整验收未通过前不发布正式版，不宣称相对 GCC 的性能提升。
