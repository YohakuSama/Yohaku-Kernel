# 普通 Fedora 首次安装适配（实验阶段）

当前 Yohaku Kernel 0.2.0 / Linux 7.3.8 面向 Fedora Kinoite 45。现有 `yohaku-update` 仅支持已安装 Yohaku 的 Atomic 主机，不得在普通 Fedora 上运行。此分支提供只读预检与 GCC 内核独立 EFI 签名，不提供安装入口，不宣称支持普通 Fedora。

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

保留原始构建目录。脚本检查源码锁、五个 RPM 的身份及摘要、内核安全配置和 Nouveau/AMDGPU 模块路径。独立无网络签名容器只接收 EFI 镜像和本机 EFI 密钥，打包容器不接触私钥。验证重打包 core 的 EFI 签名、依赖、脚本、文件元数据及其他 RPM 字节一致性。成功后打印 root 专用签名包目录；不安装、不修改启动项、不处理 NVIDIA 或 Legion 外置模块。独立签名与基础启动已有实机记录，但完整 NVIDIA Open 签名部署尚未完成，不得视为项目验收。
