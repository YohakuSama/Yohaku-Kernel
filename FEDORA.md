# 普通 Fedora 首次安装适配（实验阶段）

当前 Yohaku Kernel 0.2.0 / Linux 7.3.8 面向 Fedora Kinoite 45。现有 `yohaku-update` 仅支持已安装 Yohaku 的 Atomic 主机，不得在普通 Fedora 上运行。此分支提供只读预检、GCC 内核独立 EFI 签名与已安装目标内核的引导镜像检查/修复，不提供完整安装入口，不宣称支持普通 Fedora。

## 强制显卡驱动策略

本项目仅允许 NVIDIA 官方 Open Kernel Modules 驱动 NVIDIA GPU。禁止使用 Nouveau 或闭源 NVIDIA 内核模块作为项目运行、验收或缺包时的替代方案。若无法取得与用户态驱动同版本且与目标内核匹配的 Open 模块，停止 Yohaku 部署与试启动，保留原版 Fedora 回退启动项。独立 EFI 签名只生成中间产物，不构成可部署的完整驱动包。

首次实机曾使用 Nouveau 完成基础内核启动与 TSC 排查，此路径违反项目驱动策略，记录仅作为故障排查证据，不计入项目验收，不得继续采用。

## 阶段 1：原版系统基线

在已审查的仓库目录，以普通用户运行：

```bash
python3 tools/fedora-preflight.py
python3 -m unittest discover -s tools -p 'test_fedora_preflight.py' -v
```

预检不使用 sudo，不联网，不安装软件，不改变引导项、密钥或内核。输出 Fedora 版本、CPU/GPU、原版内核及启动项、空间、安全状态、现有 MOK 注册状态和相关 RPM 版本。权限不足或工具缺失时保留未知状态，不把未知视为通过。输出不包含密钥、完整引导命令行、主机名或设备序列号。即使 preliminary_blockers 为空，也不代表安装已通过验收。512 MiB 只是最低空间筛查，实际还需根据候选载荷计算。

## 后续适配门禁

1. 确认目标 Fedora 版本、架构、硬件和 NVIDIA 驱动分支，不假设用户已经安装本项目。首次选择 GCC 候选，PGO 保留为后续实测选项。
2. 审计 RPM Provides/Requires/Conflicts、安装脚本和 kernel-install 行为，验证可与原版 kernel-core 及其模块同时存在。确认候选内核和 NVIDIA Open 外置模块版本、签名和信任链；沿用隔离签名流程，保持 Secure Boot 和 SELinux Enforcing。签名 Open 模块未就绪时不得安装或启动 Yohaku；仅在目标内核的 Open 模块已准备好且 initramfs 验证通过后，为目标启动项禁用 Nouveau，保持原版回退项不变。
3. 设计独立 DNF 事务：先在可丢弃 Fedora 虚拟机验证依赖解析、安装和卸载脚本。禁止删除或替换原版内核、禁止自动更换默认启动项、禁止自动重启。若无法保持原版默认引导或无法确认 DNF 不清除回退内核，停止安装。
4. 在目标设备验证候选内核启动、initramfs、根卷解密（如适用）、签名外置模块和显卡功能。验收 NVIDIA GPU 绑定 nvidia，模块许可证为 Dual MIT/GPL，版本与用户态一致，签名通过，nouveau 未加载；任一条件不满足即拒绝验收。先保留原版默认启动项，以手动选择的方式试启动；验证原版内核仍可启动，再考虑切换默认。
5. 基于原版与候选内核分别记录 NVIDIA、蓝牙及 crun 状态，不沿用 Kinoite 的历史问题作为普通 Fedora 的结论。

回退流程和实际 DNF 事务尚未实现或测试。不要使用旧 Atomic 安装命令，也不要直接安装未验签的 CI RPM。

## 阶段 2：独立 EFI 签名（仅中间产物）

仅供 Fedora 45 x86_64 GCC 候选的中间 EFI 签名与封装验证。禁止将此内核独立包作为首次安装或试启动方案。已注册本地 EFI MOK 后，在审查过的仓库根目录运行：

```bash
sudo python3 tools/fedora-sign.py --candidate dist/gcc
```

