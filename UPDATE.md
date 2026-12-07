# Yohaku Kernel 原子更新与签名流程（Fedora Kinoite 45）

`yohaku-update` 面向已启用 Secure Boot、SELinux Enforcing、Integrity Lockdown 与本地 MOK 密钥的 Fedora Kinoite 45 主机设计，负责在无网络隔离容器中完成内核 EFI 镜像签名、`NVIDIA Open` 与 `LenovoLegionLinux`（`legion_laptop`）双外置模块编译签名，并通过单次原子 `rpm-ostree` 事务暂存升级。不会自动重启。私钥临时副本位于易失性 /run，仅供独立离线签名容器访问；正常退出后清理。

---

## 1. 上游巡检与锁文件刷新

只读检查已锁定上游标签完整性及是否存在新稳定版（CachyOS、OGC、LenovoLegionLinux、NVIDIA Open）：

```bash
python3 tools/upstream.py
```

当上游发布经审查的新版本时，在干净工作区生成并验证候选快照：

```bash
python3 tools/refresh-lock.py \
  --kernel-tag NEW_TAG \
  --packaging-commit SHA \
  --config-commit SHA \
  --patch-commit SHA
```

干跑通过并确认补丁栈零偏移后，追加 `--apply` 写入快照并提交触发 CI。

---

## 2. 安装更新工具

从已审查的仓库目录安装更新器、PGO 采样工具与基准套件至 `/usr/local`（不修改任何 OSTree 部署）：

```bash
sudo bash tools/install-updater.sh
```

前置签名密钥要求（沿用主机已注册至 MOK 的本地密钥）：
- EFI 签名密钥与证书：`/var/lib/yohaku-signing/{efi.key,efi.crt,efi.der}`
- 内核模块签名密钥与证书：`/etc/pki/akmods/private/private_key.priv`、`/etc/pki/akmods/certs/public_key.der`

---

## 3. 构建本地签名捆绑包并暂存原子部署

### 仅生成并验签本地 7-RPM 捆绑包（不修改当前或待定部署）

```bash
# GCC 生产候选包（默认包含 NVIDIA Open + LenovoLegionLinux）
sudo yohaku-update --candidate ./dist/gcc

# 或 Clang ThinLTO / AutoFDO 训练候选包
sudo yohaku-update --candidate ./dist/thinlto-afdo-train
```

可选参数：
- `--driver EPOCH:VER-REL.fc45` / `--kmod EPOCH:VER-REL.fc45`：协同升级 NVIDIA 用户态驱动与 `akmod-nvidia-open`（默认自动对齐当前已安装版本）。
- `--legion-source /path/to/LenovoLegionLinux`：指定本地 `LenovoLegionLinux` Git 仓库（默认自动检测用户目录或拉取 [sources.lock.json](sources.lock.json) 中锁定的 `68286faa1994a2d4ccc57d197cbdf497fab6b395` 提交并通过 `git archive` 提取纯净源码）。
- `--no-legion`：在非拯救者机型上省略 `kmod-legion-laptop` 构建。

### 一步完成捆绑与 `rpm-ostree` 暂存，或暂存已有捆绑包

```bash
sudo yohaku-update --candidate ./dist/gcc --stage
# 或使用上一步输出的已验证捆绑目录：
sudo yohaku-update --bundle /var/lib/yohaku-update/candidate-XXXXXX/bundle --stage
```

安全与防呆机制：
1. **编译、签名、打包隔离**：先构建无密钥的 RPM Fusion 编译镜像及独立 Fedora 签名镜像。离线编译容器只输出未签名 EFI 和固定模块文件，独立签名容器只读挂载经过检查的原始载荷与临时密钥，禁用网络、移除能力并使用只读根文件系统。最后在无私钥容器内重打包、使用公有证书验签。签名容器不执行内核或外置驱动的构建脚本。
2. **双编译栈与双模块逐一验签**：自动识别 GCC（`kernel-yohaku`）与 Clang ThinLTO/PGO（`kernel-yohaku*-lto`，自动启用 `LLVM=1`），校验 `vmlinuz` 的 `sbverify` 签名，并对 `nvidia*.ko`（5 个模块）与 `legion-laptop.ko` 逐一执行 [tools/verify-module-signature.py](tools/verify-module-signature.py) PKCS#7 证书验签。
3. **WMI 探针顺序确定性**：打包的 `kmod-legion-laptop-<kver>` 自动安装 `/usr/lib/modprobe.d/legion-laptop.conf`（`softdep lenovo_wmi_gamezone pre: legion_laptop`），防止内核内置 `lenovo_wmi_gamezone` 抢占 GameZone WMI GUID，同时自动替换旧版 `kmod-legion-laptop-yohaku`。
4. **启动空间、回退点与失败自清理**：暂存前检查 `/boot` 的剩余容量，最低要求 512 MiB，或最大现有启动载荷加 128 MiB（取较大值；此为估算）。进入训练流程时固定当前非训练内核；后续训练和普通更新使用 OSTree 原生回退部署，不重复固定历史版本。已有固定部署不会被自动删除。若暂存后包清单校验失败，自动执行 `rpm-ostree cleanup -p` 回滚待定事务。

---

## 4. AMD Ryzen 9 7945HX TSC 时钟同步参数

CachyOS 内核源码包含 `tsc=directsync` 支持（锁文件刷新时自动校验该实现未被破坏）。针对 7945HX 双 CCD 平台跨核 TSC 偏移回退至 HPET 的问题，可在实机启用：

```bash
sudo rpm-ostree kargs --append-if-missing=clocksource=tsc --append-if-missing=tsc=directsync
```

切勿使用 `tsc=nowatchdog` 或 `tsc=reliable` 掩盖时钟不稳定性。若当前部署已启用上述参数，`yohaku-update` 在暂存新部署时会强制验证该参数得到完整保留。

