"""Multi-backend Real Android Micro-Emulator Engine with QMP freeze, free-page-reporting & zstd CoW."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .adb_bridge import ADBBridge
from .config import CompressionProfile, MuseDroidConfig
from .demo_rfb import DemoAndroidRFBServer
from .probe import HostCapabilities, find_arm64_uefi_firmware, get_process_rss_mb, probe_host
from .proxy_relay import GuestProxyRelay, detect_host_proxy
from .rfb_bridge import RFBClient, key_name_to_keysym


def _find_free_local_port(preferred: int) -> int:
    for candidate in (preferred, 0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", candidate))
            return int(s.getsockname()[1])
        except OSError:
            continue
        finally:
            s.close()
    return preferred


def _find_free_vnc_port(preferred: int = 5901) -> int:
    """QEMU `-vnc 127.0.0.1:D` strictly maps display D -> port 5900 + D. Scan 5901..5999."""
    candidates = [preferred] if 5900 <= preferred <= 5999 else []
    candidates.extend(p for p in range(5901, 6000) if p != preferred)
    for port in candidates:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    return max(5901, preferred)


class QMPClient:
    """QEMU Machine Protocol (JSON) client safe against async QMP `event` interleaving."""

    def __init__(self, host: str = "127.0.0.1", port: int = 4444) -> None:
        self.host = host
        self.port = port
        self._seq = 0
        self._seq_lock = threading.Lock()

    def _next_id(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def _read_reply(self, fp: Any, expected_id: int, deadline: float) -> Tuple[bool, Dict[str, Any]]:
        while time.time() < deadline:
            line = fp.readline()
            if not line:
                break
            try:
                obj = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if "event" in obj:
                continue  # Skip asynchronous QEMU events (STOP, RESUME, BALLOON_CHANGE, etc.)
            # Accept matching id OR untagged reply from simplified QMP servers
            if "id" in obj and obj["id"] != expected_id:
                continue
            if "return" in obj:
                return True, obj
            if "error" in obj:
                return False, obj
        return False, {"error": {"desc": "QMP command timed out"}}

    def execute(
        self, command: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 3.0
    ) -> Tuple[bool, Dict[str, Any]]:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
            sock.settimeout(timeout)
            f = sock.makefile("rwb", buffering=0)
            deadline = time.time() + timeout

            _greeting = f.readline()

            cap_id = self._next_id()
            f.write((json.dumps({"execute": "qmp_capabilities", "id": cap_id}) + "\n").encode("utf-8"))
            ok_cap, cap_res = self._read_reply(f, cap_id, deadline)
            if not ok_cap:
                return False, cap_res

            cmd_id = self._next_id()
            payload: Dict[str, Any] = {"execute": command, "id": cmd_id}
            if arguments is not None:
                payload["arguments"] = arguments
            f.write((json.dumps(payload) + "\n").encode("utf-8"))
            return self._read_reply(f, cmd_id, deadline)
        except Exception as exc:
            return False, {"error": {"desc": str(exc)}}
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass


class AndroidMicroEngine:
    """On-demand real Android engine with real-boot QEMU tuning, Sentinel proxy relay & auto-freeze."""

    REDROID_CONTAINER_NAME = "musedroid-redroid"

    def __init__(
        self,
        config: MuseDroidConfig,
        on_state_change: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.on_state_change = on_state_change
        self.caps: HostCapabilities = probe_host(config.home_dir)
        self.qmp = QMPClient("127.0.0.1", config.qmp_port)
        self.adb = ADBBridge(
            config.remote_adb_target or f"127.0.0.1:{config.adb_port}"
        )
        self.rfb = RFBClient(
            host="127.0.0.1", port=config.vnc_port, fps=config.profile.fps
        )
        self.rfb.set_viewers_check(lambda: self.active_viewers > 0)

        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._demo_rfb: Optional[DemoAndroidRFBServer] = None
        self._proxy_relay: Optional[GuestProxyRelay] = None
        self._launch_gen: int = 0
        self._img_cache: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}

        self.state: str = "stopped"  # stopped | starting | running | frozen | error
        self.active_backend: str = ""
        self.last_error: str = ""
        self.started_at: float = 0.0
        self.last_activity_at: float = time.time()
        self.freeze_count: int = 0
        self.active_viewers: int = 0
        self._active_vnc_port: int = config.vnc_port
        self._active_qmp_port: int = config.qmp_port
        self._active_adb_port: int = config.adb_port

        self._watchdog_stop = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None

    def _emit_change(self, reason: str) -> None:
        if self.on_state_change:
            try:
                self.on_state_change(reason)
            except Exception:
                pass

    def set_active_viewers(self, count: int) -> None:
        self.active_viewers = max(0, int(count))
        self.rfb.set_idle_throttle(self.active_viewers == 0)

    def get_qemu_log_tail(self, max_bytes: int = 4096) -> str:
        log_file = self.config.runtime_dir / "qemu.log"
        if not log_file.exists():
            return ""
        try:
            data = log_file.read_bytes()
            return data[-max_bytes:].decode("utf-8", errors="replace").strip()
        except OSError:
            return ""

    # -- Watchdog for idle auto-freeze, crash reaping & RFB auto-reconnect --
    def start_watchdog(self, poll_sec: float = 5.0) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            args=(poll_sec,),
            name="musedroid-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._watchdog_stop.set()

    def _check_redroid_alive(self) -> bool:
        runtime = "docker" if self.caps.has_docker else "podman"
        try:
            proc = subprocess.run(
                [runtime, "inspect", "-f", "{{.State.Running}}", self.REDROID_CONTAINER_NAME],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            return proc.returncode == 0 and proc.stdout.decode().strip().lower() == "true"
        except (OSError, subprocess.SubprocessError):
            return False

    def _watchdog_loop(self, poll_sec: float = 5.0) -> None:
        while not self._watchdog_stop.wait(poll_sec):
            changed_reason = ""
            need_rfb_reconnect = False
            with self._lock:
                if self._proc is not None and self._proc.poll() is not None:
                    rc = self._proc.returncode
                    self._proc = None
                    if self.state in ("running", "starting", "frozen"):
                        self.state = "stopped" if rc == 0 else "error"
                        if rc != 0:
                            tail = self.get_qemu_log_tail(400)
                            self.last_error = f"QEMU exited ({rc})" + (f": {tail}" if tail else "")
                        self.rfb.disconnect()
                        changed_reason = "engine_exit"
                elif self.active_backend == "redroid" and self.state == "running":
                    if not self._check_redroid_alive():
                        self.state = "error"
                        self.last_error = "Redroid 容器异常退出"
                        changed_reason = "engine_exit"
                elif self.state == "running":
                    # Auto-reconnect RFB if VNC dropped while QEMU/demo is still alive
                    if (
                        self.active_backend in ("qemu-kvm", "qemu-tcg", "demo-rfb")
                        and not self.rfb.connected
                    ):
                        need_rfb_reconnect = True

                    idle_limit = self.config.profile.idle_freeze_sec
                    idle_elapsed = time.time() - self.last_activity_at
                    if idle_limit > 0 and idle_elapsed >= idle_limit:
                        res = self.freeze(reason="idle-auto-freeze")
                        if res.get("ok"):
                            changed_reason = "engine_auto_freeze"

            if need_rfb_reconnect and not changed_reason:
                try:
                    self.rfb.connect(timeout=2.0)
                    self.rfb.set_idle_throttle(self.active_viewers == 0)
                    self.rfb.start_loop()
                    self._emit_change("engine_rfb_reconnected")
                except Exception:
                    pass
            if changed_reason:
                self._emit_change(changed_reason)

    def touch_activity(self, auto_wake: bool = True) -> None:
        woke = False
        with self._lock:
            self.last_activity_at = time.time()
            if auto_wake and self.state == "frozen":
                res = self.wake()
                woke = bool(res.get("ok"))
        if woke:
            self._emit_change("engine_auto_wake")

    def refresh_capabilities(self) -> HostCapabilities:
        self.caps = probe_host(self.config.home_dir)
        return self.caps

    def resolve_backend(self, override: Optional[str] = None) -> str:
        choice = override or self.config.preferred_backend or "auto"
        if choice != "auto":
            return choice
        if self.config.remote_adb_target:
            return "remote-adb"
        return self.caps.recommended_backend

    # -- CoW / zstd disk image management (mtime+size cached to avoid qemu-img subprocess storms!) --
    def _qemu_img_info(self, p: Path) -> Dict[str, Any]:
        if not self.caps.qemu_img_binary:
            return {}
        try:
            proc = subprocess.run(
                [self.caps.qemu_img_binary, "info", "--output=json", str(p)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            if proc.returncode == 0:
                return json.loads(proc.stdout.decode("utf-8", errors="replace"))
        except Exception:
            pass
        return {}

    def inspect_images(self) -> Dict[str, Any]:
        base = self.config.default_base_image
        overlay = self.config.overlay_image

        def _stat_info(p: Path) -> Dict[str, Any]:
            if not p.exists():
                return {"exists": False, "path": str(p), "actual_mb": 0.0, "virtual_mb": 0.0}
            st = p.stat()
            cache_key = str(p)
            cached = self._img_cache.get(cache_key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return dict(cached[2])

            blocks = getattr(st, "st_blocks", None)
            actual_bytes = (
                min(st.st_size, blocks * 512)
                if (blocks is not None and blocks > 0)
                else st.st_size
            )
            info: Dict[str, Any] = {
                "exists": True,
                "path": str(p),
                "actual_mb": round(actual_bytes / (1024 * 1024), 2),
                "file_size_mb": round(st.st_size / (1024 * 1024), 2),
                "virtual_mb": 0.0,
            }
            meta = self._qemu_img_info(p)
            if meta:
                info["virtual_mb"] = round(meta.get("virtual-size", 0) / (1024 * 1024), 2)
                info["format"] = meta.get("format", "")
                if meta.get("backing-filename"):
                    info["backing_file"] = meta["backing-filename"]
                if meta.get("backing-filename-format"):
                    info["backing_fmt"] = meta["backing-filename-format"]
            self._img_cache[cache_key] = (st.st_mtime_ns, st.st_size, dict(info))
            return info

        return {
            "base": _stat_info(base),
            "overlay": _stat_info(overlay),
            "ready": base.exists() or bool(self.config.iso_path and Path(self.config.iso_path).exists()),
        }

    def ensure_overlay_image(self) -> Tuple[bool, str]:
        base = self.config.default_base_image
        overlay = self.config.overlay_image
        if not base.exists():
            # Allow ISO installer mode if user supplied iso_path
            if self.config.iso_path and Path(self.config.iso_path).exists():
                qemu_img = self.caps.qemu_img_binary or shutil.which("qemu-img")
                if not qemu_img:
                    return False, "缺少 qemu-img，无法为 ISO 安装模式创建稀疏磁盘。"
                if not overlay.exists():
                    proc = subprocess.run(
                        [qemu_img, "create", "-f", "qcow2", "-o", "cluster_size=64K", str(overlay), "4G"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=15.0,
                        check=False,
                    )
                    if proc.returncode != 0:
                        return False, f"创建稀疏安装盘失败: {proc.stderr.decode(errors='replace')}"
                return True, str(overlay)
            return (
                False,
                f"未找到安卓基础镜像: {base}。请运行 bash scripts/build_micro_image.sh 生成压缩镜像，或使用「模拟真安卓流 (demo-rfb)」先行体验。",
            )
        if overlay.exists():
            return True, str(overlay)

        qemu_img = self.caps.qemu_img_binary or shutil.which("qemu-img")
        if not qemu_img:
            return False, "缺少 qemu-img，无法创建稀疏写时复制 (CoW) 增量盘。"

        base_meta = self._qemu_img_info(base)
        base_fmt = base_meta.get("format") or ("qcow2" if base.suffix.lower() == ".qcow2" else "raw")
        cmd = [
            qemu_img,
            "create",
            "-f",
            "qcow2",
            "-F",
            base_fmt,
            "-b",
            str(base),
            "-o",
            f"cluster_size={self.config.profile.qcow2_cluster_kb}K",
            str(overlay),
        ]
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15.0, check=False
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return False, f"创建 CoW 增量盘失败: {err}"
        self._img_cache.clear()
        return True, str(overlay)

    def reset_overlay(self) -> Tuple[bool, str]:
        with self._lock:
            if self.state in ("running", "starting", "frozen"):
                return False, "请先停止真安卓引擎后再重置增量盘。"
            if self.config.overlay_image.exists():
                self.config.overlay_image.unlink()
            self._img_cache.clear()
            return self.ensure_overlay_image()

    def compact_images(self) -> Dict[str, Any]:
        """Recompress overlay.qcow2 preserving its ACTUAL backing file & format (QEMU 6-9 safe)."""
        with self._lock:
            if self.state in ("running", "starting", "frozen"):
                return {"ok": False, "error": "请先停止真安卓引擎后再执行磁盘压缩。"}
            overlay = self.config.overlay_image
            if not overlay.exists():
                return {"ok": False, "error": "尚无增量盘需要压缩。"}
            qemu_img = self.caps.qemu_img_binary or shutil.which("qemu-img")
            if not qemu_img:
                return {"ok": False, "error": "未找到 qemu-img。"}

            before_bytes = overlay.stat().st_size
            tmp_out = overlay.with_suffix(".compact.qcow2")
            profile = self.config.profile

            # Read actual backing_file & backing_fmt directly from overlay metadata (never corrupt CoW chain!)
            meta = self._qemu_img_info(overlay)
            backing_file = meta.get("backing-filename")
            backing_fmt = meta.get("backing-filename-format") or "qcow2"
            backing_opts = (
                f"backing_file={backing_file},backing_fmt={backing_fmt},"
                if backing_file
                else ""
            )

            attempts = [
                f"{backing_opts}compression_type={profile.compression_type},cluster_size={profile.qcow2_cluster_kb}K",
                f"{backing_opts}cluster_size={profile.qcow2_cluster_kb}K",
            ]
            last_err = ""
            ok_conv = False
            for opts in attempts:
                cmd = [
                    qemu_img,
                    "convert",
                    "-c",
                    "-O",
                    "qcow2",
                    "-o",
                    opts,
                    str(overlay),
                    str(tmp_out),
                ]
                proc = subprocess.run(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180.0, check=False
                )
                if proc.returncode == 0:
                    ok_conv = True
                    break
                last_err = proc.stderr.decode("utf-8", errors="replace").strip()
                if tmp_out.exists():
                    tmp_out.unlink()

            if not ok_conv:
                return {"ok": False, "error": f"qemu-img 压缩失败: {last_err}"}

            os.replace(tmp_out, overlay)
            self._img_cache.clear()
            after_bytes = overlay.stat().st_size
            return {
                "ok": True,
                "before_mb": round(before_bytes / (1024 * 1024), 2),
                "after_mb": round(after_bytes / (1024 * 1024), 2),
                "saved_mb": round((before_bytes - after_bytes) / (1024 * 1024), 2),
            }

    # -- QEMU command builder (real Android-x86 TCG/KVM bootable + free-page-reporting) --
    def build_qemu_command(
        self,
        backend: str,
        profile: Optional[CompressionProfile] = None,
        vnc_port: Optional[int] = None,
        qmp_port: Optional[int] = None,
        adb_port: Optional[int] = None,
    ) -> List[str]:
        prof = profile or self.config.profile
        qemu_bin = self.caps.qemu_binary or "qemu-system-x86_64"
        is_arm = "aarch64" in qemu_bin
        v_port = vnc_port or self._active_vnc_port
        q_port = qmp_port or self._active_qmp_port
        a_port = adb_port or self._active_adb_port

        cmd: List[str] = [qemu_bin, "-name", "MuseDroid-MicroAndroid"]

        if backend == "qemu-kvm":
            cmd.extend(["-enable-kvm", "-cpu", "host"])
        else:
            # Westmere provides POPCNT + SSE4.2 required by Android 9-14 ART/Skia/BoringSSL under TCG
            cmd.extend(["-accel", f"tcg,thread=multi,tb-size={prof.tb_size_mb}"])
            if not is_arm:
                cmd.extend(["-cpu", "Westmere"])
            else:
                cmd.extend(["-cpu", "cortex-a53"])

        if is_arm:
            cmd.extend(["-machine", "virt,mem-merge=on"])
            uefi = self.caps.arm64_uefi_firmware or find_arm64_uefi_firmware()
            if uefi:
                cmd.extend(["-bios", uefi])
        else:
            machine_type = "q35" if self.config.disk_bus == "ahci" else "pc"
            cmd.extend(["-machine", f"{machine_type},mem-merge=on"])

        cmd.extend(
            [
                "-m",
                f"{prof.ram_mb}M",
                "-smp",
                f"{prof.cpus},cores={prof.cpus}",
                # Continuous MADV_DONTNEED RAM reclamation + QMP idle balloon shrink
                "-device",
                "virtio-balloon-pci,id=balloon0,free-page-reporting=on",
                # Fast guest CRNG entropy (avoids 30-120s headless Android boot hang!)
                "-device",
                "virtio-rng-pci",
            ]
        )

        # Disk attachment: virtio (default), ahci, or ide (for older Android-x86 initrds)
        disk_bus = self.config.disk_bus if not is_arm else "virtio"
        if disk_bus == "ahci":
            cmd.extend(
                [
                    "-drive",
                    f"id=disk0,file={self.config.overlay_image},format=qcow2,if=none,cache=writeback,discard=unmap,detect-zeroes=unmap",
                    "-device",
                    "ide-hd,drive=disk0,bus=ide.0",
                ]
            )
        elif disk_bus == "ide":
            cmd.extend(
                [
                    "-drive",
                    f"file={self.config.overlay_image},format=qcow2,if=ide,cache=writeback,discard=unmap,detect-zeroes=unmap",
                ]
            )
        else:
            cmd.extend(
                [
                    "-drive",
                    f"file={self.config.overlay_image},format=qcow2,if=virtio,cache=writeback,discard=unmap,detect-zeroes=unmap",
                ]
            )

        # Optional ISO installer attachment
        if self.config.iso_path and Path(self.config.iso_path).exists():
            cmd.extend(["-cdrom", self.config.iso_path, "-boot", "menu=on,once=d"])

        # Optional direct kernel/initrd boot (bypasses GRUB for headless Android-x86/AOSP images)
        kernel_p = self.config.kernel_path or str(self.config.images_dir / "kernel")
        initrd_p = self.config.initrd_path or str(self.config.images_dir / "initrd.img")
        if Path(kernel_p).exists():
            cmd.extend(["-kernel", kernel_p])
            if Path(initrd_p).exists():
                cmd.extend(["-initrd", initrd_p])
            append_str = self.config.kernel_append or (
                f"root=/dev/ram0 androidboot.hardware=android_x86_64 "
                f"nomodeset xforcevesa UVESA_MODE={prof.width}x{prof.height} "
                f"DPI={prof.dpi} SETUPWIZARD=0 ro.config.low_ram=true quiet"
            )
            cmd.extend(["-append", append_str])

        # Headless display -> localhost VNC only
        cmd.extend(["-display", "none"])
        if is_arm:
            cmd.extend(["-vga", "none", "-device", "virtio-gpu-pci"])
        elif self.config.vga_mode == "std":
            cmd.extend(["-vga", "std"])
        else:
            cmd.extend(["-vga", "none", "-device", "virtio-vga"])

        # VNC display index strictly >= 0 (port = 5900 + display_idx)
        vnc_display = max(0, v_port - 5900)
        cmd.extend(
            [
                "-vnc",
                f"127.0.0.1:{vnc_display}",
                "-qmp",
                f"tcp:127.0.0.1:{q_port},server=on,wait=off",
                "-netdev",
                f"user,id=net0,hostfwd=tcp:127.0.0.1:{a_port}-:5555",
                "-device",
                "virtio-net-pci,netdev=net0",
            ]
        )

        if is_arm:
            cmd.extend(["-device", "qemu-xhci", "-device", "usb-tablet"])
        else:
            cmd.extend(["-usb", "-device", "usb-tablet"])

        cmd.append("-no-reboot")
        if not prof.audio:
            cmd.extend(["-audiodev", "none,id=snd0"])

        return cmd

    def build_redroid_command(
        self, profile: Optional[CompressionProfile] = None
    ) -> List[str]:
        prof = profile or self.config.profile
        runtime = "docker" if self.caps.has_docker else "podman"
        data_vol = str(self.config.images_dir / "redroid-data")
        return [
            runtime,
            "run",
            "-d",
            "--rm",
            "--privileged",
            "--name",
            self.REDROID_CONTAINER_NAME,
            f"--memory={prof.ram_mb}m",
            f"--memory-swap={int(prof.ram_mb * 1.5)}m",
            f"--cpus={prof.cpus}",
            "-v",
            f"{data_vol}:/data",
            "-p",
            f"127.0.0.1:{self._active_adb_port}:5555",
            "redroid/redroid:11.0.0-latest",
            f"androidboot.redroid_width={prof.width}",
            f"androidboot.redroid_height={prof.height}",
            f"androidboot.redroid_dpi={prof.dpi}",
            f"androidboot.redroid_fps={prof.fps}",
            "androidboot.redroid_gpu_mode=guest",
            "ro.config.low_ram=true",
        ]

    # -- Lifecycle control --
    def start(self, backend_override: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self.state == "frozen":
                return self.wake()
            if self.state in ("running", "starting"):
                return {"ok": True, "state": self.state, "backend": self.active_backend}

            self.refresh_capabilities()
            backend = self.resolve_backend(backend_override)
            self.last_error = ""
            self._launch_gen += 1
            gen = self._launch_gen

            if backend == "demo-rfb":
                return self._start_demo_rfb()

            if backend == "virtual-desktop":
                return {
                    "ok": False,
                    "error": "当前环境未检测到 QEMU/Docker/ADB；可点击「模拟真安卓流 (Demo)」体验画面推流，或运行 bash install.sh --with-qemu 安装轻量 QEMU。",
                }

            if backend == "atl":
                if not self.caps.atl_binary:
                    return {"ok": False, "error": "未检测到 android-translation-layer (ATL) 可执行文件。"}
                self.active_backend = "atl"
                self.state = "running"
                self.started_at = time.time()
                self.last_activity_at = time.time()
                return {"ok": True, "state": "running", "backend": "atl", "binary": self.caps.atl_binary}

            if backend == "remote-adb":
                target = self.config.remote_adb_target or f"127.0.0.1:{self.config.adb_port}"
                ok, msg = self.adb.connect(target)
                if not ok:
                    self.state = "error"
                    self.last_error = f"远程 ADB 连接失败 ({target}): {msg}"
                    return {"ok": False, "error": self.last_error}
                self.active_backend = "remote-adb"
                self.state = "running"
                self.started_at = time.time()
                self.last_activity_at = time.time()
                self.start_watchdog()
                return {"ok": True, "state": self.state, "backend": backend, "message": msg}

            if backend == "redroid":
                (self.config.images_dir / "redroid-data").mkdir(parents=True, exist_ok=True)
                self._active_adb_port = _find_free_local_port(self.config.adb_port)
                self.adb.target = f"127.0.0.1:{self._active_adb_port}"
                cmd = self.build_redroid_command()
                proc = subprocess.run(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30.0, check=False
                )
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip()
                    self.state = "error"
                    self.last_error = f"Redroid 启动失败: {err}"
                    return {"ok": False, "error": self.last_error}
                self.active_backend = "redroid"
                self.state = "running"
                self.started_at = time.time()
                self.last_activity_at = time.time()
                self.start_watchdog()
                threading.Thread(target=self._connect_adb_async, args=(gen,), daemon=True).start()
                return {"ok": True, "state": self.state, "backend": backend}

            # QEMU (qemu-kvm or qemu-tcg)
            ok_img, img_msg = self.ensure_overlay_image()
            if not ok_img:
                self.state = "error"
                self.last_error = img_msg
                return {"ok": False, "error": img_msg}

            self._active_vnc_port = _find_free_vnc_port(self.config.vnc_port)
            self._active_qmp_port = _find_free_local_port(self.config.qmp_port)
            self._active_adb_port = _find_free_local_port(self.config.adb_port)
            self.qmp.port = self._active_qmp_port
            self.rfb.port = self._active_vnc_port
            self.adb.target = f"127.0.0.1:{self._active_adb_port}"

            # Start optional Sentinel host-proxy relay so Android guest gets internet via 10.0.2.2
            if self.config.guest_proxy_relay:
                upstream = detect_host_proxy()
                if upstream:
                    self._proxy_relay = GuestProxyRelay(upstream[0], upstream[1])
                    self._proxy_relay.start()

            cmd = self.build_qemu_command(
                backend,
                vnc_port=self._active_vnc_port,
                qmp_port=self._active_qmp_port,
                adb_port=self._active_adb_port,
            )
            log_file = self.config.runtime_dir / "qemu.log"
            try:
                with open(log_file, "wb") as log_fp:
                    self._proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=log_fp,
                        stderr=subprocess.STDOUT,
                        close_fds=True,
                    )
            except OSError as exc:
                self.state = "error"
                self.last_error = f"QEMU 启动失败: {exc}"
                return {"ok": False, "error": self.last_error}

            self.active_backend = backend
            self.state = "starting"
            self.started_at = time.time()
            self.last_activity_at = time.time()
            self.start_watchdog()

            threading.Thread(
                target=self._wait_and_attach_rfb,
                args=(gen,),
                name="musedroid-rfb-attach",
                daemon=True,
            ).start()
            return {
                "ok": True,
                "state": self.state,
                "backend": backend,
                "pid": self._proc.pid,
                "ports": {
                    "vnc": self._active_vnc_port,
                    "qmp": self._active_qmp_port,
                    "adb": self._active_adb_port,
                    "proxy_relay": self._proxy_relay.listen_port if self._proxy_relay else 0,
                },
                "command": cmd,
            }

    def _start_demo_rfb(self) -> Dict[str, Any]:
        prof = self.config.profile
        if self._demo_rfb:
            self._demo_rfb.stop()
        self._demo_rfb = DemoAndroidRFBServer(width=prof.width, height=prof.height, port=0)
        self._demo_rfb.start()
        self._active_vnc_port = self._demo_rfb.port
        self.rfb.host = "127.0.0.1"
        self.rfb.port = self._demo_rfb.port
        self.rfb.fps = prof.fps
        self.rfb.connect(timeout=3.0)
        self.rfb.set_idle_throttle(self.active_viewers == 0)
        self.rfb.start_loop()
        self.active_backend = "demo-rfb"
        self.state = "running"
        self.started_at = time.time()
        self.last_activity_at = time.time()
        self.last_error = ""
        self.start_watchdog()
        return {
            "ok": True,
            "state": "running",
            "backend": "demo-rfb",
            "width": self.rfb.width,
            "height": self.rfb.height,
        }

    def _connect_adb_async(self, gen: int) -> None:
        """Patiently connect ADB for up to 5 min (TCG cold boot) & wire Sentinel proxy relay."""
        if not self.adb.available:
            return
        for attempt in range(45):
            if self._launch_gen != gen or self.state not in ("running", "starting"):
                return
            ok, _ = self.adb.connect(self.adb.target)
            if ok and self.adb.is_connected():
                if self._proxy_relay and self._proxy_relay.listen_port:
                    self.adb.set_http_proxy(f"10.0.2.2:{self._proxy_relay.listen_port}")
                return
            time.sleep(3.0 if attempt < 10 else 8.0)

    def _wait_and_attach_rfb(self, gen: int) -> None:
        self.rfb.fps = self.config.profile.fps
        self.rfb.port = self._active_vnc_port
        for _ in range(120):
            with self._lock:
                if self._launch_gen != gen or self.state == "stopped":
                    return
                if self._proc is not None and self._proc.poll() is not None:
                    rc = self._proc.returncode
                    self._proc = None
                    tail = self.get_qemu_log_tail(400)
                    self.state = "error"
                    self.last_error = f"QEMU 启动异常退出 (code={rc})" + (f": {tail}" if tail else "")
                    break
            try:
                self.rfb.connect(timeout=1.5)
                self.rfb.set_idle_throttle(self.active_viewers == 0)
                self.rfb.start_loop()
                with self._lock:
                    if self._launch_gen != gen:
                        return
                    if self.state == "starting":
                        self.state = "running"
                self._emit_change("engine_rfb_ready")
                threading.Thread(target=self._connect_adb_async, args=(gen,), daemon=True).start()
                return
            except Exception:
                time.sleep(0.5)
        else:
            with self._lock:
                if self._launch_gen == gen and self.state == "starting":
                    self.state = "error"
                    self.last_error = "等待 QEMU VNC 画面超时 (60s)，请查看 /api/engine/logs 排查。"
        if self._launch_gen == gen:
            self._emit_change("engine_error")

    def attach_external_vnc(self, host: str = "127.0.0.1", port: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            target_port = port or self.config.vnc_port
            self.rfb.host = host
            self.rfb.port = target_port
            self.rfb.fps = self.config.profile.fps
            try:
                self.rfb.connect(timeout=3.0)
                self.rfb.set_idle_throttle(self.active_viewers == 0)
                self.rfb.start_loop()
                self.active_backend = "vnc-attached"
                self.state = "running"
                self.started_at = time.time()
                self.last_activity_at = time.time()
                self.last_error = ""
                self.start_watchdog()
                return {
                    "ok": True,
                    "width": self.rfb.width,
                    "height": self.rfb.height,
                    "desktop": self.rfb.desktop_name,
                }
            except Exception as exc:
                self.last_error = str(exc)
                return {"ok": False, "error": str(exc)}

    def freeze(self, reason: str = "manual") -> Dict[str, Any]:
        """Shrink VirtIO RAM balloon while guest kernel runs (polling convergence), then freeze vCPUs."""
        with self._lock:
            if self.state != "running":
                return {"ok": False, "error": f"当前状态无法冻结: {self.state}"}

            if self.active_backend in ("qemu-kvm", "qemu-tcg"):
                balloon_bytes = self.config.profile.balloon_idle_mb * 1024 * 1024
                self.qmp.execute("balloon", {"value": balloon_bytes})
                # Poll query-balloon up to 1.8s so guest kernel actually reclaims RAM before vCPU pause
                deadline = time.time() + 1.8
                while time.time() < deadline:
                    ok_q, q_res = self.qmp.execute("query-balloon", timeout=0.6)
                    if not ok_q:
                        time.sleep(0.15)
                        break
                    actual = q_res.get("return", {}).get("actual")
                    if isinstance(actual, int) and actual <= balloon_bytes + 16 * 1024 * 1024:
                        break
                    time.sleep(0.15)
                ok_stop, res_stop = self.qmp.execute("stop")
                self.rfb.set_paused(True)
                if ok_stop:
                    self.state = "frozen"
                    self.freeze_count += 1
                    return {"ok": True, "state": "frozen", "reason": reason}
                return {"ok": False, "error": f"QMP stop 失败: {res_stop}"}

            if self.active_backend == "redroid":
                runtime = "docker" if self.caps.has_docker else "podman"
                proc = subprocess.run(
                    [runtime, "pause", self.REDROID_CONTAINER_NAME],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=10.0,
                    check=False,
                )
                if proc.returncode == 0:
                    self.state = "frozen"
                    self.freeze_count += 1
                    return {"ok": True, "state": "frozen", "reason": reason}
                return {"ok": False, "error": proc.stderr.decode("utf-8", errors="replace")}

            self.rfb.set_paused(True)
            self.state = "frozen"
            self.freeze_count += 1
            return {"ok": True, "state": "frozen", "reason": reason}

    def wake(self) -> Dict[str, Any]:
        with self._lock:
            if self.state != "frozen":
                return {"ok": True, "state": self.state}

            self.last_activity_at = time.time()
            if self.active_backend in ("qemu-kvm", "qemu-tcg"):
                ok_cont, res = self.qmp.execute("cont")
                full_bytes = self.config.profile.ram_mb * 1024 * 1024
                self.qmp.execute("balloon", {"value": full_bytes})
                self.rfb.set_paused(False)
                if ok_cont:
                    self.state = "running"
                    return {"ok": True, "state": "running"}
                return {"ok": False, "error": f"QMP cont 失败: {res}"}

            if self.active_backend == "redroid":
                runtime = "docker" if self.caps.has_docker else "podman"
                subprocess.run(
                    [runtime, "unpause", self.REDROID_CONTAINER_NAME],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10.0,
                    check=False,
                )
                self.state = "running"
                return {"ok": True, "state": "running"}

            self.rfb.set_paused(False)
            self.state = "running"
            return {"ok": True, "state": "running"}

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._launch_gen += 1
            self.rfb.disconnect()
            if self._demo_rfb:
                self._demo_rfb.stop()
                self._demo_rfb = None
            if self._proxy_relay:
                if self.adb.available and self.adb.is_connected():
                    self.adb.set_http_proxy(None)
                self._proxy_relay.stop()
                self._proxy_relay = None
            if self.active_backend in ("qemu-kvm", "qemu-tcg") and self._proc:
                self.qmp.execute("quit", timeout=1.5)
                try:
                    self._proc.wait(timeout=4.0)
                except subprocess.TimeoutExpired:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                self._proc = None
            elif self.active_backend == "redroid":
                runtime = "docker" if self.caps.has_docker else "podman"
                subprocess.run(
                    [runtime, "rm", "-f", self.REDROID_CONTAINER_NAME],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10.0,
                    check=False,
                )
            elif self.active_backend == "remote-adb":
                self.adb.disconnect()

            self.state = "stopped"
            self.active_backend = ""
            return {"ok": True, "state": "stopped"}

    # -- Semantic UI Tree & Input --
    def get_ui_tree(self, include_all: bool = False) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.active_backend == "demo-rfb" and self._demo_rfb:
            nodes = self._demo_rfb.get_ui_nodes()
            return {"ok": True, "via": "demo-rfb", "count": len(nodes), "nodes": nodes}
        if self.adb.available and self.state in ("running", "frozen"):
            res = self.adb.dump_ui_tree(include_all=include_all)
            res["via"] = "adb"
            return res
        return {"ok": False, "error": "真安卓引擎未运行或未连接 ADB", "nodes": []}

    def find_and_tap(
        self, ref: Optional[str] = None, text: Optional[str] = None, res_id: Optional[str] = None
    ) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.active_backend == "demo-rfb" and self._demo_rfb:
            nodes = self._demo_rfb.get_ui_nodes()
            target = None
            if ref:
                r = ref if ref.startswith("@") else f"@{ref}"
                target = next((n for n in nodes if n["ref"] == r), None)
            elif res_id:
                target = next((n for n in nodes if res_id.lower() in n["id"].lower()), None)
            elif text:
                q = text.lower()
                target = next((n for n in nodes if q in n["text"].lower()), None)
            if not target:
                return {"ok": False, "error": f"未找到匹配控件: ref={ref} text={text} id={res_id}"}
            tap_res = self.send_tap(target["cx"], target["cy"])
            return {"ok": tap_res.get("ok", False), "node": target, "via": "demo-rfb"}

        if self.adb.available and self.state in ("running", "frozen"):
            node = self.adb.find_ui_node(ref=ref, text=text, res_id=res_id, refresh=(ref is None))
            if not node:
                return {"ok": False, "error": f"未找到匹配控件: ref={ref} text={text} id={res_id}"}
            tap_res = self.send_tap(node["cx"], node["cy"])
            return {"ok": tap_res.get("ok", False), "node": node, "via": tap_res.get("via", "adb")}
        return {"ok": False, "error": "真安卓引擎未运行"}

    def send_tap(self, x: int, y: int) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.rfb.connected:
            ok = self.rfb.tap(x, y)
            return {"ok": ok, "via": "rfb"}
        if self.adb.available and self.adb.ensure_connected():
            ok, msg = self.adb.tap(x, y)
            return {"ok": ok, "via": "adb", "message": msg}
        return {"ok": False, "error": "真安卓引擎未连接屏幕或 ADB"}

    def send_swipe(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 240
    ) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.rfb.connected:
            ok = self.rfb.swipe(x1, y1, x2, y2, duration_ms=duration_ms)
            return {"ok": ok, "via": "rfb"}
        if self.adb.available and self.adb.ensure_connected():
            ok, msg = self.adb.swipe(x1, y1, x2, y2, duration_ms)
            return {"ok": ok, "via": "adb", "message": msg}
        return {"ok": False, "error": "真安卓引擎未连接"}

    def send_pointer(self, x: int, y: int, buttons: int) -> bool:
        self.touch_activity(auto_wake=True)
        if self.rfb.connected:
            return self.rfb.send_pointer(x, y, buttons)
        return False

    def send_key(self, key: str, down: Optional[bool] = None) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        android_nav = {"home", "back", "recent", "power", "volume_up", "volume_down"}
        if (
            self.active_backend != "demo-rfb"
            and key.lower() in android_nav
            and self.adb.available
            and self.adb.is_connected()
        ):
            ok, msg = self.adb.keyevent(key.lower())
            return {"ok": ok, "via": "adb", "message": msg}

        nav_to_rfb = {
            "back": "Escape",
            "home": "Home",
            "menu": "F1",
            "recent": "F2",
        }
        mapped = nav_to_rfb.get(key.lower(), key)
        ks = key_name_to_keysym(mapped)
        if ks is not None and self.rfb.connected:
            if down is None:
                self.rfb.send_key(ks, True)
                time.sleep(0.03)
                ok = self.rfb.send_key(ks, False)
            else:
                ok = self.rfb.send_key(ks, down)
            return {"ok": ok, "via": "rfb", "keysym": ks}

        if self.adb.available and self.adb.ensure_connected():
            ok, msg = self.adb.keyevent(key)
            return {"ok": ok, "via": "adb", "message": msg}
        return {"ok": False, "error": f"无法发送按键: {key}"}

    def send_text(self, text: str) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.active_backend != "demo-rfb" and self.adb.available and self.adb.ensure_connected():
            ok, msg = self.adb.input_text(text)
            return {"ok": ok, "via": "adb", "message": msg}
        if self.rfb.connected:
            self.rfb.send_cut_text(text)
            for ch in text:
                ks = key_name_to_keysym(ch)
                if ks is not None:
                    self.rfb.send_key(ks, True)
                    self.rfb.send_key(ks, False)
            return {"ok": True, "via": "rfb"}
        return {"ok": False, "error": "真安卓引擎未连接"}

    def get_screenshot_png(self) -> Optional[bytes]:
        self.touch_activity(auto_wake=False)
        if self.rfb.connected:
            png = self.rfb.get_png_bytes()
            if png:
                return png
        if self.active_backend != "demo-rfb" and self.adb.available and self.state in ("running", "frozen"):
            return self.adb.screencap_png()
        return None

    def save_snapshot(self, name: str = "quick") -> Dict[str, Any]:
        if self.active_backend not in ("qemu-kvm", "qemu-tcg"):
            return {"ok": False, "error": "仅 QEMU 引擎支持即时内存快照。"}
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_")[:32] or "quick"
        ok, res = self.qmp.execute(
            "human-monitor-command", {"command-line": f"savevm {safe_name}"}, timeout=20.0
        )
        return {"ok": ok, "result": res}

    def load_snapshot(self, name: str = "quick") -> Dict[str, Any]:
        if self.active_backend not in ("qemu-kvm", "qemu-tcg"):
            return {"ok": False, "error": "仅 QEMU 引擎支持快照恢复。"}
        safe_name = "".join(c for c in name if c.isalnum() or c in "-_")[:32] or "quick"
        ok, res = self.qmp.execute(
            "human-monitor-command", {"command-line": f"loadvm {safe_name}"}, timeout=20.0
        )
        return {"ok": ok, "result": res}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            guest_rss = get_process_rss_mb(self._proc.pid) if self._proc else 0.0
            idle_sec = (
                round(time.time() - self.last_activity_at, 1)
                if self.state in ("running", "frozen")
                else 0.0
            )
            return {
                "state": self.state,
                "active_backend": self.active_backend,
                "resolved_backend": self.resolve_backend(),
                "pid": self._proc.pid if self._proc else None,
                "guest_rss_mb": guest_rss,
                "rfb_connected": self.rfb.connected,
                "rfb_size": [self.rfb.width, self.rfb.height],
                "frame_seq": self.rfb.frame_seq,
                "idle_sec": idle_sec,
                "idle_freeze_sec": self.config.profile.idle_freeze_sec,
                "freeze_count": self.freeze_count,
                "active_viewers": self.active_viewers,
                "proxy_relay_port": self._proxy_relay.listen_port if self._proxy_relay else 0,
                "last_error": self.last_error,
                "images": self.inspect_images(),
                "profile": self.config.profile.name,
            }