保留原始构建目录。脚本检查源码锁、五个 RPM 的身份及摘要、内核安全配置和 Nouveau/AMDGPU 模块路径。独立无网络签名容器只接收 EFI 镜像和本机 EFI 密钥，打包容器不接触私钥。验证重打包 core 的 EFI 签名、依赖、脚本、文件元数据及其他 RPM 字节一致性。成功后打印 root 专用签名包目录；不安装、不修改启动项、不处理 NVIDIA 或 Legion 外置模块。Release 2 后续实机已通过本地 EFI 签名、NVIDIA Open 五个模块逐个验签及启动；该签名工具自身仍只生成中间产物，完整自动化安装与 Release 3 验收尚未完成。

## 阶段 3：2026-12-09 普通 Fedora 实机故障记录与 Release 3 候选

设备：Lenovo Legion Pro 5 2023，7945HX，RTX 4060，AMD ACP 1022:15e2 rev 62 与 HDA 1022:15e3，MT7922。Fedora 原版 7.3.8-300 与 Yohaku GCC 7.3.8-2 均在 Secure Boot、SELinux Enforcing、NVIDIA 官方 Open 620.85.02 环境下启动。早期 Nouveau 启动不计验收。

- TSC：原版与未带 directsync 的 Yohaku 均因跨 CPU TSC warp 回退 HPET；Release 2 加入 tsc=directsync 后自动选择 TSC，Deep S3 后仍保留。不得添加 tsc=reliable、强制 clocksource 或关闭 watchdog。新候选仅在已测试 Lenovo 7945HX 配置上按目标启动项显式启用 directsync。
- AMD HDA：原版 Deep S3 两次均无 CORB 超时；Yohaku 默认 PCI 电源策略四次复现，包括 HPET、1 秒省电延迟测试。保持单个 HDA 设备 active 或临时全局 pm_async=0 各一次未复现；所有临时参数均恢复。Release 3 引入 Diogo Sousa 的上游审查中候选补丁，只对 ACP rev 0x62 及对应 HDA 串行化系统睡眠/恢复。不得永久关闭全局异步或运行时省电。需验证两个设备的 quirk 日志、默认 pm_async=1、power/control=auto、TSC、Deep S3 连续至少五轮、实际扬声器播放及麦克风录音，另测 s2idle。旧候选 s2idle 曾丢失 PipeWire 输入/输出，重启用户音频服务后恢复。
- MT7922：原版与 Yohaku 均复现 00020007 HIF_CTRL 超时及 -110，固件重新加载后 Wi-Fi 可重连。禁用单设备 D3cold、全局同步未消除超时。上游相同固件报告：https://lore.kernel.org/linux-mediatek/CAOjjH0397TDVqnOgwXdFg5LjvSQ3t_19Q-GjY4d9%2B-dXx-1JdA%40mail.gmail.com/ 。上游候选仅排队 reset 并返回成功；当前锁定源码已经在失败时调用 mt792x_reset，故不引入掩盖错误的修改。根因未解决，需验证固件握手、实际网络通信及蓝牙，不能标记通过。
- AMD DMCUB 启动诊断、历史 ACPI BIOS AE_NOT_FOUND、nvidia-settings 用户级自启动失败：继续采集完整日志；尚无确定修复。TDX unsupported 在 AMD 平台不构成需要修复的功能缺失。当前未复现历史 NVIDIA Flip 超时或 crun 警告，仍需真实负载和蓝牙测试。
- 普通 Fedora 安装：曾因 zstd/动态库不匹配导致 dracut 失败，后经针对性 distro-sync 修复；原版 7.3.8 缺 kernel-modules 与 kernel-modules-extra 导致无线和声音丢失。补全模块后 DNF %posttrans 又覆盖已验证 initramfs。预检增加 zstd 实际压缩/解压检测及原版完整 RPM 集检查，修正 mokutil 已注册返回 1 的处理。
- RPM Fusion 此次提供双模式 akmod-nvidia 而非独立 akmod-nvidia-open。经审核的本机配置 /etc/rpm/macros.yohaku-nvidia-open 内容为 %_with_kmod_nvidia_open 1；必须检查实际构建许可证 Dual MIT/GPL、模块与用户态版本一致、五个 NVIDIA 模块逐个验证 akmods MOK 证书。宏值不等于构建结果。不得将已签名 EFI 单独包视为可部署包。

### 已安装目标内核的引导检查与恢复

适用于本机 Fedora 45 x86_64 LUKS/Btrfs GCC/原版内核；需已安装目标内核完整 RPM、已签名 NVIDIA Open 模块及引导项。Yohaku 检查需要 sbverify（sbsigntools）、本地 EFI 与 akmods MOK 证书。默认只读检查；不安装、不重启、不切换默认引导。任何检查失败停止试启动。以下对新 Release 3 的示例须等到完整签名部署后执行：

