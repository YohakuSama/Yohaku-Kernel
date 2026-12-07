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
4. **自动固定回退点与失败自清理**：暂存前自动执行 `ostree admin pin 0` 固定当前已知良好部署；若暂存后包清单校验失败，自动执行 `rpm-ostree cleanup -p` 回滚待定事务。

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
