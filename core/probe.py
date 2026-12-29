"""Linux capability and container environment prober for MuseDroid."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional


@dataclass
class HostCapabilities:
    os_name: str
    arch: str
    cpu_count: int
    ram_total_mb: int
    ram_available_mb: int
    cgroup_ram_limit_mb: int
    disk_free_mb: int
    in_container: bool
    container_runtime: str
    unprivileged_userns: bool
    has_outbound_proxy: bool
    has_kvm: bool
    kvm_accessible: bool
    has_binder: bool
    has_ashmem: bool
    has_docker: bool
    has_podman: bool
    qemu_binary: Optional[str]
    qemu_img_binary: Optional[str]
    adb_binary: Optional[str]
    atl_binary: Optional[str]
    arm64_uefi_firmware: Optional[str]
    has_zram: bool
    recommended_backend: str
    available_backends: List[str]
    notes: List[str]

    def to_dict(self) -> dict:
        return asdict(self)


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _linux_cgroup_mem_limit_mb() -> int:
    v2 = _read_text("/sys/fs/cgroup/memory.max")
    if v2.isdigit():
        val = int(v2)
        if 0 < val < (1 << 50):
            return val // (1024 * 1024)
    v1 = _read_text("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if v1.isdigit():
        val = int(v1)
        if 0 < val < (1 << 50):
            return val // (1024 * 1024)
    return 0


def _linux_meminfo_mb() -> tuple[int, int, int]:
    text = _read_text("/proc/meminfo")
    total_kb = 0
    avail_kb = 0
    free_kb = 0
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            val = int(parts[1])
            if parts[0] == "MemTotal:":
                total_kb = val
            elif parts[0] == "MemAvailable:":
                avail_kb = val
            elif parts[0] == "MemFree:":
                free_kb = val
    if avail_kb == 0:
        avail_kb = free_kb

    total_mb = total_kb // 1024
    avail_mb = avail_kb // 1024
    cg_limit_mb = _linux_cgroup_mem_limit_mb()
    if cg_limit_mb > 0 and (total_mb == 0 or cg_limit_mb < total_mb):
        total_mb = cg_limit_mb
        cg_cur = _read_text("/sys/fs/cgroup/memory.current")
        if cg_cur.isdigit():
            used_mb = int(cg_cur) // (1024 * 1024)
            avail_mb = max(0, cg_limit_mb - used_mb)
        else:
            avail_mb = min(avail_mb, cg_limit_mb)
    return total_mb, avail_mb, cg_limit_mb


def _detect_container() -> tuple[bool, str, bool]:
    in_container = False
    runtime = "bare-metal-or-vm"
    unprivileged_userns = False

    if platform.system() != "Linux":
        return False, platform.system().lower(), False

    sd_container = _read_text("/run/systemd/container")
    if sd_container:
        in_container = True
        runtime = sd_container
    elif Path("/.dockerenv").exists():
        in_container = True
        runtime = "docker"
    elif Path("/run/.containerenv").exists():
        in_container = True
        runtime = "podman"
    else:
        cgroup = _read_text("/proc/1/cgroup")
        for token in ("docker", "kubepods", "lxc", "nspawn", "containerd"):
            if token in cgroup:
                in_container = True
                runtime = token
                break

    uid_map = _read_text("/proc/self/uid_map")
    for line in uid_map.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            inside_uid, outside_uid, _length = map(int, parts)
            if inside_uid == 0 and outside_uid > 0:
                unprivileged_userns = True
                in_container = True
                if runtime == "bare-metal-or-vm":
                    runtime = "userns-container"

    return in_container, runtime, unprivileged_userns


def _command_works(cmd: List[str], timeout: float = 1.5) -> bool:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_qemu_binary(arch: str) -> Optional[str]:
    norm = arch.lower()
    if norm in ("x86_64", "amd64"):
        candidates = [
            "qemu-system-x86_64",
            "qemu-system-i386",
            "qemu-kvm",
            "kvm",
            "qemu-system-aarch64",
        ]
    elif norm in ("aarch64", "arm64"):
        candidates = [
            "qemu-system-aarch64",
            "qemu-system-x86_64",
        ]
    else:
        candidates = [
            "qemu-system-x86_64",
            "qemu-system-i386",
            "qemu-system-aarch64",
        ]
    for binary in candidates:
        found = shutil.which(binary)
        if found:
            return found
    for fallback in ("/usr/libexec/qemu-kvm", "/usr/bin/qemu-system-x86_64"):
        if Path(fallback).exists() and os.access(fallback, os.X_OK):
            return fallback
    return None


def find_arm64_uefi_firmware() -> Optional[str]:
    for candidate in (
        "/usr/share/AAVMF/AAVMF_CODE.fd",
        "/usr/share/qemu-efi-aarch64/QEMU_EFI.fd",
        "/usr/share/edk2/aarch64/QEMU_EFI.fd",
        "/usr/share/edk2-armvirt/aarch64/QEMU_EFI.fd",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def probe_host(base_path: Path | None = None) -> HostCapabilities:
    os_name = platform.system()
    arch = platform.machine() or "unknown"
    cpu_count = os.cpu_count() or 1

    if os_name == "Linux":
        ram_total_mb, ram_available_mb, cgroup_ram_limit_mb = _linux_meminfo_mb()
    else:
        ram_total_mb, ram_available_mb, cgroup_ram_limit_mb = 0, 0, 0

    target_dir = base_path or Path.cwd()
    try:
        disk_free_mb = shutil.disk_usage(target_dir).free // (1024 * 1024)
    except OSError:
        disk_free_mb = 0

    in_container, container_runtime, unprivileged_userns = _detect_container()
    has_outbound_proxy = any(
        bool(os.environ.get(k))
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY")
    )

    has_kvm = os_name == "Linux" and Path("/dev/kvm").exists()
    kvm_accessible = has_kvm and os.access("/dev/kvm", os.R_OK | os.W_OK)

    has_binder = os_name == "Linux" and (
        Path("/dev/binderfs").exists()
        or Path("/dev/binder").exists()
        or Path("/dev/hwbinder").exists()
    )
    has_ashmem = os_name == "Linux" and (
        Path("/dev/ashmem").exists() or Path("/dev/shm").exists()
    )

    docker_bin = shutil.which("docker")
    podman_bin = shutil.which("podman")
    has_docker = bool(
        docker_bin and not unprivileged_userns and _command_works([docker_bin, "info"])
    )
    has_podman = bool(
        podman_bin and not unprivileged_userns and _command_works([podman_bin, "info"])
    )

    qemu_binary = _find_qemu_binary(arch)
    qemu_img_binary = shutil.which("qemu-img")
    adb_binary = shutil.which("adb")
    atl_binary = shutil.which("android-translation-layer")
    arm64_uefi_firmware = find_arm64_uefi_firmware() if os_name == "Linux" else None

    has_zram = os_name == "Linux" and (
        Path("/sys/block/zram0").exists() or "zram" in _read_text("/proc/swaps")
    )

    available_backends: List[str] = ["virtual-desktop", "demo-rfb"]
    notes: List[str] = []

    if qemu_binary and kvm_accessible:
        available_backends.append("qemu-kvm")
    if (has_docker or has_podman) and has_binder and not unprivileged_userns:
        available_backends.append("redroid")
    if qemu_binary:
        available_backends.append("qemu-tcg")
    if adb_binary:
        available_backends.append("remote-adb")
    if atl_binary:
        available_backends.append("atl")

    if "qemu-kvm" in available_backends:
        recommended = "qemu-kvm"
        notes.append("检测到 /dev/kvm 可用，真安卓引擎将自动启用硬件加速（接近原生流畅度）。")
    elif "redroid" in available_backends:
        recommended = "redroid"
        notes.append("检测到 Docker/Podman 与 binder 内核支持，推荐 Redroid 容器真安卓（内存最省）。")
    elif "qemu-tcg" in available_backends:
        recommended = "qemu-tcg"
        if unprivileged_userns or container_runtime == "systemd-nspawn":
            notes.append(
                f"检测到受限容器环境（{container_runtime}），无 /dev/kvm 与内核 binder；"
                "真安卓引擎将使用免特权纯用户态 QEMU TCG（Westmere + free-page-reporting + 闲置冻结），日常流畅使用推荐虚拟手机模式。"
            )
        else:
            notes.append("未检测到 /dev/kvm，真安卓引擎将自动降级为纯用户态 QEMU TCG 软件模拟模式。")
    elif "remote-adb" in available_backends:
        recommended = "remote-adb"
        notes.append("未安装 QEMU，但检测到 adb，可采用远程真安卓极轻桥接模式（<20MB 内存）。")
    else:
        recommended = "virtual-desktop"
        notes.append(
            "当前默认启用极轻虚拟安卓手机模式（<35MB 内存）；如需在本地运行 .apk，请运行 bash install.sh --with-qemu。"
        )

    if unprivileged_userns:
        notes.append("已识别 User Namespace 映射（如 Meta Muse Secure VM），所有组件均以零特权用户态运行。")
    if has_outbound_proxy:
        notes.append("检测到代理/防火墙环境变量（如 Muse Sentinel），已自动绕过本机代理并启用客机代理中继。")
    if atl_binary:
        notes.append("检测到实验性 Android Translation Layer (ATL)，可用于无虚拟机运行部分开源轻量 .apk。")
    if qemu_binary and "aarch64" in qemu_binary and not arm64_uefi_firmware:
        notes.append("提示：ARM64 QEMU 缺少 AAVMF/QEMU_EFI 固件，建议安装 qemu-efi-aarch64。")

    return HostCapabilities(
        os_name=os_name,
        arch=arch,
        cpu_count=cpu_count,
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        cgroup_ram_limit_mb=cgroup_ram_limit_mb,
        disk_free_mb=disk_free_mb,
        in_container=in_container,
        container_runtime=container_runtime,
        unprivileged_userns=unprivileged_userns,
        has_outbound_proxy=has_outbound_proxy,
        has_kvm=has_kvm,
        kvm_accessible=kvm_accessible,
        has_binder=has_binder,
        has_ashmem=has_ashmem,
        has_docker=has_docker,
        has_podman=has_podman,
        qemu_binary=qemu_binary,
        qemu_img_binary=qemu_img_binary,
        adb_binary=adb_binary,
        atl_binary=atl_binary,
        arm64_uefi_firmware=arm64_uefi_firmware,
        has_zram=has_zram,
        recommended_backend=recommended,
        available_backends=available_backends,
        notes=notes,
    )


def get_process_rss_mb(pid: Optional[int] = None) -> float:
    target_pid = pid or os.getpid()
    if platform.system() == "Linux":
        status = _read_text(f"/proc/{target_pid}/status")
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return round(int(parts[1]) / 1024.0, 2)
    else:
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            handle = k32.OpenProcess(0x1010, False, target_pid)
            if handle:
                try:
                    counters = PROCESS_MEMORY_COUNTERS()
                    counters.cb = ctypes.sizeof(counters)
                    if psapi.GetProcessMemoryInfo(
                        handle, ctypes.byref(counters), counters.cb
                    ):
                        return round(counters.WorkingSetSize / (1024 * 1024), 2)
                finally:
                    k32.CloseHandle(handle)
        except Exception:
            pass
    return 0.0


def get_dir_size_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                st = fpath.stat()
                blocks = getattr(st, "st_blocks", None)
                if blocks is not None and blocks > 0:
                    total += min(st.st_size, blocks * 512)
                else:
                    total += st.st_size
            except OSError:
                continue
    return round(total / (1024 * 1024), 3)


def get_disk_summary(home_dir: Path) -> Dict[str, float]:
    return {
        "total_mb": get_dir_size_mb(home_dir),
        "data_mb": get_dir_size_mb(home_dir / "data"),
        "images_mb": get_dir_size_mb(home_dir / "images"),
        "apks_mb": get_dir_size_mb(home_dir / "apks"),
        "media_mb": get_dir_size_mb(home_dir / "media"),
    }
