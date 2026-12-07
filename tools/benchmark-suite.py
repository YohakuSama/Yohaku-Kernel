#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reproducible multi-dimensional kernel benchmark & validation suite for Yohaku Kernel.

Measures scheduler/Dual-CCD latency, interactive wakeup jitter under load, parallel dev
throughput, LUKS+Btrfs NVMe I/O latency & bandwidth, memory pressure behavior, headless
EGL/GLES3 GPU shader frame-time consistency (median FPS, 1% low, p95/p99 ms), and
CPU/GPU thermals & power draw. Safe to run unprivileged on Fedora Kinoite.
"""
import argparse
import ctypes
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import shutil
import statistics
import subprocess
import tempfile
import time
import zlib
from pathlib import Path


FORK_CTX = mp.get_context("fork")


def read_text_opt(path):
    p = Path(path)
    try:
        return p.read_text().strip()
    except OSError:
        return None


def percentile(sorted_vals, pct):
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = idx - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def summarize(values):
    vals = sorted(float(v) for v in values)
    return {
        "runs": [round(v, 4) for v in values],
        "median": round(statistics.median(vals), 4),
        "mean": round(statistics.fmean(vals), 4),
        "stdev": round(statistics.stdev(vals), 4) if len(vals) > 1 else 0.0,
        "min": round(vals[0], 4),
        "max": round(vals[-1], 4),
    }


def sample_thermals_and_power():
    data = {"cpu_temp_c": {}, "legion_temp_c": {}, "nvme_temp_c": None, "gpu": None}
    for hw in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        name = read_text_opt(hw / "name")
        if name == "k10temp":
            for idx, label in (("temp1_input", "Tctl"), ("temp3_input", "Tccd1"), ("temp4_input", "Tccd2")):
                raw = read_text_opt(hw / idx)
                if raw and raw.isdigit():
                    data["cpu_temp_c"][label] = round(int(raw) / 1000.0, 2)
        elif name == "legion_hwmon":
            for idx, label in (("temp1_input", "cpu_sensor"), ("temp2_input", "gpu_sensor")):
                raw = read_text_opt(hw / idx)
                if raw and raw.isdigit():
                    data["legion_temp_c"][label] = round(int(raw) / 1000.0, 2)
        elif name == "nvme":
            raw = read_text_opt(hw / "temp1_input")
            if raw and raw.isdigit():
                data["nvme_temp_c"] = round(int(raw) / 1000.0, 2)
    freqs = []
    for f in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
        raw = read_text_opt(f)
        if raw and raw.isdigit():
            freqs.append(int(raw) / 1000.0)
    if freqs:
        data["cpu_freq_mhz"] = {
            "max": round(max(freqs), 1),
            "median": round(statistics.median(freqs), 1),
        }
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.check_output(
                [
                    "nvidia-smi",
                    "--query-gpu=name,driver_version,pstate,power.draw,temperature.gpu,clocks.gr,clocks.mem",
                    "--format=csv,noheader,nounits",
                ],
                text=True,
                timeout=5,
            ).strip()
            parts = [x.strip() for x in out.split(",")]
            if len(parts) >= 7:
                data["gpu"] = {
                    "name": parts[0],
                    "driver": parts[1],
                    "pstate": parts[2],
                    "power_w": float(parts[3]) if parts[3] not in ("[N/A]", "N/A") else None,
                    "temp_c": float(parts[4]) if parts[4] not in ("[N/A]", "N/A") else None,
                    "clock_gr_mhz": int(parts[5]) if parts[5].isdigit() else None,
                    "clock_mem_mhz": int(parts[6]) if parts[6].isdigit() else None,
                }
        except Exception:
            pass
    return data


def collect_system_profile():
    zram_stat = read_text_opt("/sys/block/zram0/mm_stat")
    zram_parsed = None
    if zram_stat:
        cols = [int(x) for x in zram_stat.split() if x.isdigit()]
        if len(cols) >= 3:
            zram_parsed = {
                "orig_data_mib": round(cols[0] / (1024 * 1024), 2),
                "compr_data_mib": round(cols[1] / (1024 * 1024), 2),
                "mem_used_mib": round(cols[2] / (1024 * 1024), 2),
                "ratio": round(cols[0] / cols[1], 2) if cols[1] > 0 else None,
            }
    return {
        "kernel": platform.release(),
        "arch": platform.machine(),
        "nproc": os.cpu_count(),
        "clocksource": read_text_opt("/sys/devices/system/clocksource/clocksource0/current_clocksource"),
        "scaling_driver": read_text_opt("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver"),
        "epp": read_text_opt("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
        "platform_profile": read_text_opt("/sys/firmware/acpi/platform_profile"),
        "mem_sleep": read_text_opt("/sys/power/mem_sleep"),
        "nvme0n1_scheduler": read_text_opt("/sys/block/nvme0n1/queue/scheduler"),
        "zswap_enabled": read_text_opt("/sys/module/zswap/parameters/enabled"),
        "swappiness": read_text_opt("/proc/sys/vm/swappiness"),
        "anon_min_ratio": read_text_opt("/proc/sys/vm/anon_min_ratio"),
        "clean_min_ratio": read_text_opt("/proc/sys/vm/clean_min_ratio"),
        "tcp_congestion_control": read_text_opt("/proc/sys/net/ipv4/tcp_congestion_control"),
        "bore_Version": read_text_opt("/proc/sys/kernel/sched_bore"),
        "sig_enforce": read_text_opt("/sys/module/module/parameters/sig_enforce"),
        "lockdown": read_text_opt("/sys/kernel/security/lockdown"),
        "zram0": zram_parsed,
    }


# --- 1. Pipe Ping-Pong Context Switch Latency (Intra-CCD vs Cross-CCD) ---
def _pong_worker(cpu_id, rfd, wfd, hops):
    try:
        os.sched_setaffinity(0, {cpu_id})
    except OSError:
        pass
    payload = b"x"
    for _ in range(hops):
        os.read(rfd, 1)
        os.write(wfd, payload)
    os.close(rfd)
    os.close(wfd)


def bench_pipe_pingpong(cpu_a, cpu_b, hops=25000):
    p1_r, p1_w = os.pipe()
    p2_r, p2_w = os.pipe()
    orig_aff = os.sched_getaffinity(0)
    proc = FORK_CTX.Process(target=_pong_worker, args=(cpu_b, p1_r, p2_w, hops))
    proc.start()
    os.close(p1_r)
    os.close(p2_w)
    try:
        try:
            os.sched_setaffinity(0, {cpu_a})
        except OSError:
            pass
        payload = b"x"
        # Warmup
        for _ in range(500):
            os.write(p1_w, payload)
            os.read(p2_r, 1)
        remaining = hops - 500
        t0 = time.perf_counter_ns()
        for _ in range(remaining):
            os.write(p1_w, payload)
            os.read(p2_r, 1)
        t1 = time.perf_counter_ns()
    finally:
        os.sched_setaffinity(0, orig_aff)
        os.close(p1_w)
        os.close(p2_r)
        proc.join()
    # Each round-trip = 2 context switches / wakeups
    return ((t1 - t0) / 1000.0) / (remaining * 2.0)


# --- 2. Desktop Interactive Wakeup Jitter under Heavy CPU Load ---
def _cpu_spinner(stop_event):
    x = 0x12345678
    while not stop_event.is_set():
        for _ in range(20000):
            x = (x * 1664525 + 1013904223) & 0xFFFFFFFF


def bench_wakeup_jitter(workers=24, samples=800, interval_s=0.001):
    stop_event = FORK_CTX.Event()
    procs = [FORK_CTX.Process(target=_cpu_spinner, args=(stop_event,)) for _ in range(workers)]
    for p in procs:
        p.start()
    time.sleep(0.08)
    latencies_us = []
    try:
        target = time.perf_counter_ns()
        for _ in range(samples):
            target += int(interval_s * 1_000_000_000)
            now = time.perf_counter_ns()
            rem = target - now
            if rem > 0:
                time.sleep(rem / 1_000_000_000.0)
            woke = time.perf_counter_ns()
            jitter_us = max(0.0, (woke - target) / 1000.0)
            latencies_us.append(jitter_us)
    finally:
        stop_event.set()
        for p in procs:
            p.join(timeout=2)
    s = sorted(latencies_us)
    return {
        "p50_us": round(percentile(s, 50), 2),
        "p95_us": round(percentile(s, 95), 2),
        "p99_us": round(percentile(s, 99), 2),
        "max_us": round(s[-1], 2),
    }


# --- 3. Parallel Dev / Compile / Compression Throughput ---
def _compile_unit(seed):
    src = "\n".join(
        f"def fn_{i}(x):\n    return ((x * {i + 3}) ^ {seed + i * 17}) + (x >> 2)\n"
        for i in range(120)
    )
    code = compile(src, f"<bench_{seed}>", "exec")
    blob = zlib.compress(src.encode("utf-8") * 8, level=6)
    digest = hashlib.sha256(blob + str(code.co_stacksize).encode()).hexdigest()
    return len(digest)


def bench_parallel_dev_throughput(workers=24, units=480):
    t0 = time.perf_counter()
    with FORK_CTX.Pool(processes=workers) as pool:
        res = pool.map(_compile_unit, range(units), chunksize=10)
    dt = time.perf_counter() - t0
    assert len(res) == units
    return units / dt


# --- 4. LUKS + Btrfs NVMe Storage I/O Latency & Sequential Bandwidth ---
def bench_storage_io(work_dir):
    f4k = work_dir / "sync4k.bin"
    block4k = os.urandom(4096)
    sync_lats_us = []
    with f4k.open("wb", buffering=0) as fh:
        for _ in range(200):
            t0 = time.perf_counter_ns()
            fh.write(block4k)
            os.fdatasync(fh.fileno())
            t1 = time.perf_counter_ns()
            sync_lats_us.append((t1 - t0) / 1000.0)
    f4k.unlink(missing_ok=True)

    fseq = work_dir / "seq128m.bin"
    chunk = os.urandom(4 * 1024 * 1024)
    total_mib = 128
    t0 = time.perf_counter()
    with fseq.open("wb", buffering=0) as fh:
        for _ in range(total_mib // 4):
            fh.write(chunk)
        os.fdatasync(fh.fileno())
    write_s = time.perf_counter() - t0

    t0 = time.perf_counter()
    with fseq.open("rb", buffering=0) as fh:
        while fh.read(4 * 1024 * 1024):
            pass
    read_s = time.perf_counter() - t0
    fseq.unlink(missing_ok=True)
    s_lats = sorted(sync_lats_us)
    return {
        "fdatasync_4k_p50_us": round(percentile(s_lats, 50), 2),
        "fdatasync_4k_p99_us": round(percentile(s_lats, 99), 2),
        "seq_write_mib_s": round(total_mib / write_s, 2),
        "seq_read_mib_s": round(total_mib / read_s, 2),
    }


# --- 5. Memory Bandwidth & Allocation Latency ---
def bench_memory_pressure(size_mib=1024):
    chunk_bytes = 16 * 1024 * 1024
    count = size_mib // 16
    pattern = (b"YohakuKernelZen4" * 256) + os.urandom(4096)
    pattern = (pattern * (chunk_bytes // len(pattern) + 1))[:chunk_bytes]
    touch_us = []
    buffers = []
    t_start = time.perf_counter()
    for _ in range(count):
        t0 = time.perf_counter_ns()
        buf = bytearray(pattern)
        buf[0] ^= 0x5A
        buf[-1] ^= 0xA5
        t1 = time.perf_counter_ns()
        touch_us.append((t1 - t0) / 1000.0)
        buffers.append(buf)
    alloc_s = time.perf_counter() - t_start
    del buffers
    s = sorted(touch_us)
    return {
        "throughput_gib_s": round((size_mib / 1024.0) / alloc_s, 3),
        "chunk16m_p50_us": round(percentile(s, 50), 2),
        "chunk16m_p99_us": round(percentile(s, 99), 2),
    }


# --- 6. Offscreen Headless EGL + GLES3 GPU Frame-Time Benchmark (RTX 4060) ---
def bench_gpu_egl_frametimes(width=2560, height=1600, frames=240, cpu_load_workers=0):
    try:
        egl = ctypes.CDLL("libEGL.so.1")
        gl = ctypes.CDLL("libGLESv2.so.2")
    except OSError as exc:
        return {"supported": False, "reason": str(exc)}

    egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]
    egl.eglGetProcAddress.restype = ctypes.c_void_p
    egl.eglInitialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
    egl.eglInitialize.restype = ctypes.c_uint
    egl.eglBindAPI.argtypes = [ctypes.c_uint]
    egl.eglBindAPI.restype = ctypes.c_uint
    egl.eglChooseConfig.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    egl.eglChooseConfig.restype = ctypes.c_uint
    egl.eglCreateContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    egl.eglCreateContext.restype = ctypes.c_void_p
    egl.eglMakeCurrent.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    egl.eglMakeCurrent.restype = ctypes.c_uint
    egl.eglDestroyContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    egl.eglTerminate.argtypes = [ctypes.c_void_p]

    qdev_ptr = egl.eglGetProcAddress(b"eglQueryDevicesEXT")
    pdisp_ptr = egl.eglGetProcAddress(b"eglGetPlatformDisplayEXT")
    if not qdev_ptr or not pdisp_ptr:
        return {"supported": False, "reason": "EGL_EXT_device_enumeration unavailable"}

    QueryDevices = ctypes.CFUNCTYPE(ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int))(qdev_ptr)
    GetPlatformDisplay = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(pdisp_ptr)

    devs = (ctypes.c_void_p * 8)()
    num_devs = ctypes.c_int(0)
    if not QueryDevices(8, devs, ctypes.byref(num_devs)) or num_devs.value < 1:
        return {"supported": False, "reason": "No EGL GPU devices found"}

    EGL_PLATFORM_DEVICE_EXT = 0x313F
    EGL_OPENGL_ES_API = 0x30A0
    EGL_NONE = 0x3038
    EGL_RENDERABLE_TYPE = 0x3040
    EGL_OPENGL_ES3_BIT = 0x0040
    EGL_SURFACE_TYPE = 0x3033
    EGL_PBUFFER_BIT = 0x0001
    EGL_RED_SIZE, EGL_GREEN_SIZE, EGL_BLUE_SIZE, EGL_ALPHA_SIZE = 0x3024, 0x3023, 0x3022, 0x3021
    EGL_CONTEXT_CLIENT_VERSION = 0x3098

    gl.glGetString.argtypes = [ctypes.c_uint]
    gl.glGetString.restype = ctypes.c_char_p

    chosen_dpy = None
    chosen_ctx = None
    renderer_name = ""
    for i in range(num_devs.value):
        dpy = GetPlatformDisplay(EGL_PLATFORM_DEVICE_EXT, devs[i], None)
        if not dpy:
            continue
        maj, minv = ctypes.c_int(0), ctypes.c_int(0)
        if not egl.eglInitialize(dpy, ctypes.byref(maj), ctypes.byref(minv)):
            continue
        egl.eglBindAPI(EGL_OPENGL_ES_API)
        cfg_attribs = (ctypes.c_int * 13)(
            EGL_SURFACE_TYPE, EGL_PBUFFER_BIT,
            EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
            EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8, EGL_BLUE_SIZE, 8, EGL_ALPHA_SIZE, 8,
            EGL_NONE,
        )
        cfg = ctypes.c_void_p()
        ncfg = ctypes.c_int(0)
        if not egl.eglChooseConfig(dpy, cfg_attribs, ctypes.byref(cfg), 1, ctypes.byref(ncfg)) or ncfg.value < 1:
            egl.eglTerminate(dpy)
            continue
        ctx_attribs = (ctypes.c_int * 3)(EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE)
        ctx = egl.eglCreateContext(dpy, cfg, None, ctx_attribs)
        if not ctx:
            egl.eglTerminate(dpy)
            continue
        if not egl.eglMakeCurrent(dpy, None, None, ctx):
            egl.eglDestroyContext(dpy, ctx)
            egl.eglTerminate(dpy)
            continue
        raw_rend = gl.glGetString(0x1F01)  # GL_RENDERER
        r_str = raw_rend.decode("utf-8", errors="replace") if raw_rend else ""
        if "NVIDIA" in r_str or chosen_dpy is None:
            if chosen_dpy is not None:
                egl.eglDestroyContext(chosen_dpy, chosen_ctx)
                egl.eglTerminate(chosen_dpy)
            chosen_dpy, chosen_ctx, renderer_name = dpy, ctx, r_str
            if "NVIDIA" in r_str:
                break
        else:
            egl.eglDestroyContext(dpy, ctx)
            egl.eglTerminate(dpy)

    if chosen_dpy is None:
        return {"supported": False, "reason": "Could not create surfaceless EGL context"}

    egl.eglMakeCurrent(chosen_dpy, None, None, chosen_ctx)

    # Setup 2560x1600 RGBA8 FBO + heavy raymarch/fractal fragment shader
    tex = ctypes.c_uint(0)
    fbo = ctypes.c_uint(0)
    gl.glGenTextures(1, ctypes.byref(tex))
    gl.glBindTexture(0x0DE1, tex.value)
    gl.glTexImage2D.argtypes = [
        ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p,
    ]
    gl.glTexImage2D(0x0DE1, 0, 0x8058, width, height, 0, 0x1908, 0x1401, None)
    gl.glGenFramebuffers(1, ctypes.byref(fbo))
    gl.glBindFramebuffer(0x8D40, fbo.value)
    gl.glFramebufferTexture2D(0x8D40, 0x8CE0, 0x0DE1, tex.value, 0)
    gl.glViewport(0, 0, width, height)

    vs_src = b"""#version 300 es
    void main() {
        vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
        gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
    }
    """
    fs_src = b"""#version 300 es
    precision highp float;
    uniform float u_time;
    out vec4 fragColor;
    void main() {
        vec2 uv = (gl_FragCoord.xy - vec2(1280.0, 800.0)) / 800.0;
        vec2 c = uv * 0.85 + vec2(-0.45 + 0.05 * cos(u_time), 0.12 * sin(u_time));
        vec2 z = c;
        float acc = 0.0;
        for (int i = 0; i < 96; i++) {
            z = vec2(z.x * z.x - z.y * z.y, 2.0 * z.x * z.y) + c;
            acc += exp(-dot(z, z) * 0.25);
        }
        fragColor = vec4(sin(acc * 0.15), cos(acc * 0.11), sin(acc * 0.07 + u_time), 1.0);
    }
    """

    gl.glCreateShader.restype = ctypes.c_uint
    gl.glCreateProgram.restype = ctypes.c_uint
    gl.glShaderSource.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_char_p), ctypes.c_void_p]
    gl.glGetUniformLocation.argtypes = [ctypes.c_uint, ctypes.c_char_p]
    gl.glGetUniformLocation.restype = ctypes.c_int
    gl.glUniform1f.argtypes = [ctypes.c_int, ctypes.c_float]

    def compile_shader(stype, source):
        sh = gl.glCreateShader(stype)
        ptr = ctypes.c_char_p(source)
        gl.glShaderSource(sh, 1, ctypes.byref(ptr), None)
        gl.glCompileShader(sh)
        ok = ctypes.c_int(0)
        gl.glGetShaderiv(sh, 0x8B81, ctypes.byref(ok))
        if not ok.value:
            raise RuntimeError("GLSL shader compile failed")
        return sh

    vs = compile_shader(0x8B31, vs_src)
    fs = compile_shader(0x8B30, fs_src)
    prog = gl.glCreateProgram()
    gl.glAttachShader(prog, vs)
    gl.glAttachShader(prog, fs)
    gl.glLinkProgram(prog)
    gl.glUseProgram(prog)
    u_time = gl.glGetUniformLocation(prog, b"u_time")
    vao = ctypes.c_uint(0)
    gl.glGenVertexArrays(1, ctypes.byref(vao))
    gl.glBindVertexArray(vao.value)

    stop_event = FORK_CTX.Event()
    spinners = []
    if cpu_load_workers > 0:
        spinners = [FORK_CTX.Process(target=_cpu_spinner, args=(stop_event,)) for _ in range(cpu_load_workers)]
        for p in spinners:
            p.start()
        time.sleep(0.05)

    frame_ms = []
    peak_telemetry = None
    try:
        # Warmup 20 frames so GPU boosts cleanly
        for i in range(20):
            gl.glUniform1f(u_time, ctypes.c_float(i * 0.02))
            gl.glDrawArrays(0x0004, 0, 3)
            gl.glFinish()
        for i in range(frames):
            t0 = time.perf_counter_ns()
            gl.glUniform1f(u_time, ctypes.c_float((i + 20) * 0.016))
            gl.glDrawArrays(0x0004, 0, 3)
            gl.glFinish()
            t1 = time.perf_counter_ns()
            frame_ms.append((t1 - t0) / 1_000_000.0)
            if i == frames // 2:
                peak_telemetry = sample_thermals_and_power()
    finally:
        stop_event.set()
        for p in spinners:
            p.join(timeout=2)
        egl.eglMakeCurrent(chosen_dpy, None, None, None)
        egl.eglDestroyContext(chosen_dpy, chosen_ctx)
        egl.eglTerminate(chosen_dpy)

    s_ms = sorted(frame_ms)
    med_ms = percentile(s_ms, 50)
    p95_ms = percentile(s_ms, 95)
    p99_ms = percentile(s_ms, 99)
    return {
        "supported": True,
        "renderer": renderer_name,
        "resolution": f"{width}x{height}",
        "median_fps": round(1000.0 / med_ms, 2) if med_ms > 0 else 0.0,
        "1pct_low_fps": round(1000.0 / p99_ms, 2) if p99_ms > 0 else 0.0,
        "frametime_p50_ms": round(med_ms, 3),
        "frametime_p95_ms": round(p95_ms, 3),
        "frametime_p99_ms": round(p99_ms, 3),
        "peak_telemetry": peak_telemetry,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repeats", type=int, default=5, help="Repetitions per benchmark (default: 5)")
    ap.add_argument("--output", type=Path, help="Optional JSON output file")
    ap.add_argument("--io-dir", type=Path, default=Path.cwd(), help="Directory on target filesystem for I/O test")
    args = ap.parse_args()

    sys_info = collect_system_profile()
    idle_telemetry = sample_thermals_and_power()

    intra_ccd_runs = []
    inter_ccd_runs = []
    jitter_p99_runs = []
    jitter_p50_runs = []
    dev_tp_runs = []
    io_fdatasync_p50 = []
    io_seq_write = []
    io_seq_read = []
    mem_bw_runs = []
    gpu_idle_fps = []
    gpu_idle_1pct = []
    gpu_idle_p99_ms = []
    gpu_loaded_fps = []
    gpu_loaded_1pct = []
    gpu_loaded_p99_ms = []
    gpu_renderer = None
    peak_gpu_load_telemetry = None

    with tempfile.TemporaryDirectory(prefix=".yohaku-iobench-", dir=args.io_dir.resolve()) as tmp_io:
        io_path = Path(tmp_io)
        for r in range(args.repeats):
            intra_ccd_runs.append(bench_pipe_pingpong(0, 2, hops=25000))
            if (os.cpu_count() or 1) > 16:
                inter_ccd_runs.append(bench_pipe_pingpong(0, 16, hops=25000))
            jit = bench_wakeup_jitter(workers=min(24, os.cpu_count() or 8), samples=600)
            jitter_p50_runs.append(jit["p50_us"])
            jitter_p99_runs.append(jit["p99_us"])
            dev_tp_runs.append(bench_parallel_dev_throughput(workers=min(24, os.cpu_count() or 8), units=360))
            io_res = bench_storage_io(io_path)
            io_fdatasync_p50.append(io_res["fdatasync_4k_p50_us"])
            io_seq_write.append(io_res["seq_write_mib_s"])
            io_seq_read.append(io_res["seq_read_mib_s"])
            mem_res = bench_memory_pressure(size_mib=1024)
            mem_bw_runs.append(mem_res["throughput_gib_s"])

            gpu_clean = bench_gpu_egl_frametimes(frames=220, cpu_load_workers=0)
            if gpu_clean.get("supported"):
                gpu_renderer = gpu_clean["renderer"]
                gpu_idle_fps.append(gpu_clean["median_fps"])
                gpu_idle_1pct.append(gpu_clean["1pct_low_fps"])
                gpu_idle_p99_ms.append(gpu_clean["frametime_p99_ms"])
            gpu_contended = bench_gpu_egl_frametimes(frames=220, cpu_load_workers=min(16, os.cpu_count() or 8))
            if gpu_contended.get("supported"):
                gpu_loaded_fps.append(gpu_contended["median_fps"])
                gpu_loaded_1pct.append(gpu_contended["1pct_low_fps"])
                gpu_loaded_p99_ms.append(gpu_contended["frametime_p99_ms"])
                peak_gpu_load_telemetry = gpu_contended["peak_telemetry"]

    post_telemetry = sample_thermals_and_power()
    report = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repeats": args.repeats,
        "system": sys_info,
        "telemetry": {
            "idle_before": idle_telemetry,
            "peak_mixed_load": peak_gpu_load_telemetry,
            "post_cooldown": post_telemetry,
        },
        "scheduler_latency": {
            "pipe_switch_intra_ccd0_cpu0_cpu2_us": summarize(intra_ccd_runs),
            "pipe_switch_inter_ccd_cpu0_cpu16_us": summarize(inter_ccd_runs) if inter_ccd_runs else None,
            "interactive_wakeup_jitter_24t_load_p50_us": summarize(jitter_p50_runs),
            "interactive_wakeup_jitter_24t_load_p99_us": summarize(jitter_p99_runs),
        },
        "developer_throughput": {
            "parallel_compile_compress_units_per_s": summarize(dev_tp_runs),
        },
        "storage_luks_btrfs_nvme": {
            "fdatasync_4k_p50_us": summarize(io_fdatasync_p50),
            "seq_write_128m_mib_s": summarize(io_seq_write),
            "seq_read_128m_mib_s": summarize(io_seq_read),
        },
        "memory_pressure_1gib": {
            "alloc_touch_gib_s": summarize(mem_bw_runs),
        },
        "gpu_egl_gles3_2560x1600": {
            "renderer": gpu_renderer,
            "uncontended_median_fps": summarize(gpu_idle_fps) if gpu_idle_fps else None,
            "uncontended_1pct_low_fps": summarize(gpu_idle_1pct) if gpu_idle_1pct else None,
            "uncontended_p99_ms": summarize(gpu_idle_p99_ms) if gpu_idle_p99_ms else None,
            "cpu_16t_contended_median_fps": summarize(gpu_loaded_fps) if gpu_loaded_fps else None,
            "cpu_16t_contended_1pct_low_fps": summarize(gpu_loaded_1pct) if gpu_loaded_1pct else None,
            "cpu_16t_contended_p99_ms": summarize(gpu_loaded_p99_ms) if gpu_loaded_p99_ms else None,
        },
    }
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n")


if __name__ == "__main__":
    main()
