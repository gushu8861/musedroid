"""Configuration and extreme resource-compression profiles for MuseDroid."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict


@dataclass(frozen=True)
class CompressionProfile:
    """Resource budget profile for the Real Android micro-emulator engine."""

    name: str
    label: str
    description: str
    ram_mb: int
    balloon_idle_mb: int
    cpus: int
    width: int
    height: int
    dpi: int
    fps: int
    audio: bool
    idle_freeze_sec: int
    max_disk_mb: int
    tb_size_mb: int = 128
    compression_type: str = "zstd"
    qcow2_cluster_kb: int = 64
    low_ram_flag: bool = True


PROFILES: Dict[str, CompressionProfile] = {
    "ultra_micro": CompressionProfile(
        name="ultra_micro",
        label="极致微缩档 (512MB · 32位/Go)",
        description="512MB RAM / 360x640 / zstd CoW 稀疏镜像 / 适配 Android-x86 7.1-8.1 Go 或精简 AOSP / 闲置120秒自动冻结",
        ram_mb=512,
        balloon_idle_mb=320,
        cpus=2,
        width=360,
        height=640,
        dpi=160,
        fps=8,
        audio=False,
        idle_freeze_sec=120,
        max_disk_mb=600,
        tb_size_mb=128,
    ),
    "compact": CompressionProfile(
        name="compact",
        label="紧凑省流档 (1024MB · 64位推荐)",
        description="1024MB RAM + 实时 free-page-reporting 回收 (实占约 450-650MB) / 480x854 / 适配 64位 Android-x86 9+",
        ram_mb=1024,
        balloon_idle_mb=448,
        cpus=2,
        width=480,
        height=854,
        dpi=200,
        fps=12,
        audio=False,
        idle_freeze_sec=180,
        max_disk_mb=950,
        tb_size_mb=256,
    ),
    "balanced": CompressionProfile(
        name="balanced",
        label="均衡兼容档 (1.5GB)",
        description="1536MB RAM / 540x960 / 支持较新 Android 应用与音频",
        ram_mb=1536,
        balloon_idle_mb=640,
        cpus=2,
        width=540,
        height=960,
        dpi=240,
        fps=15,
        audio=True,
        idle_freeze_sec=300,
        max_disk_mb=1600,
        tb_size_mb=256,
        low_ram_flag=False,
    ),
}

VALID_BACKENDS = {"auto", "qemu-kvm", "redroid", "qemu-tcg", "remote-adb", "demo-rfb", "atl"}
VALID_VGA_MODES = {"virtio-vga", "std"}
VALID_DISK_BUSES = {"virtio", "ahci", "ide"}


@dataclass
class MuseDroidConfig:
    """Resolved runtime configuration and filesystem layout."""

    home_dir: Path
    host: str = "127.0.0.1"
    port: int = 8765
    profile_name: str = "ultra_micro"
    preferred_backend: str = "auto"
    vnc_port: int = 5901
    adb_port: int = 5555
    qmp_port: int = 4444
    remote_adb_target: str = ""
    base_image_path: str = ""
    iso_path: str = ""
    kernel_path: str = ""
    initrd_path: str = ""
    kernel_append: str = ""
    vga_mode: str = "virtio-vga"  # virtio-vga | std
    disk_bus: str = "virtio"      # virtio | ahci | ide
    guest_proxy_relay: bool = True

    @property
    def data_dir(self) -> Path:
        return self.home_dir / "data"

    @property
    def images_dir(self) -> Path:
        return self.home_dir / "images"

    @property
    def apks_dir(self) -> Path:
        return self.home_dir / "apks"

    @property
    def media_dir(self) -> Path:
        return self.home_dir / "media"

    @property
    def runtime_dir(self) -> Path:
        return self.home_dir / "run"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "phone.sqlite3"

    @property
    def config_file(self) -> Path:
        return self.home_dir / "config.json"

    @property
    def overlay_image(self) -> Path:
        return self.images_dir / "android-overlay.qcow2"

    @property
    def default_base_image(self) -> Path:
        if self.base_image_path:
            return Path(self.base_image_path)
        return self.images_dir / "android-base.qcow2"

    @property
    def profile(self) -> CompressionProfile:
        return PROFILES.get(self.profile_name, PROFILES["ultra_micro"])

    def ensure_dirs(self) -> None:
        for path in (
            self.home_dir,
            self.data_dir,
            self.images_dir,
            self.apks_dir,
            self.media_dir,
            self.runtime_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def to_dict(self) -> dict:
        return {
            "home_dir": str(self.home_dir),
            "host": self.host,
            "port": self.port,
            "profile_name": self.profile_name,
            "preferred_backend": self.preferred_backend,
            "vnc_port": self.vnc_port,
            "adb_port": self.adb_port,
            "qmp_port": self.qmp_port,
            "remote_adb_target": self.remote_adb_target,
            "base_image_path": self.base_image_path,
            "iso_path": self.iso_path,
            "kernel_path": self.kernel_path,
            "initrd_path": self.initrd_path,
            "kernel_append": self.kernel_append,
            "vga_mode": self.vga_mode,
            "disk_bus": self.disk_bus,
            "guest_proxy_relay": self.guest_proxy_relay,
            "profile": asdict(self.profile),
        }

    def save(self) -> None:
        self.ensure_dirs()
        payload = {
            "host": self.host,
            "port": self.port,
            "profile_name": self.profile_name,
            "preferred_backend": self.preferred_backend,
            "vnc_port": self.vnc_port,
            "adb_port": self.adb_port,
            "qmp_port": self.qmp_port,
            "remote_adb_target": self.remote_adb_target,
            "base_image_path": self.base_image_path,
            "iso_path": self.iso_path,
            "kernel_path": self.kernel_path,
            "initrd_path": self.initrd_path,
            "kernel_append": self.kernel_append,
            "vga_mode": self.vga_mode,
            "disk_bus": self.disk_bus,
            "guest_proxy_relay": self.guest_proxy_relay,
        }
        self.config_file.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    @classmethod
    def load(cls, home_dir: str | Path | None = None) -> "MuseDroidConfig":
        resolved_home = Path(
            home_dir
            or os.environ.get("MUSEDROID_HOME")
            or (Path.home() / ".musedroid")
        ).expanduser().resolve()

        cfg = cls(home_dir=resolved_home)
        if cfg.config_file.exists():
            try:
                raw = json.loads(cfg.config_file.read_text(encoding="utf-8"))
                cfg.host = str(raw.get("host", cfg.host))
                cfg.port = int(raw.get("port", cfg.port))
                if raw.get("profile_name") in PROFILES:
                    cfg.profile_name = str(raw["profile_name"])
                if raw.get("preferred_backend") in VALID_BACKENDS:
                    cfg.preferred_backend = str(raw["preferred_backend"])
                cfg.vnc_port = int(raw.get("vnc_port", cfg.vnc_port))
                cfg.adb_port = int(raw.get("adb_port", cfg.adb_port))
                cfg.qmp_port = int(raw.get("qmp_port", cfg.qmp_port))
                cfg.remote_adb_target = str(raw.get("remote_adb_target", cfg.remote_adb_target))
                cfg.base_image_path = str(raw.get("base_image_path", cfg.base_image_path))
                cfg.iso_path = str(raw.get("iso_path", cfg.iso_path))
                cfg.kernel_path = str(raw.get("kernel_path", cfg.kernel_path))
                cfg.initrd_path = str(raw.get("initrd_path", cfg.initrd_path))
                cfg.kernel_append = str(raw.get("kernel_append", cfg.kernel_append))
                if raw.get("vga_mode") in VALID_VGA_MODES:
                    cfg.vga_mode = str(raw["vga_mode"])
                if raw.get("disk_bus") in VALID_DISK_BUSES:
                    cfg.disk_bus = str(raw["disk_bus"])
                if "guest_proxy_relay" in raw:
                    cfg.guest_proxy_relay = bool(raw["guest_proxy_relay"])
            except (OSError, ValueError, TypeError):
                pass

        if os.environ.get("MUSEDROID_HOST"):
            cfg.host = os.environ["MUSEDROID_HOST"]
        if os.environ.get("MUSEDROID_PORT"):
            cfg.port = int(os.environ["MUSEDROID_PORT"])
        if os.environ.get("MUSEDROID_PROFILE") in PROFILES:
            cfg.profile_name = os.environ["MUSEDROID_PROFILE"]
        if os.environ.get("MUSEDROID_BACKEND") in VALID_BACKENDS:
            cfg.preferred_backend = os.environ["MUSEDROID_BACKEND"]
        if os.environ.get("MUSEDROID_REMOTE_ADB"):
            cfg.remote_adb_target = os.environ["MUSEDROID_REMOTE_ADB"]
        if os.environ.get("MUSEDROID_BASE_IMAGE"):
            cfg.base_image_path = os.environ["MUSEDROID_BASE_IMAGE"]
        if os.environ.get("MUSEDROID_ISO"):
            cfg.iso_path = os.environ["MUSEDROID_ISO"]

        cfg.ensure_dirs()
        return cfg
