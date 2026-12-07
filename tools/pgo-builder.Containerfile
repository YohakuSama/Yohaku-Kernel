# SPDX-License-Identifier: GPL-3.0-or-later
FROM registry.fedoraproject.org/fedora:45
RUN dnf -y --refresh distro-sync && dnf -y install git python3 rpm-build rpmdevtools dnf5-plugins cpio zstd findutils diffutils patch curl
COPY prepare.py sources.lock.json /opt/yohaku/
COPY sources/ /opt/yohaku/sources/
RUN cd /opt/yohaku && python3 prepare.py --topdir /tmp/preflight --profile thinlto-afdo-train && \
    dnf -y builddep /tmp/preflight/SPECS/kernel-yohaku.spec && \
    dnf -y install zstd libzstd libzstd-devel && \
    dnf -y distro-sync zstd libzstd libzstd-devel && \
    rm -rf /tmp/preflight && dnf clean all
