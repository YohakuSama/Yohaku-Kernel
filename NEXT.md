# Yohaku Kernel 实验性编译优化流水线（ThinLTO / AutoFDO / Propeller）

除GCC 16（`gcc`）回退配置外，本仓库提供实验性基于 **Clang 23 + LLD ThinLTO** 以及利用 Ryzen 9 7945HX（Zen 4 `amd_lbr_v2`）硬件分支采样数据的 **AutoFDO** 与 **Propeller** 多阶段反馈导向优化（PGO）。

---

## 1. 六种编译配置与版本隔离机制

每套配置均拥有独立的 RPM 包名与 `uname -r` 后缀。训练与中间配置使用 `.pgo<id>` 绑定采样身份；最终个人内核使用简短的 `.yohaku.pgo`，完整输入 SHA-256、16 位标识和 ELF Build ID 保存在构建记录。不同最终构建必须提高数字 RPM release，避免复用同一发行号：

| 配置名称（`profile`） | RPM 包前缀 | 生成内核版本示例（`uname -r`） | 用途 |
| :--- | :--- | :--- | :--- |
| `gcc` | `kernel-yohaku` | `7.3.8-2.yohaku.fc45.x86_64` | 默认生产候选配置（GCC 16 + `-march=znver4`） |
| `thinlto` | `kernel-yohaku-lto` | `7.3.8-2.yohaku.lto.fc45.x86_64` | Clang 23 + LLD 全内核 ThinLTO |
| `thinlto-afdo-train` | `kernel-yohaku-afdo-train-lto` | `7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64` | AutoFDO 硬件采样训练内核（附带 `pgo-vmlinux.zst`） |
| `thinlto-afdo` | `kernel-yohaku-afdo-lto` | `7.3.8-2.yohaku.lto.afdo.pgo<16hex>.fc45.x86_64` | 注入 `.afdo` 采样数据的 ThinLTO + AutoFDO 优化内核 |
| `thinlto-propeller-train` | `kernel-yohaku-propeller-train-lto` | `7.3.8-2.yohaku.lto.prop.train.pgo<16hex>.fc45.x86_64` | 在 AutoFDO 基础上启用基本块节的 Propeller 采样训练内核 |
| `thinlto-propeller` | `kernel-yohaku-propeller-lto` | `7.3.8-2.yohaku.pgo.fc45.x86_64` | 同时注入 AutoFDO + Propeller CC/LD 布局配置的最终内核 |

隐私与可复现保障：
- 消费 Profile 的配置在 RPM Spec 中声明 `NoSource: 90`（及 `91`、`92`），生成 `.nosrc.rpm`，并由 [build.sh](build.sh) 通过 `rpm2cpio | cpio -t` 强制校验私有采样文件绝不混入源码包载荷。
- 消费 Profile 的构建强制要求清空 `CCACHE_DIR`，并在开编前使用 `llvm-profdata show --sample` 校验 `.afdo` 格式有效性。

---

## 2. 实机硬件采样与转换闭环（`yohaku-pgo-collect`）

### 个人定制内核的一体化流程（推荐）

仅适用于当前 7945HX + RTX 4060 + Fedora Kinoite 45，并保留现有安全策略和 GCC 回退部署。不再为个人验收单独启动 ThinLTO 与 AutoFDO-only 内核。使用真实硬件样本完成最终 ThinLTO + AutoFDO + Propeller 的编译。

在已审核的仓库根目录以桌面用户执行：

```bash
python3 tools/personal-pgo.py --configure-nvidia-testing --suspend
```

每次命令完成并打印待启动内核后，手动重启，再执行同一条命令。顺序为 AutoFDO 训练内核、Propeller 训练内核、最终优化内核，正常情况下共三次重启。最终内核启动后，脚本只执行一次完整功能验收（含 S3 睡眠/唤醒、实际网络传输及电池/AC 切换交互）。不要求下载游戏。

脚本保存冻结的构建镜像 ID、内核精确源码镜像、构建产物、签名包路径、采样文件及其哈希溯源记录于 `dist/personal-pgo/`，此目录不得提交。转换镜像从固定的 Google LLVM Propeller 提交构建，网络依赖下载先于私有样本挂载；内核编译与采样转换均禁用网络。已有训练 RPM 只有在校验值、源锁、输入及编译器包版本一致时复用。未安装 perf 时，训练部署将与内核一起安装它，避免额外重启。

