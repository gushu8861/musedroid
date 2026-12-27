"""Multi-backend Real Android Micro-Emulator Engine with QMP freeze & zstd CoW storage."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .adb_bridge import ADBBridge
from .config import CompressionProfile, MuseDroidConfig
from .probe import HostCapabilities, get_process_rss_mb, probe_host
from .rfb_bridge import RFBClient, key_name_to_keysym


class QMPClient:
    """Minimal QEMU Machine Protocol (JSON) client for instant freeze/wake/balloon/snapshots."""

    def __init__(self, host: str = "127.0.0.1", port: int = 4444) -> None:
        self.host = host
        self.port = port

    def execute(
        self, command: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 3.0
    ) -> Tuple[bool, Dict[str, Any]]:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
            sock.settimeout(timeout)
            f = sock.makefile("rwb", buffering=0)

            # Greeting line
            _greeting = f.readline()

            # Negotiate capabilities
            f.write(b'{"execute":"qmp_capabilities"}\n')
            _cap_reply = f.readline()

            payload: Dict[str, Any] = {"execute": command}
            if arguments is not None:
                payload["arguments"] = arguments
            f.write((json.dumps(payload) + "\n").encode("utf-8"))

            # Read until we get a return or error message (skip async events)
            deadline = time.time() + timeout
            while time.time() < deadline:
                line = f.readline()
                if not line:
                    break
                obj = json.loads(line.decode("utf-8", errors="replace"))
                if "return" in obj:
                    return True, obj
                if "error" in obj:
                    return False, obj
            return False, {"error": {"desc": "QMP command timed out"}}
        except Exception as exc:
            return False, {"error": {"desc": str(exc)}}
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass


class AndroidMicroEngine:
    """On-demand real Android engine with extreme RAM/disk compression & idle auto-freeze."""

    REDROID_CONTAINER_NAME = "musedroid-redroid"

    def __init__(self, config: MuseDroidConfig) -> None:
        self.config = config
        self.caps: HostCapabilities = probe_host(config.home_dir)
        self.qmp = QMPClient("127.0.0.1", config.qmp_port)
        self.adb = ADBBridge(
            config.remote_adb_target or f"127.0.0.1:{config.adb_port}"
        )
        self.rfb = RFBClient(
            host="127.0.0.1", port=config.vnc_port, fps=config.profile.fps
        )

        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self.state: str = "stopped"  # stopped | starting | running | frozen | error
        self.active_backend: str = ""
        self.last_error: str = ""
        self.started_at: float = 0.0
        self.last_activity_at: float = time.time()
        self.freeze_count: int = 0
        self.active_viewers: int = 0

        self._watchdog_stop = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None

    # -- Watchdog for idle auto-freeze --
    def start_watchdog(self) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="musedroid-watchdog", daemon=True
        )
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._watchdog_stop.set()

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop.wait(5.0):
            with self._lock:
                # Reap crashed child process if any
                if self._proc is not None and self._proc.poll() is not None:
                    rc = self._proc.returncode
                    self._proc = None
                    if self.state in ("running", "starting", "frozen"):
                        self.state = "stopped" if rc == 0 else "error"
                        if rc != 0:
                            self.last_error = f"QEMU exited with code {rc}"
                        self.rfb.disconnect()
                    continue

                if self.state == "running":
                    idle_limit = self.config.profile.idle_freeze_sec
                    idle_elapsed = time.time() - self.last_activity_at
                    if idle_limit > 0 and idle_elapsed >= idle_limit:
                        self.freeze(reason="idle-auto-freeze")

    def touch_activity(self, auto_wake: bool = True) -> None:
        with self._lock:
            self.last_activity_at = time.time()
            if auto_wake and self.state == "frozen":
                self.wake()

    def refresh_capabilities(self) -> HostCapabilities:
        self.caps = probe_host(self.config.home_dir)
        return self.caps

    # -- Backend selection --
    def resolve_backend(self, override: Optional[str] = None) -> str:
        choice = override or self.config.preferred_backend or "auto"
        if choice != "auto":
            return choice
        if self.config.remote_adb_target:
            return "remote-adb"
        return self.caps.recommended_backend

    # -- CoW / zstd disk image management --
    def inspect_images(self) -> Dict[str, Any]:
        base = self.config.default_base_image
        overlay = self.config.overlay_image

        def _stat_info(p: Path) -> Dict[str, Any]:
            if not p.exists():
                return {"exists": False, "path": str(p), "actual_mb": 0.0, "virtual_mb": 0.0}
            st = p.stat()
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
            if self.caps.qemu_img_binary:
                try:
                    proc = subprocess.run(
                        [self.caps.qemu_img_binary, "info", "--output=json", str(p)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        timeout=4.0,
                        check=False,
                    )
                    if proc.returncode == 0:
                        meta = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                        info["virtual_mb"] = round(
                            meta.get("virtual-size", 0) / (1024 * 1024), 2
                        )
                        info["format"] = meta.get("format", "")
                        if meta.get("backing-filename"):
                            info["backing_file"] = meta["backing-filename"]
                except Exception:
                    pass
            return info

        return {
            "base": _stat_info(base),
            "overlay": _stat_info(overlay),
            "ready": base.exists(),
        }

    def ensure_overlay_image(self) -> Tuple[bool, str]:
        base = self.config.default_base_image
        overlay = self.config.overlay_image
        if not base.exists():
            return (
                False,
                f"未找到安卓基础镜像: {base}。请运行 scripts/build_micro_image.sh 生成压缩镜像，或放入 android-base.qcow2。",
            )
        if overlay.exists():
            return True, str(overlay)

        qemu_img = self.caps.qemu_img_binary or shutil.which("qemu-img")
        if not qemu_img:
            return False, "缺少 qemu-img，无法创建稀疏写时复制 (CoW) 增量盘。"

        # Detect base image format (qcow2 vs raw)
        base_fmt = "qcow2" if base.suffix.lower() == ".qcow2" else "raw"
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
        return True, str(overlay)

    def reset_overlay(self) -> Tuple[bool, str]:
        with self._lock:
            if self.state in ("running", "starting", "frozen"):
                return False, "请先停止真安卓引擎后再重置增量盘。"
            if self.config.overlay_image.exists():
                self.config.overlay_image.unlink()
            return self.ensure_overlay_image()

    def compact_images(self) -> Dict[str, Any]:
        """Recompress overlay.qcow2 using zstd to reclaim deleted guest blocks."""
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
            cmd = [
                qemu_img,
                "convert",
                "-c",
                "-O",
                "qcow2",
                "-o",
                f"compression_type={profile.compression_type},cluster_size={profile.qcow2_cluster_kb}K",
                "-B",
                str(self.config.default_base_image),
                str(overlay),
                str(tmp_out),
            ]
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180.0, check=False
            )
            if proc.returncode != 0:
                if tmp_out.exists():
                    tmp_out.unlink()
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                return {"ok": False, "error": f"qemu-img 压缩失败: {err}"}

            os.replace(tmp_out, overlay)
            after_bytes = overlay.stat().st_size
            return {
                "ok": True,
                "before_mb": round(before_bytes / (1024 * 1024), 2),
                "after_mb": round(after_bytes / (1024 * 1024), 2),
                "saved_mb": round((before_bytes - after_bytes) / (1024 * 1024), 2),
            }

    # -- QEMU command builder (ultra-minimal RAM & zero-privilege container safe) --
    def build_qemu_command(
        self, backend: str, profile: Optional[CompressionProfile] = None
    ) -> List[str]:
        prof = profile or self.config.profile
        qemu_bin = self.caps.qemu_binary or "qemu-system-x86_64"
        is_arm = "aarch64" in qemu_bin

        cmd: List[str] = [qemu_bin, "-name", "MuseDroid-MicroAndroid"]

        if backend == "qemu-kvm":
            cmd.extend(["-enable-kvm", "-cpu", "host"])
        else:
            # Pure userspace TCG — works inside Meta Muse unprivileged systemd-nspawn!
            # tb-size=32 caps TCG JIT translation cache at 32MB to save host RAM.
            cmd.extend(["-accel", "tcg,thread=multi,tb-size=32"])
            if not is_arm:
                cmd.extend(["-cpu", "qemu64,+ssse3,+sse4.1,+sse4.2"])
            else:
                cmd.extend(["-cpu", "cortex-a53"])

        if is_arm:
            cmd.extend(["-machine", "virt,mem-merge=on"])
        else:
            cmd.extend(["-machine", "pc,mem-merge=on"])

        cmd.extend(
            [
                "-m",
                f"{prof.ram_mb}M",
                "-smp",
                f"{prof.cpus},cores={prof.cpus}",
                # VirtIO memory ballooning for idle RAM reclaim
                "-device",
                "virtio-balloon-pci,id=balloon0",
                # Compressed CoW disk with TRIM/discard & zero-block hole punching
                "-drive",
                (
                    f"file={self.config.overlay_image},format=qcow2,if=virtio,"
                    "cache=writeback,discard=unmap,detect-zeroes=unmap"
                ),
                # Headless display -> localhost VNC only (zero SDL/GTK/X11 host RAM)
                "-display",
                "none",
                "-vga",
                "std",
                "-vnc",
                f"127.0.0.1:{max(0, self.config.vnc_port - 5900)}",
                # QMP JSON control socket for freeze/wake/balloon/snapshots
                "-qmp",
                f"tcp:127.0.0.1:{self.config.qmp_port},server=on,wait=off",
                # Userspace SLIRP networking (zero CAP_NET_ADMIN required!)
                "-netdev",
                f"user,id=net0,hostfwd=tcp:127.0.0.1:{self.config.adb_port}-:5555",
                "-device",
                "virtio-net-pci,netdev=net0",
                # Absolute pointer device so web clicks align 1:1 with Android screen
                "-usb",
                "-device",
                "usb-tablet",
                "-no-reboot",
            ]
        )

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
            f"127.0.0.1:{self.config.adb_port}:5555",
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

            if backend == "virtual-desktop":
                return {
                    "ok": False,
                    "error": "当前环境未检测到 QEMU/Docker/ADB，仅可运行极轻虚拟手机模式；请运行 install.sh 安装 qemu-system 或配置远程 ADB。",
                }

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
                return {"ok": True, "state": self.state, "backend": backend, "message": msg}

            if backend == "redroid":
                (self.config.images_dir / "redroid-data").mkdir(parents=True, exist_ok=True)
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
                return {"ok": True, "state": self.state, "backend": backend}

            # QEMU (qemu-kvm or qemu-tcg)
            ok_img, img_msg = self.ensure_overlay_image()
            if not ok_img:
                self.state = "error"
                self.last_error = img_msg
                return {"ok": False, "error": img_msg}

            cmd = self.build_qemu_command(backend)
            log_file = self.config.runtime_dir / "qemu.log"
            try:
                log_fp = open(log_file, "ab")
                self._proc = subprocess.Popen(
                    cmd,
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

            # Connect RFB asynchronously once QEMU opens VNC socket
            threading.Thread(
                target=self._wait_and_attach_rfb, name="musedroid-rfb-attach", daemon=True
            ).start()
            return {
                "ok": True,
                "state": self.state,
                "backend": backend,
                "pid": self._proc.pid,
                "command": cmd,
            }

    def _wait_and_attach_rfb(self) -> None:
        self.rfb.fps = self.config.profile.fps
        for _ in range(30):
            if self.state == "stopped":
                return
            try:
                self.rfb.connect(timeout=1.5)
                self.rfb.start_loop()
                with self._lock:
                    if self.state == "starting":
                        self.state = "running"
                return
            except Exception:
                time.sleep(0.5)

    def attach_external_vnc(self, host: str = "127.0.0.1", port: Optional[int] = None) -> Dict[str, Any]:
        """Attach RFB streamer to an already running VNC endpoint (e.g. external QEMU or test server)."""
        with self._lock:
            target_port = port or self.config.vnc_port
            self.rfb.host = host
            self.rfb.port = target_port
            self.rfb.fps = self.config.profile.fps
            try:
                self.rfb.connect(timeout=3.0)
                self.rfb.start_loop()
                self.active_backend = "vnc-attached"
                self.state = "running"
                self.started_at = time.time()
                self.last_activity_at = time.time()
                self.last_error = ""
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
        """Freeze guest CPU (0% usage) & shrink VirtIO RAM balloon without losing Android state."""
        with self._lock:
            if self.state != "running":
                return {"ok": False, "error": f"当前状态无法冻结: {self.state}"}

            if self.active_backend in ("qemu-kvm", "qemu-tcg"):
                ok_stop, res_stop = self.qmp.execute("stop")
                balloon_bytes = self.config.profile.balloon_idle_mb * 1024 * 1024
                self.qmp.execute("balloon", {"value": balloon_bytes})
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

            # For vnc-attached / remote-adb, pause frame polling to save CPU
            self.rfb.set_paused(True)
            self.state = "frozen"
            self.freeze_count += 1
            return {"ok": True, "state": "frozen", "reason": reason}

    def wake(self) -> Dict[str, Any]:
        """Instantly resume frozen Android engine (<200ms)."""
        with self._lock:
            if self.state != "frozen":
                return {"ok": True, "state": self.state}

            self.last_activity_at = time.time()
            if self.active_backend in ("qemu-kvm", "qemu-tcg"):
                full_bytes = self.config.profile.ram_mb * 1024 * 1024
                self.qmp.execute("balloon", {"value": full_bytes})
                ok_cont, res = self.qmp.execute("cont")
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
            self.rfb.disconnect()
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

    # -- Input & screen --
    def send_tap(self, x: int, y: int) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.rfb.connected:
            ok = self.rfb.tap(x, y)
            return {"ok": ok, "via": "rfb"}
        if self.adb.available:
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
        if self.adb.available:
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
        # Prefer ADB for Android hardware nav keys when available
        android_nav = {"home", "back", "recent", "power", "volume_up", "volume_down"}
        if key.lower() in android_nav and self.adb.available and self.adb.is_connected():
            ok, msg = self.adb.keyevent(key.lower())
            return {"ok": ok, "via": "adb", "message": msg}

        # Map nav keys to QEMU Android-x86 keyboard shortcuts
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

        if self.adb.available:
            ok, msg = self.adb.keyevent(key)
            return {"ok": ok, "via": "adb", "message": msg}
        return {"ok": False, "error": f"无法发送按键: {key}"}

    def send_text(self, text: str) -> Dict[str, Any]:
        self.touch_activity(auto_wake=True)
        if self.adb.available and self.adb.is_connected():
            ok, msg = self.adb.input_text(text)
            return {"ok": ok, "via": "adb", "message": msg}
        if self.rfb.connected:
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
        if self.adb.available and self.state in ("running", "frozen"):
            return self.adb.screencap_png()
        return None

    def save_snapshot(self, name: str = "quick") -> Dict[str, Any]:
        if self.active_backend not in ("qemu-kvm", "qemu-tcg"):
            return {"ok": False, "error": "仅 QEMU 引擎支持即时内存快照。"}
        ok, res = self.qmp.execute(
            "human-monitor-command", {"command-line": f"savevm {name}"}, timeout=20.0
        )
        return {"ok": ok, "result": res}

    def load_snapshot(self, name: str = "quick") -> Dict[str, Any]:
        if self.active_backend not in ("qemu-kvm", "qemu-tcg"):
            return {"ok": False, "error": "仅 QEMU 引擎支持快照恢复。"}
        ok, res = self.qmp.execute(
            "human-monitor-command", {"command-line": f"loadvm {name}"}, timeout=20.0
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
                "last_error": self.last_error,
                "images": self.inspect_images(),
                "profile": self.config.profile.name,
            }