---

## 5. 重启后实机验收与一键回滚

手动重启进入新部署后执行验收：

```bash
uname -r
mokutil --sb-state
getenforce
cat /sys/module/module/parameters/sig_enforce
cat /sys/kernel/security/lockdown
cat /sys/block/nvme0n1/queue/scheduler          # 预期：[none]
cat /sys/module/zswap/parameters/enabled        # 预期：N
sysctl vm.anon_min_ratio vm.clean_min_ratio net.ipv4.tcp_congestion_control
modinfo -F license nvidia && modinfo -F signer nvidia && modinfo -F signer legion_laptop
nvidia-smi
python3 tools/benchmark-suite.py --repeats 5 --output ./benchmark-$(uname -r).json
```

**回滚方式**：
- 重启前取消待定部署：`sudo rpm-ostree cleanup -p`
- 重启后回退至上一固定部署：`sudo rpm-ostree rollback`（或在启动管理器中选择已 Pin 的历史部署，切勿关闭 Secure Boot）。

首次安装限制：更新器要求当前已启动 Yohaku 内核、NVIDIA Open 驱动以及已注册的本地 MOK。尚未支持从 Fedora 原版内核自动迁移。候选 RPM 必须来自经审核的本地构建或可信 CI；SHA256SUMS 仅用于完整性检查，不证明发布者身份。新三阶段签名链需在目标机器完整验收后才视为生产可用。

## NVIDIA 版本预检与旧签名包恢复

更新器在构建前及复用 bundle 时查询宿主机 RPM Fusion 定义中的精确 NVIDIA 用户态版本，实际部署前还执行完整 `rpm-ostree --dry-run`。Fedora 45 repo 配置从 `/etc/yum.repos.d`、`/etc/distro.repos.d`、`/usr/share/dnf5/repos.d` 发现，不依赖固定文件名。宿主机没有 DNF5 时使用隔离 Fedora 容器查询复制的 RPM Fusion 定义。完整依赖是否可解仍以 rpm-ostree 预演为准。

测试源是明确选择，默认不修改系统软件源。如精确版本只在 RPM Fusion testing 中提供，使用 `--configure-nvidia-testing`，只创建独立 `yohaku-nvidia-updates-testing.repo`，仅允许 NVIDIA 包并保留 GPG 校验。移除该文件即禁用这个独立源，不影响原 repo。之后其他 rpm-ostree 更新也能解析锁定的 NVIDIA 请求。不要在未换到可用稳定版本前移除唯一提供当前 NVIDIA 版本的 repo。

已完成签名但部署失败时，使用：

```bash
sudo bash tools/install-updater.sh
sudo yohaku-update --bundle /var/lib/yohaku-update/candidate-XXXX/bundle --configure-nvidia-testing --stage
```

将路径换成实际输出的 bundle。旧 bundle 仅在来源部署 checksum 未改变且全部校验通过时复用，不需要再次编译外置驱动。

### 驱动构建缓存与离线复用

升级时优先检查当前或目标内核对应的本地驱动构建镜像：Fedora 45 x86_64、精确 NVIDIA/akmod EVR、源码 SRPM、必要工具链和一致的 ZSTD 版本必须通过检查。复用时在断网容器中仅安装经过校验的新 kernel-devel RPM。无法复用才联网构建，公共依赖层位于 COPY kernel-devel.rpm 前，DNF 下载缓存保留在 root 专用的 `/var/lib/yohaku-update/driver-dnf-cache`。驱动仍按新内核重新编译，独立签名和所有原有校验不变。

若已安装精确匹配的 NVIDIA 主驱动与 CUDA RPM，则省略显式元数据刷新及远程可用性查询。对于已生成的签名 bundle，`sudo yohaku-update --bundle /var/lib/yohaku-update/candidate-.../bundle --stage --cache-only` 使用 rpm-ostree 缓存模式进行完整 dry-run 与部署。缓存不足时由 rpm-ostree 报错，不自动改为在线安装；可移除 `--cache-only` 重试。缓存模式不保证所有 rpm-ostree 版本完全不联网。签名、部署来源及待启动部署的验证均保持不变。

Fedora 45 本地未签名 kernel-devel 在断网构建容器内先验证 RPM digest，再仅对该 RPM 使用 `rpm -i --replacepkgs --nosignature`；主机及远程仓库签名策略、EFI 与驱动签名验证保持不变。已验证依赖镜像的离线安装失败时直接停止，禁止自动回退联网下载。个人 PGO 流程在 perf 已安装或候选为最终内核时自动使用缓存部署，失败时保留签名 bundle 供重试。

### 仅替换 NVIDIA 驱动（保留已启动内核）

驱动回归对照或后续正式修复版本可使用明确的 `--driver-only` 入口，必须提供当前正在运行的原始候选目录以及目标精确 EVR：

```bash
sudo yohaku-update --candidate /path/to/booted-candidate --driver-only \\
  --driver EPOCH:VER-REL.fc45 --kmod EPOCH:VER-REL.fc45 --stage
```

更新器确认当前内核版本与候选一致，核对已安装 kernel-devel 的 RPM 文件摘要，并执行 devel 完整性校验。复用现有隔离签名管线（包含临时签名内核副本，绝不将其加入驱动替换事务），不重新编译内核或 Legion。只提交 NVIDIA Open 模块及对应用户态请求，验证 pending 部署保留原内核及 Legion RPM，并继续保留 Secure Boot、SELinux 和 MOK。原部署作为回退点。构建或仓库依赖不可用时停止；失败后可用原有 `--bundle ... --stage` 复用已验证产物，无需再次构建。此入口不代表旧驱动已通过实机兼容性或安全验证。
