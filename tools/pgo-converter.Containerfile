# SPDX-License-Identifier: GPL-3.0-or-later
# Build this image before mounting any private samples.
FROM registry.fedoraproject.org/fedora:45
RUN dnf -y --refresh install git clang lld llvm perf python3 zstd binutils cmake ninja-build gcc-c++ \
    elfutils-libelf-devel openssl-devel libzstd-devel libzstd-static zlib-devel zlib-static \
    curl wget unzip tar make findutils ccache && dnf clean all
# Standalone Propeller source and its own dependency pins are reviewed separately
# from the kernel source lock. Do not replace the commit with a mutable branch.
ARG PROPELLER_COMMIT=42aba00f8184ae939e165d7dccacb2178ab48cab
RUN git init /tmp/propeller && \
    git -C /tmp/propeller fetch --depth=1 --no-tags https://github.com/google/llvm-propeller.git "$PROPELLER_COMMIT" && \
    test "$(git -C /tmp/propeller rev-parse FETCH_HEAD)" = "$PROPELLER_COMMIT" && \
    git -C /tmp/propeller checkout --detach FETCH_HEAD
# Preserve successful compiler objects across a failed build; the cache key
# includes compiler contents. No local PGO samples or keys enter this build.
RUN --mount=type=cache,id=yohaku-propeller-42aba00-v1,target=/var/cache/yohaku-ccache \
    export CCACHE_DIR=/var/cache/yohaku-ccache CCACHE_COMPILERCHECK=content CCACHE_MAXSIZE=5G && \
    CMAKE_BUILD_PARALLEL_LEVEL=2 cmake -S /tmp/propeller -B /tmp/prop-build -G Ninja \
      -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
      -DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \
      -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
      -DLLVM_TARGETS_TO_BUILD=X86 -DLLVM_PARALLEL_COMPILE_JOBS=2 \
      -DLLVM_PARALLEL_LINK_JOBS=1 -DLLVM_PARALLEL_TABLEGEN_JOBS=1 \
      -DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=lld && \
    cmake --build /tmp/prop-build --target generate_propeller_profiles --parallel 2 && \
    install -m0755 /tmp/prop-build/propeller/generate_propeller_profiles /usr/local/bin/ && \
    ccache --show-stats && \
    rm -rf /tmp/propeller /tmp/prop-build
RUN command -v llvm-profgen && command -v llvm-profdata && command -v perf && command -v generate_propeller_profiles