`--configure-nvidia-testing` 是明确授权添加仅限 NVIDIA 软件包的 GPG 校验测试源，不覆盖原有 repo。正常稳定源满足版本要求时可省略此选项。错误停止在当前阶段，不自动重启；有效的签名包和采样不被覆盖。若构建中断，保留不完整目录供诊断，移动该目录后继续。不要删除上一轮有效训练产物或清理已锁定的 Podman 镜像。

最终报告：`dist/personal-pgo/<source-lock-id>/acceptance.json`、`acceptance.md` 和 `benchmark.json`。只有 PASS 表示所列功能检查全部通过；REVIEW 与 FAIL 均需处理，单次合成测试不证明相对 GCC 的性能提升，也不代表真实游戏帧率或长期稳定性。

### 步骤一：检查宿主机硬件 LBR 能力（手工流程）

```bash
python3 tools/pgo-collect.py check-host
```

Ryzen 9 7945HX 具备 `amd_lbr_v2` 硬件特性（默认使用 `RETIRED_TAKEN_BRANCH_INSTRUCTIONS:k` / `ex_ret_brn_tkn:k` 质数采样周期 `500009`）。

### 步骤二：签名部署并启动 `thinlto-afdo-train` 训练内核

```bash
sudo yohaku-update --candidate ./dist/thinlto-afdo-train --stage
# 重启进入 7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64
```

### 步骤三：在混合负载（桌面交互 + 编译 + 合成渲染）下采集 LBR 样本并生成 `.afdo`

`pgo-collect.py` 会自动比对当前运行 `uname -r`、`PGO-SHA256SUMS` 与 `perf buildid-list` 中的内核 Build ID，防止错配二进制与样本：

```bash
sudo python3 tools/pgo-collect.py record \
  --train-dir ./dist/thinlto-afdo-train \
  --output ./profiles/mixed.perf.data \
  -- python3 tools/benchmark-suite.py --repeats 5

python3 tools/pgo-collect.py convert-afdo \
  --train-dir ./dist/thinlto-afdo-train \
  --perf-data ./profiles/mixed.perf.data \
  --output ./profiles/yohaku.afdo
```

### 步骤四：在隔离 Fedora 45 容器中编译 `thinlto-afdo` 优化内核并实机对比

```bash
podman run --rm --network=none \
  -e YOHAKU_GIT_MIRROR=/mirror -e YOHAKU_SKIP_DISTRO_SYNC=1 -e YOHAKU_SKIP_BUILDDEP=1 \
  -v "$PWD:/work:Z" -v /path/to/mirror:/mirror:ro,Z -w /work \
  localhost/yohaku-builder:fc45 \
  bash build.sh thinlto-afdo /work/dist/thinlto-afdo /work/profiles/yohaku.afdo
```

如需进一步叠加 Propeller 基本块重排，按相同闭环依次执行 `thinlto-propeller-train` -> `pgo-collect.py convert-propeller` -> `thinlto-propeller`。

---

## 3. 晋升生产门禁

若需要证明相对性能提升，实验配置必须与同一版本 GCC 候选包及固定的 Fedora 原版回退部署在相同电源模式（AC `performance`）、相同显卡驱动与相同工作负载下执行至少 5 轮 [tools/benchmark-suite.py](tools/benchmark-suite.py) 与实际游戏帧时间测试：
- 不得出现启动异常、模块验签失败、S3 睡眠唤醒回退或持续温控恶化；
- 只有在帧时间 `1% low` / `p99`、调度延迟或构建吞吐取得可复现净收益时，方可将对应 PGO 配置纳入日常主力部署。

### 工具链构建失败诊断

镜像编译输出保存在 `dist/personal-pgo/<source-lock-id>/builder-build.log` 或 `converter-build.log`，即使构建失败也不会随临时目录删除。Propeller 编译限定两个并发任务，链接和 TableGen 各限制为一个；独立 ccache 缓存复用成功编译的对象。保留原有构建目录和镜像，不执行全局 Podman 清理。遇到 `ninja: build stopped` 时，以日志中首个 `FAILED:`、`error:` 或内存/空间错误为准，而非最后一行退出状态。CI 使用显式 Containerfile 路径并保存失败日志。

### 使用 CI 已验收的转换器（避免在笔记本重复编译 LLVM）

先查看 `.github/workflows/pgo-prebuilt.yml` 的指定 main 分支运行。此任务必须完成真实上游 LBR fixture 的 golden 对比与 module-name 转换后才上传镜像。运行成功后，在本地同步相同源码版本并执行 `python3 scripts/import-pgo-converter.py --run <实际成功的运行 ID>`。导入器要求 GitHub CLI、zstd 和 rootless Podman，核对工作流身份、提交历史、源码锁定、容器配方及归档 SHA-256 和镜像 ID；离线检查工具后才写入现有流程的 converter.image。不会覆盖不同的已冻结转换器。之后正常执行 personal-pgo.py，即复用已导入镜像。公共 fixture 只验证转换器功能，不代替真实内核 LBR 采样。若 CI 失败或未完成，导入器停止，不会自动回退到本机重新编译。

