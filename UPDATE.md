# Yohaku kernel update workflow (experimental)

The currently booted 7.3.7-1.yohaku.fc45.x86_64 / NVIDIA Open 620.73.04 configuration passed real Secure Boot, module loading and short CPU/GPU performance checks. The new updater is a separate candidate: passing the previous boot test is not a test of this updater. No automatic reboot, signing-key upload, or unattended kernel installation.

## 1. Upstream discovery and source review

From the kernel-integration checkout:
    python3 tools/upstream.py

Checks stable upstream tags, compares exact pinned commits, rejects retagging and reports newer tags. NVIDIA's upstream tag is not evidence that Fedora packages are available. GitHub scheduled workflows run on the default branch, so no cron is added to the profile branch.

Generate a proposed update from exact reviewed commits:
    python3 tools/refresh-lock.py --kernel-tag NEW_TAG --packaging-commit SHA --config-commit SHA --patch-commit SHA

Optional --ogc-tag and --ogc-base-commit select a reviewed new OGC patch. If the upstream preimage changed, the patch was already integrated, or a shared file diverged, stop and review rather than overwrite a kernel file. Repeat with --apply to write the audited snapshots in a clean checkout; inspect git diff and commit. Both compiler profiles are audited; changes to kernel sources/config/build trigger GitHub Actions. The Fedora 45 GCC build is the supported candidate. ThinLTO remains build-only.

## 2. Obtain a candidate

Use a trusted, reviewed commit's successful GitHub Actions kernel-candidate-gcc artifact, or build that exact commit locally using build.sh in the documented Fedora 45 container. Extract it into a directory containing RPMS/ and SHA256SUMS. Artifact checksum files can contain absolute CI paths; the updater checks only explicitly selected RPM names. CI outputs are not signed production releases; checksums establish integrity, not provenance. Review the source and workflow commit before using a candidate.

## 3. Install the local updater (once, from a reviewed checkout)

    sudo bash tools/install-updater.sh

This only copies tools into /usr/local; it does not change the Atomic deployment. Reinstall after reviewing updater changes.

Prepare a signed bundle, without changing the deployment:
    sudo yohaku-update --candidate /path/to/out

Optionally stage in the same invocation:
    sudo yohaku-update --candidate /path/to/out --stage

Or stage a previously prepared bundle, using the path printed by the command:
    sudo yohaku-update --bundle /var/lib/yohaku-update/candidate-XXXX/bundle --stage

The default NVIDIA RPM EVR is the installed driver. For a reviewed coordinated kernel + driver upgrade, pass --driver EPOCH:VERSION-RELEASE.fc45 and, if the akmod release differs, --kmod EPOCH:VERSION-RELEASE.fc45. Both must have the same epoch and NVIDIA version. The exact RPMs must be available in the Fedora/RPM Fusion repositories. Driver-only updates, LTO installations, initial installation on stock Fedora, other Fedora releases, and arbitrary hardware are not supported by this first updater. A missing package or changed upstream packaging stops the operation.

The dependency image is built without keys. In an offline disposable container the updater signs the EFI image with the existing enrolled key, builds the exact NVIDIA Open source RPM with the existing enrolled akmods key, and checks configuration, module licenses, vermagic, cryptographic module signatures against the exact public certificate, RPM identities, payloads and dependency metadata. It supplies the compatibility Provide only when the installed RPM Fusion dependency relationship explicitly requires it. The original unverified module RPM is saved separately on build completion.

The updater checks the booted deployment, Secure Boot, module enforcement, Integrity lockdown, SELinux, enrolled MOKs and existing Nouveau/DRM boot parameters. It refuses a downgrade or an existing pending deployment. The old deployment is pinned. The previous local kernel RPMs and module are removed and their replacements installed in a single rpm-ostree transaction, preserving unrelated requests and base removals. The pending package list is checked, and a failed pending verification discards that pending deployment. No reboot is performed. Inspect rpm-ostree status before rebooting. Keep the pinned Fedora fallback and a known-good Yohaku deployment.

State and generated bundles are root-owned under /var/lib/yohaku-update. Temporary private key copies are deleted on exit; original keys and enrolled certificates are never replaced. Do not publish local keys or private signing material. The NVIDIA source build and Fedora runtime driver availability remain external dependencies.

## AMD TSC workaround (Lenovo Ryzen 9 7945HX)

The pinned CachyOS kernel already implements tsc=directsync, which attempts to synchronize TSC by direct MSR writes when IA32_TSC_ADJUST is unavailable. This is not a replacement for the clocksource stability watchdog. The previously tested machine-local workaround for TSC warp and fallback to HPET is:

    sudo rpm-ostree kargs --append-if-missing=clocksource=tsc --append-if-missing=tsc=directsync

Review current kernel arguments with rpm-ostree kargs first. If another clocksource or conflicting TSC parameter is set, resolve the conflict before applying. Reboot once when convenient, then verify:

    cat /sys/devices/system/clocksource/clocksource0/current_clocksource
    cat /sys/devices/system/clocksource/clocksource0/available_clocksource
    sudo journalctl -k -b --no-pager | grep -Ei 'TSC|clocksource'

Expect tsc without instability or HPET fallback. Repeat after suspend/resume. Do not use tsc=reliable or tsc=nowatchdog to hide instability. Do not apply the workaround globally to unrelated hardware. If it fails, use the prior pinned deployment; remove the two arguments with rpm-ostree kargs --delete-if-present=clocksource=tsc --delete-if-present=tsc=directsync.

Future lock refreshes verify that the directsync source path is retained. The updater checks that a pending deployment preserves the workaround if it was enabled in the booted deployment. The workaround still needs validation on the current Yohaku/Fedora boot.

## 4. Reboot and validate

    uname -r
    mokutil --sb-state
    modinfo -F license nvidia
    modinfo -F signer nvidia
    nvidia-smi
    getenforce
    cat /sys/module/module/parameters/sig_enforce
    cat /sys/kernel/security/lockdown
    systemctl --failed

Verify Wayland, Vulkan, suspend/resume, LUKS, thermals and performance before considering the candidate good. If boot fails, select the pinned known-good deployment in GRUB. Do not disable Secure Boot. If a pending deployment has not been booted and you want to cancel it, use sudo rpm-ostree cleanup -p. Do not remove pinned deployments automatically.

Normal Fedora package updates remain separate: sudo rpm-ostree upgrade. Review its pending package list and avoid rebooting into an incompatible driver/kernel combination. It does not replace locally layered Yohaku RPMs.

## Status

The prior manually composed kernel has booted successfully. The automatic updater is experimental until a new version has been prepared, staged, booted and rolled back on the actual Kinoite host. Release publication remains a separate explicit approval gate; an automatic build must not be advertised as a tested release. No private keys in CI, no automatic publication, no unattended machine changes.
