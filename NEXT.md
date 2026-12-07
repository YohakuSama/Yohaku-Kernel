# Yohaku Next: experimental integration

Candidate only; no host installation or publication. The existing kernel-integration branch is unchanged.

## Patch admission
- CachyOS pinned 7.3.7 + OGC group_cpus patch remain the baseline. Retain Zen 4, BORE, sched_ext, Fedora Atomic support, signature enforcement and integrity lockdown.
- XanMod 7.3 advertises le9uo. The locked CachyOS mm/vmscan.c, mm/Kconfig and VM sysctl documentation do not establish that the same implementation is present. The firelzrd standalone repository currently lists up to 7.1-rc1 base patches. Compare exact 7.3.7 XanMod source, extract the isolated commit, preserve license and provenance, require zero-fuzz apply against the prepared CachyOS+OGC tree, and run memory pressure/OOM/cgroup tests. No le9uo code imported in this revision.
- linux-zen/Liquorix/TkG/Nobara: compare by subsystem; no second scheduler or bulk patch stack. Keep existing NTSYNC, MGLRU, BBRv3.
- Fedora: test Atomic install/rollback and signed external modules; no wholesale patch stack transplant.
- Linux-next/AMD: review AMD P-State, CPPC, PMC, Lenovo WMI and suspend/resume backports individually for identified hardware issues. Never merge linux-next wholesale.
- sched_ext: test scx_cake/scx_rusty/scx_bpfland in userspace, one at a time, when supported by the exact kernel/userspace versions. No forced default change.
- Preserve mitigations, IOMMU isolation, clocksource watchdog, lockdown and signed NVIDIA Open modules.

## Compiler experiments
Existing builds remain unchanged:
    bash build.sh gcc ./out-gcc
    bash build.sh thinlto ./out-lto

In a disposable Fedora 45 build environment, with a fresh output directory for each experiment:
    bash build.sh thinlto-afdo-train ./out-afdo-train
    bash build.sh thinlto-afdo ./out-afdo /absolute/path/kernel.afdo
    bash build.sh thinlto-propeller-train ./out-prop-train /absolute/path/kernel.afdo
    bash build.sh thinlto-propeller ./out-prop /absolute/path/kernel.afdo /absolute/path/kernel-prop

The final Propeller command requires kernel-prop_cc_profile.txt and kernel-prop_ld_profile.txt. Each PGO stage has a distinct RPM and kernel release identity. Profile-consuming builds also include a digest of the source lock and exact input files in the release; rebuilding with different training data cannot silently retain the same kernel release. Use a new RPM release when rebuilding training candidates with materially different toolchains or configuration. Training builds enable compiler instrumentation/metadata only; they are not optimized without representative samples. All builds require empty output directories. Profile-consuming builds reject absent or empty inputs, freeze staged inputs, check the AutoFDO format with llvm-profdata, and record SHA-256 hashes. The manifest is checked again after source preparation. These checks establish file identity, not representative workload quality or a match between the original perf capture and training binary. Keep inputs private; do not distribute profile-containing SRPMs. Unset CCACHE_DIR for profile-consuming builds. Exact unstripped vmlinux is compressed and saved separately with build ID, RPM kernel release, profile input metadata, verified config, toolchain versions and hashes. Never mix a perf capture and vmlinux from different builds.

Official instructions:
- https://docs.kernel.org/dev-tools/autofdo.html
- https://docs.kernel.org/dev-tools/propeller.html

On the Lenovo host, verify amd_lbr_v2 in /proc/cpuinfo and perf event availability. Boot the matching locally signed training image with matching signed NVIDIA Open and Legion modules. Verify runtime kernel release and vmlinux build ID against perf buildid-list. Sample ordinary desktop, compile and game workloads; use matching vmlinux and official conversion tooling. If sampling is unavailable under existing security policies, stop and report it; do not weaken protections.

## Acceptance
Compare stock Fedora, existing GCC Yohaku, ThinLTO, AFDO, and Propeller independently under the same BIOS/AC power profile, display, GPU driver, game settings and workload. Repeat at least 5 runs; compare median, variability, 1% low frame rate, frame-time p95/p99, build time, idle power, memory pressure and thermals. Test battery, suspend/resume, network, external display, boot/rollback, and signed module loading. Reject boot/security regressions, crashes, sustained thermal regressions or repeatable performance deterioration. Do not claim gains before measurements.

CI checks generated recipes and builds an experimental AutoFDO training candidate on this branch. Profile generation, real-machine validation and further patch integration require the target machine and verified upstream source. The existing production updater accepts only the original GCC package set; experimental packages require a separately reviewed signed installation and rollback procedure. No automatic deployment.