### perf 样本 Build ID 校验

采样前先从运行内核的 sysfs Build ID 与训练 ELF 清单进行严格匹配。新版 perf 显式启用传统 Build ID 表（`--no-buildid-mmap --no-no-buildid --buildid-all`），`-N` 只禁止缓存更新。先执行约 6 秒的单线程 syscall 短采样，验证内核 Build ID 和真实 LBR 分支，再执行完整训练。短采样不作为训练数据。任何采样失败均保留私有 `.perf-probe-*` 或 `.perf-record-*` 目录，拒绝发布未通过校验的文件。保持 Secure Boot、SELinux 与 lockdown 不变。

### 从失败的内核 RPM 编译继续

在原镜像、原训练数据与已经执行过 `%prep` 的构建目录均保留时，显式执行 `python3 tools/personal-pgo.py --configure-nvidia-testing --suspend --resume-build`。脚本对照重新生成的 spec、锁定源码清单、私有配置输入、已准备的内核配置和编译器版本，验证通过才使用 RPM 正常 `-ba --noprep` 续编译；不会跳过打包与验收，也不会删除失败目录。续编译与新编译默认均使用12个并发任务，可通过 `--jobs N` 调整；并发设置不改变优化配置、RPM 版本或训练数据。每次保存独立的 `<profile>-build-<timestamp>.log`。存在 RPM 或完整性清单时拒绝续编译，以免覆盖既有成果。若真实编译错误仍存在，应根据日志首个错误修复，不重复盲目尝试。

### 修正 Propeller 训练版本名

Linux UTS_RELEASE 上限为 64 字节。旧 `7.3.8-2.yohaku.lto.propeller.train.pgo<16hex>.fc45.x86_64` 实际为 66 字节；改用 `.lto.prop.train.pgo<16hex>` 后为 61 字节。旧最终 `.lto.propeller.pgo<16hex>` 为 60 字节；新最终版本使用 `.yohaku.pgo`，旧版继续兼容。RPM 包族名、16 位 profile identity、内核源码锁与优化选项均保持不变。`--resume-build` 仅在原 spec 与新 spec 除该 Release 字段之外完全一致时，备份旧 spec 并迁移该字段；之后依照 Kbuild 依赖正常更新版本头并继续编译。全部六种配方均在生成和实际 RPM 展开阶段检查 64 字节限制，拒绝未来超长版本名。

### 实时构建进度

个人工作流每30秒显示构建阶段、已用时间、日志最近活动和已发现的目标数量。若本地仍保留同源码锁、相近内核配置的成功构建树，则按 Kbuild 对象覆盖率估算当前编译子阶段进度及剩余时间；此值不包含链接、RPM 打包或部署时间，旧对象也存在重新编译的情况。缺少参照时只显示实测计数，不伪造百分比。另一个终端执行 `python3 tools/build_progress.py --root "$PWD"` 即可查看现有构建日志，不会修改构建状态。Ctrl+C 只停止监控。

最终版本缩短仅适用于未来新构建，不改写现有已签名内核、构建记录或验收报告，不自动重新编译。保留原 RPM 包族及全部优化配置。旧版本命名仍可识别、验收和回滚；短版本的验收另核对运行内核 ELF Build ID。

### 独立补测（不重复 PGO 训练、混合负载或睡眠验收）

在已经完成完整验收的最终内核上，使用已验证候选目录：

```bash
python3 tools/release-check.py --expected "$(uname -r)" \\
  --candidate /path/to/final-candidate --output /path/to/new/supplemental.json --supplemental
```

独立报告包含内存回收策略与 PSI 快照、LUKS 当前生效标志与宿主 crypttab 选项、一次实际 IPv4 解析和 HTTPS 数据传输及路由设备、蓝牙控制器、实际电池放电及恢复 AC，以及完整内核异常检查。按提示拔下并接回电源；不修改任何电源模式。快照不代表内存压力 A/B 验证，路由查询不代表全量 TUN 流量测试，crypttab 选项存在不代表 initramfs 已同步。原 `acceptance.json` 不覆盖、不自动晋升为 PASS。完整验收缓存仅复用相同内核及相同 OSTree 部署身份的 PASS，避免驱动或启动部署变更后误用历史结果。