```bash
sudo python3 tools/fedora-boot.py --kernel 7.3.8-3.yohaku.fc45.x86_64 --directsync
sudo python3 tools/fedora-boot.py --kernel 7.3.8-3.yohaku.fc45.x86_64 --directsync --repair
```

--repair 显式重建一个目标 initramfs，验证四个 NVIDIA 模块路径、排除 Nouveau 并检查 crypt/btrfs，随后添加必要的目标启动参数并保留已有黑名单其他项。运行前保留可启动旧版；不写全局 dracut 配置。DNF/akmods 再次改动 initramfs 后必须重新检查，必要时重新生成。若缺 BLS 引导项、RPM 或签名模块，本工具拒绝操作，需先完成对应阶段。脚本通过不代表已经启动或完成整机验收。正式自动安装事务、持久化按内核 dracut 钩子及实机验收尚待验证。

### Release 3 验收

保持原版默认引导与 Release 2 回退。采用独立空构建目录，先进行 prepare.py、单元测试、完整零 fuzz 源码检查及 GCC RPM 构建，再按已审核流程独立签名；确认 DNF 不移除任何内核、宿主 zstd 通过、目标 Open 模块准确签名并核验引导。通过冷启动、休眠唤醒、真实音频/蓝牙/无线/显卡负载及日志验收前，不发布正式 Release。Release 2 的实机结果不继承为 Release 3 的通过记录。

### MT7922 固件更新验证（待实机）

2026-12-09 核对官方来源：当前实机 WM 固件 20260724143402。联发科 2026-10-30 公布 20261027203227，2026-12-04 的 linux-firmware 提交 24ee4a7789793c2d3ff0ccd812d3e205ce11df6e 更新 WM 固件至 20261202143312。上游提交没有说明修复 HIF_CTRL 恢复超时，不得提前标记解决。Fedora 45 官方稳定仓库公开版本 mt7xxx-firmware 为 20261124-1.fc45；先核对已安装 RPM、实际固件字符串与 initramfs 中的固件，再预览仅官方 Fedora 仓库的更新事务。注意 linux-firmware-whence 精确版本依赖，若牵连不相关软件包或移除回退内核，停止。不要手工覆盖 /usr/lib/firmware 中 RPM 管理的文件。更新后按目标内核重新验证引导镜像，重启核对 WM Build Time，保留同内核 A/B 结果。12 月固件尚未确认进入 Fedora 仓库。

来源：
- https://kernel.googlesource.com/pub/scm/linux/kernel/git/firmware/linux-firmware/+/24ee4a7789793c2d3ff0ccd812d3e205ce11df6e
- https://lists.openwall.net/linux-kernel/2026/10/30/102
- https://packages.fedoraproject.org/pkgs/linux-firmware/mt7xxx-firmware/

实机更新结果（2026-12-09 20:35–20:37）：23 个官方 Fedora 固件包统一升级至 20261124-1.fc45，重新生成 Release 2 引导镜像后成功启动；MT7922 实际加载 WM Build Time 20261027203227，TSC 正常。Deep S3 唤醒仍出现 HIF_CTRL 00020007 超时、-110，固件重新加载后 Wi-Fi 已连接；CORB 仍出现。AMD DMCUB 与 ACPI AE_NOT_FOUND 在启动时仍出现。新版固件未消除上述异常。nvidia-settings 620.85.02 的 Wayland 会话自启动执行 -l 返回 1，手动执行 --load-config-only 同样返回 1 且无输出；进一步确认用户配置与 NV-CONTROL 支持，不将其判作内核驱动失败。

构建记录：Release 3 首次 CI 源码审计与更新工具检查通过，但 GNU patch --fuzz=0 拒绝了新增补丁的不对称上下文。修正为前后各三行、保持新增 C 代码不变，并重新锁定补丁 blob。完整构建及实机仍未通过，不得绕过零 fuzz 检查。


## 2026-12-10 R3 hardware update and R4 candidate

R3 GCC CI and local signed installation/boot succeeded. Five Deep S3 cycles showed no CORB timeout, and actual audio works. MT7922 timeout persists; DMCUB and ACPI remain open. R3 is a testing pre-release, not a stable release. See [R4.md](R4.md) for the current evidence and isolated candidate scope. The devel-matched metapackage was legitimately upgraded by DNF; the older kernel runtime payload and devel files remain. Do not confuse the metapackage with a required fallback boot file.
